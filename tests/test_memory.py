import tempfile
import unittest
from pathlib import Path
from unittest import mock

from enigmacast_sync import SERVER_VERSION, service
from enigmacast_sync.service import health, parse_meminfo, receiver_memory

MEMINFO = """MemTotal:         506472 kB
MemFree:           31240 kB
MemAvailable:     187904 kB
Buffers:           11200 kB
Cached:           160000 kB
"""


class MemoryTests(unittest.TestCase):
    def test_available_and_total_in_bytes(self):
        self.assertEqual(parse_meminfo(MEMINFO), {"availableBytes": 187904 * 1024, "totalBytes": 506472 * 1024})

    def test_old_kernel_without_memavailable_uses_memfree(self):
        text = "MemTotal: 262144 kB\nMemFree: 65536 kB\nCached: 1000 kB\n"
        self.assertEqual(parse_meminfo(text), {"availableBytes": 65536 * 1024, "totalBytes": 262144 * 1024})

    def test_garbage_or_missing_total_gives_none(self):
        self.assertIsNone(parse_meminfo(""))
        self.assertIsNone(parse_meminfo("MemFree: 100 kB\n"))
        self.assertIsNone(parse_meminfo("MemTotal: abc kB\nMemFree: 1 kB\n"))
        self.assertIsNone(parse_meminfo("MemTotal: 0 kB\nMemFree: 0 kB\n"))

    def test_available_never_above_total(self):
        self.assertEqual(parse_meminfo("MemTotal: 100 kB\nMemAvailable: 200 kB\n")["availableBytes"], 100 * 1024)

    def test_unreadable_file_gives_none(self):
        self.assertIsNone(receiver_memory(Path(tempfile.gettempdir()) / "no-such-meminfo-enigmacast"))

    def test_health_reports_memory_next_to_the_old_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "meminfo"
            source.write_text(MEMINFO, encoding="ascii")
            with mock.patch.object(service, "MEMINFO", source):
                answer = health()
        self.assertEqual(answer["ok"], True)
        self.assertEqual(answer["service"], "enigmacast-sync")
        self.assertEqual(answer["version"], SERVER_VERSION)
        self.assertEqual(answer["memory"], {"availableBytes": 187904 * 1024, "totalBytes": 506472 * 1024})

    def test_health_without_meminfo_has_no_memory_field(self):
        with mock.patch.object(service, "MEMINFO", Path(tempfile.gettempdir()) / "no-such-meminfo-enigmacast"):
            answer = health()
        self.assertNotIn("memory", answer)
        self.assertEqual(answer["version"], SERVER_VERSION)


if __name__ == "__main__":
    unittest.main()
