"""REST API logic. HTTP is a thin wrapper around these functions."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import Path

from enigmacast_sync.db import apply_record, backup, compact, connect, pull, prune_changes, record_cursor, restore, token_hash
from enigmacast_sync import SERVER_VERSION
from enigmacast_sync.p256 import verify
from enigmacast_sync.secrets import master_key, open_secret, seal

SKEW_MS = 5 * 60 * 1000
PAIR_MS = 10 * 60 * 1000


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def open_db(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    db = connect(data_dir / "sync.db")
    _set_meta(db, "data_dir", str(data_dir))
    db.commit()
    return db


def _dir(db) -> Path:
    return Path(_meta(db, "data_dir") or ".")


def _meta(db, key: str, default: str | None = None) -> str | None:
    row = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return default if row is None else row["v"]


def _set_meta(db, key: str, value: str) -> None:
    db.execute("INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))


def init_server(db) -> dict:
    """Create the first pairing code and a one-time recovery code. Safe to call once."""
    if _meta(db, "initialized") == "1":
        raise ApiError(409, "already initialized")
    pairing = f"{secrets.randbelow(1_000_000):06d}"
    recovery = secrets.token_urlsafe(18)
    now = _now()
    db.execute("INSERT INTO pairing (code_hash, exp_ms, used) VALUES (?, ?, 0)", (_code_hash(pairing), now + PAIR_MS))
    _set_meta(db, "recovery_hash", hashlib.sha256(recovery.encode()).hexdigest())
    _set_meta(db, "initialized", "1")
    db.commit()
    return {"pairingCode": pairing, "recoveryCode": recovery, "pairingExpiresMs": now + PAIR_MS}


def health() -> dict:
    answer = {"ok": True, "service": "enigmacast-sync", "version": SERVER_VERSION}
    memory = receiver_memory()
    if memory is not None:
        answer["memory"] = memory
    return answer


MEMINFO = Path("/proc/meminfo")


def parse_meminfo(text: str) -> dict | None:
    """`/proc/meminfo` -> {"availableBytes", "totalBytes"}. MemAvailable, else MemFree (old kernels)."""
    values = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            amount = int(parts[0])
        except ValueError:
            continue
        unit = parts[1].lower() if len(parts) > 1 else ""
        values[name.strip()] = amount * 1024 if unit == "kb" else amount
    total = values.get("MemTotal")
    available = values.get("MemAvailable", values.get("MemFree"))
    if not total or available is None or total <= 0 or available < 0:
        return None
    return {"availableBytes": min(available, total), "totalBytes": total}


def receiver_memory(source: Path | None = None) -> dict | None:
    """Free and total memory of the receiver for the app's settings; None where it cannot be read."""
    try:
        return parse_meminfo((source or MEMINFO).read_text(encoding="ascii", errors="replace"))
    except OSError:
        return None


def version_info() -> dict:
    """Unauthenticated: lets the app compare the running server with the latest release."""
    return {"service": "enigmacast-sync", "version": SERVER_VERSION, "api": "v1", "paging": True}


def server_info(db) -> dict:
    admins = db.execute("SELECT COUNT(*) AS n FROM devices WHERE role='admin' AND revoked=0").fetchone()["n"]
    return {"api": "v1", "port": 8740, "version": SERVER_VERSION, "adminDevices": admins, "initialized": _meta(db, "initialized") == "1"}


def join(db, body: dict) -> dict:
    """A TV running EnigmaCast joins without a pairing code. Every paired TV may manage the server."""
    name = str(body.get("name", "EnigmaCast"))[:64]
    pubkey = _b64(body.get("publicKey", ""))
    if not pubkey:
        raise ApiError(400, "publicKey is required")
    now = _now()
    token = secrets.token_urlsafe(32)
    existing = db.execute("SELECT * FROM devices WHERE pubkey=? AND revoked=0", (pubkey,)).fetchone()
    if existing is not None:
        db.execute("UPDATE devices SET token_hash=?, name=? WHERE id=?", (token_hash(token), name, existing["id"]))
        db.commit()
        db.execute("UPDATE devices SET role='admin' WHERE id=?", (existing["id"],))
        db.commit()
        return {"deviceId": existing["id"], "token": token, "role": "admin"}
    role = "admin"
    device_id = secrets.token_hex(16)
    db.execute(
        "INSERT INTO devices (id, name, pubkey, token_hash, role, revoked, created_ms) VALUES (?,?,?,?,?,0,?)",
        (device_id, name, pubkey, token_hash(token), role, now),
    )
    db.commit()
    return {"deviceId": device_id, "token": token, "role": role}


def pair(db, body: dict) -> dict:
    code = str(body.get("code", ""))
    name = str(body.get("name", "device"))[:64]
    pubkey = _b64(body.get("publicKey", ""))
    if not code or not pubkey:
        raise ApiError(400, "code and publicKey are required")
    now = _now()
    row = db.execute(
        "SELECT code_hash FROM pairing WHERE code_hash=? AND used=0 AND exp_ms>=?",
        (_code_hash(code), now),
    ).fetchone()
    if row is None:
        raise ApiError(401, "pairing code rejected")
    db.execute("UPDATE pairing SET used=1 WHERE code_hash=?", (row["code_hash"],))
    role = "admin"
    device_id = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO devices (id, name, pubkey, token_hash, role, revoked, created_ms) VALUES (?,?,?,?,?,0,?)",
        (device_id, name, pubkey, token_hash(token), role, now),
    )
    db.commit()
    return {"deviceId": device_id, "token": token, "role": role}


def recover(db, code: str) -> dict:
    digest = hashlib.sha256(code.encode()).hexdigest()
    if not secrets.compare_digest(digest, _meta(db, "recovery_hash") or ""):
        raise ApiError(401, "recovery code rejected")
    db.execute("UPDATE devices SET revoked=1")
    pairing = f"{secrets.randbelow(1_000_000):06d}"
    now = _now()
    db.execute("DELETE FROM pairing")
    db.execute("INSERT INTO pairing (code_hash, exp_ms, used) VALUES (?, ?, 0)", (_code_hash(pairing), now + PAIR_MS))
    fresh = secrets.token_urlsafe(18)
    _set_meta(db, "recovery_hash", hashlib.sha256(fresh.encode()).hexdigest())
    db.commit()
    return {"pairingCode": pairing, "recoveryCode": fresh}


def authenticate(db, headers: dict, method: str, path: str, body: bytes) -> dict:
    token = _bearer(headers)
    if not token:
        raise ApiError(401, "missing token")
    device = db.execute("SELECT * FROM devices WHERE token_hash=? AND revoked=0", (token_hash(token),)).fetchone()
    if device is None:
        raise ApiError(401, "unknown device")
    stamp = headers.get("x-timestamp") or headers.get("X-Timestamp")
    nonce = headers.get("x-nonce") or headers.get("X-Nonce")
    signature = headers.get("x-signature") or headers.get("X-Signature")
    if not stamp or not nonce or not signature:
        raise ApiError(401, "missing signature")
    try:
        when = int(stamp)
    except ValueError:
        raise ApiError(401, "bad timestamp")
    if abs(_now() - when) > SKEW_MS:
        raise ApiError(401, "timestamp out of range")
    db.execute("DELETE FROM nonces WHERE exp_ms<?", (_now(),))
    if db.execute("SELECT 1 FROM nonces WHERE nonce=?", (nonce,)).fetchone():
        raise ApiError(401, "replay")
    message = f"{stamp}\n{nonce}\n{method.upper()}\n{path}\n".encode() + hashlib.sha256(body).digest()
    if not verify(device["pubkey"], message, _b64(signature)):
        raise ApiError(401, "bad signature")
    db.execute("INSERT INTO nonces (nonce, exp_ms) VALUES (?, ?)", (nonce, _now() + SKEW_MS))
    db.commit()
    return dict(device)


def require_admin(device: dict) -> None:
    """Any paired, not revoked device may manage the server: there is no single owner."""
    if device.get("revoked"):
        raise ApiError(403, "device revoked")


def issue_pairing(db, device: dict) -> dict:
    require_admin(device)
    code = f"{secrets.randbelow(1_000_000):06d}"
    exp = _now() + PAIR_MS
    db.execute("INSERT INTO pairing (code_hash, exp_ms, used) VALUES (?, ?, 0)", (_code_hash(code), exp))
    db.commit()
    return {"pairingCode": code, "expiresMs": exp}


def revoke_device(db, device: dict, device_id: str) -> dict:
    require_admin(device)
    if device_id == device["id"]:
        raise ApiError(400, "the admin device cannot revoke itself; use recovery")
    db.execute("UPDATE devices SET revoked=1 WHERE id=?", (device_id,))
    db.commit()
    return {"revoked": device_id}


def list_devices(db, device: dict) -> dict:
    require_admin(device)
    rows = db.execute("SELECT id, name, role, revoked, created_ms FROM devices ORDER BY created_ms").fetchall()
    return {"devices": [dict(row) for row in rows]}


def list_profiles(db, device: dict) -> dict:
    del device
    rows = db.execute(
        "SELECT uuid, name, avatar, language FROM profiles WHERE deleted=0 ORDER BY name"
    ).fetchall()
    return {"profiles": [dict(row) for row in rows]}


def upsert_profile(db, device: dict, body: dict) -> dict:
    uuid = str(body.get("uuid", ""))
    if not uuid:
        raise ApiError(400, "uuid required")
    _allow_profile(device, uuid, db)
    updated = int(body.get("updatedMs") or _now())
    change = str(body.get("changeId") or "")
    if not change:
        raise ApiError(400, "changeId required")
    row = db.execute("SELECT updated_ms, change_id FROM profiles WHERE uuid=?", (uuid,)).fetchone()
    from enigmacast_sync.db import decide
    choice = decide(None if row is None else row["updated_ms"], None if row is None else row["change_id"], updated, change)
    if choice == "accept":
        db.execute(
            """INSERT INTO profiles (uuid, name, avatar, language, updated_ms, change_id, deleted)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(uuid) DO UPDATE SET name=excluded.name, avatar=excluded.avatar, language=excluded.language,
                 updated_ms=excluded.updated_ms, change_id=excluded.change_id, deleted=excluded.deleted""",
            (uuid, str(body.get("name", ""))[:40], int(body.get("avatar") or 0), body.get("language"), updated, change, 1 if body.get("deleted") else 0),
        )
        db.execute(
            "INSERT INTO changes (profile_id, entity, record_key, op, payload, updated_ms, change_id, device_id) VALUES (?,?,?,?,?,?,?,?)",
            (uuid, "profile", uuid, "delete" if body.get("deleted") else "upsert", json.dumps({"name": body.get("name", "")}), updated, change, device["id"]),
        )
    db.commit()
    return {"result": choice}


def put_playlist(db, device: dict, body: dict) -> dict:
    """One IPTV login for every paired device. Not stored per profile, so a profile switch does not reload it."""
    change = str(body["changeId"])
    updated = int(body["updatedMs"])
    key = master_key(_dir(db) / "master.key")
    sealed = seal(key, json.dumps({k: body.get(k, "") for k in ("m3uUrl", "server", "username", "password", "kind")}))
    audience = json.dumps(body.get("audience") or [])
    choice = apply_record(db, "*", "playlist", body.get("id") or "default", "upsert", audience, updated, change, device["id"])
    if choice == "accept":
        db.execute(
            """INSERT INTO playlist (id, audience, secret, updated_ms, change_id, deleted) VALUES (?,?,?,?,?,0)
               ON CONFLICT(id) DO UPDATE SET audience=excluded.audience, secret=excluded.secret,
                 updated_ms=excluded.updated_ms, change_id=excluded.change_id, deleted=0""",
            (body.get("id") or "default", audience, sealed, updated, change),
        )
    db.commit()
    return {"result": choice}


def get_playlist(db, device: dict) -> dict:
    """The device-wide IPTV login, decrypted for any paired device. Null when nobody stored one."""
    del device
    row = db.execute("SELECT * FROM playlist WHERE id=? AND deleted=0", ("default",)).fetchone()
    if row is None:
        return {"playlist": None}
    raw = json.loads(open_secret(master_key(_dir(db) / "master.key"), row["secret"]))
    return {"playlist": {
        "id": row["id"],
        "m3uUrl": raw.get("m3uUrl", ""),
        "server": raw.get("server", ""),
        "username": raw.get("username", ""),
        "password": raw.get("password", ""),
        "kind": raw.get("kind", ""),
        "updatedMs": row["updated_ms"],
        "changeId": row["change_id"],
    }}


PROVIDERS_ID = "iptv-providers"
PROVIDER_FIELDS = ("id", "name", "kind", "m3uUrl", "server", "username", "password", "enabled", "sortOrder")
MAX_PROVIDERS = 20


def _clean_providers(value) -> list[dict]:
    out = []
    for raw in value if isinstance(value, list) else []:
        if not isinstance(raw, dict):
            continue
        provider = {key: raw.get(key, "") for key in PROVIDER_FIELDS}
        provider["id"] = str(provider["id"])[:80]
        provider["name"] = str(provider["name"])[:80]
        provider["kind"] = "XTREAM" if str(provider["kind"]).upper() == "XTREAM" else "M3U"
        provider["enabled"] = bool(raw.get("enabled", True))
        try:
            provider["sortOrder"] = int(raw.get("sortOrder", len(out)))
        except (TypeError, ValueError):
            provider["sortOrder"] = len(out)
        if provider["id"]:
            out.append(provider)
        if len(out) >= MAX_PROVIDERS:
            break
    return out


def put_iptv_providers(db, device: dict, body: dict) -> dict:
    """The provider list for every paired device. Each provider's credentials stay sealed."""
    change = str(body["changeId"])
    updated = int(body["updatedMs"])
    providers = _clean_providers(body.get("providers"))
    sealed = seal(master_key(_dir(db) / "master.key"), json.dumps({"providers": providers}))
    audience = json.dumps(body.get("audience") or [])
    choice = apply_record(db, "*", "playlist", PROVIDERS_ID, "upsert", audience, updated, change, device["id"])
    if choice == "accept":
        db.execute(
            """INSERT INTO playlist (id, audience, secret, updated_ms, change_id, deleted) VALUES (?,?,?,?,?,0)
               ON CONFLICT(id) DO UPDATE SET audience=excluded.audience, secret=excluded.secret,
                 updated_ms=excluded.updated_ms, change_id=excluded.change_id, deleted=0""",
            (PROVIDERS_ID, audience, sealed, updated, change),
        )
    db.commit()
    return {"result": choice}


def get_iptv_providers(db, device: dict) -> dict:
    """The provider list, decrypted for any paired device."""
    del device
    row = db.execute("SELECT * FROM playlist WHERE id=? AND deleted=0", (PROVIDERS_ID,)).fetchone()
    if row is None:
        return {"providers": [], "updatedMs": 0, "changeId": ""}
    raw = json.loads(open_secret(master_key(_dir(db) / "master.key"), row["secret"]))
    return {
        "providers": _clean_providers(raw.get("providers")),
        "updatedMs": row["updated_ms"],
        "changeId": row["change_id"],
    }


def push(db, device: dict, body: dict) -> dict:
    results = []
    for change in body.get("changes") or []:
        profile_id = str(change.get("profileId", ""))
        _allow_profile(device, profile_id, db)
        results.append(apply_record(
            db, profile_id, str(change.get("entity", "")), str(change.get("key", "")),
            str(change.get("op", "upsert")), json.dumps(change.get("payload") or {}),
            int(change.get("updatedMs") or 0), str(change.get("changeId", "")), device["id"],
        ))
    db.commit()
    return {"results": results}


MAX_PULL_LIMIT = 1000
DEFAULT_PULL_LIMIT = 500


def sync_pull(db, device: dict, profile_id: str, cursor: int, limit: int = DEFAULT_PULL_LIMIT) -> dict:
    _allow_profile(device, profile_id, db)
    limit = max(1, min(MAX_PULL_LIMIT, int(limit)))
    # The incoming cursor is the last page this device says it applied; a response that
    # never reached the client must remain available, so never record the returned cursor.
    record_cursor(db, device["id"], profile_id, cursor)
    db.commit()
    nxt, changes, more = pull(db, [profile_id], cursor, limit)
    # Pruning and VACUUM run in [maintain] on a timer, never while a pull is being answered:
    # on a slow receiver a VACUUM took long enough for the TV to give up on the response.
    return {"cursor": nxt, "changes": changes, "limit": limit, "more": more}


def maintain(db) -> int:
    """Background housekeeping: drop history every active device applied, then compact."""
    removed = prune_changes(db)
    if removed >= 1000:
        compact(db)
    return removed


def make_backup(db, device: dict) -> dict:
    require_admin(device)
    data = _dir(db)
    target = backup(data / "sync.db", data / "master.key", data / "backups")
    return {"path": str(target)}


def list_backups(db, device: dict) -> dict:
    require_admin(device)
    root = _dir(db) / "backups"
    folders = sorted((p for p in root.glob("enigmacast-sync-*") if (p / "sync.db").is_file()), reverse=True) if root.is_dir() else []
    return {"backups": [str(p) for p in folders]}


def restore_backup(db, device: dict, folder: str) -> dict:
    """Restores a backup made by POST /api/v1/backups into the open database.

    The database is never copied over while it is open: the snapshot is written into the live
    connection with SQLite's backup API (the caller holds the API lock), after a safety backup.
    The Sync API is restarted shortly after the answer so a restored master.key is loaded.
    """
    import sqlite3

    require_admin(device)
    data = _dir(db)
    root = (data / "backups").resolve()
    target = Path(folder).resolve()
    if target.parent != root or not (target / "sync.db").is_file():
        raise ApiError(400, "unknown backup")
    db.commit()
    # Own folder: a backup made in the same second would have the same name.
    safety = backup(data / "sync.db", data / "master.key", data / "backups" / "before-restore")
    source = sqlite3.connect(str(target / "sync.db"))
    try:
        source.backup(db)
    finally:
        source.close()
    _set_meta(db, "data_dir", str(data))
    db.commit()
    key = target / "master.key"
    if key.is_file():
        restore_key = data / "master.key"
        import shutil
        shutil.copy2(key, restore_key)
        try:
            restore_key.chmod(0o600)
        except OSError:
            pass
    _restart_later()
    return {"restored": str(target), "safetyBackup": str(safety), "restarting": True}


def _restart_later(script: str = "/etc/init.d/enigmacast-sync") -> None:
    """Restarts the Sync API two seconds from now, after this answer was sent. No shell input."""
    import subprocess

    if not Path(script).is_file():
        return
    try:
        subprocess.Popen(["/bin/sh", "-c", f"sleep 2; exec {script} restart"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def _allow_profile(device: dict, profile_id: str, db) -> None:
    """Any paired EnigmaCast TV may sync every profile. Revoked devices never reach this."""
    del device, profile_id, db


def assign_profiles(db, device: dict, device_id: str, profile_ids: list[str]) -> dict:
    require_admin(device)
    _set_meta(db, f"device-profiles:{device_id}", json.dumps(profile_ids))
    db.commit()
    return {"deviceId": device_id, "profiles": profile_ids}


def _bearer(headers: dict) -> str:
    raw = headers.get("authorization") or headers.get("Authorization") or ""
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return ""


def _b64(value: str) -> bytes:
    import base64
    try:
        return base64.b64decode(value)
    except Exception as exc:
        raise ApiError(400, "bad base64") from exc


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _now() -> int:
    return int(time.time() * 1000)
