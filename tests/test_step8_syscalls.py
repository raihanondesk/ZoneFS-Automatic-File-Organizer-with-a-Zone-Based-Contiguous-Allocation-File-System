import os
import tempfile
import unittest
from pathlib import Path

from zonefs import syscalls
from zonefs.fs import ZoneFS
from zonefs.syscalls import LOG


class SyscallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        LOG.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def test_binary_data_is_not_changed(self):
        # \n, \r\n and byte 26 (Ctrl+Z) would be altered in Windows text mode
        data = b"line\nline\r\n\x1a\x00" + os.urandom(5000)
        path = self.dir / "a.bin"
        syscalls.write_file(path, data)
        self.assertEqual(syscalls.read_file(path), data)
        self.assertEqual(path.read_bytes(), data)

    def test_calls_are_counted_and_logged(self):
        path = self.dir / "b.bin"
        fd = syscalls.sys_open(path, os.O_RDWR | os.O_CREAT)
        syscalls.write_all(fd, b"hello world")
        syscalls.sys_lseek(fd, 6)
        self.assertEqual(syscalls.read_exact(fd, 5), b"world")
        syscalls.sys_close(fd)
        total, counts, nbytes, recent = LOG.snapshot()
        self.assertEqual(counts, {"open": 1, "write": 1, "lseek": 1, "read": 1, "close": 1})
        self.assertEqual(total, 5)
        self.assertEqual(nbytes["write"], 11)
        self.assertEqual([r[2] for r in recent], ["open", "write", "lseek", "read", "close"])
        self.assertIn("O_RDWR", recent[0][3])

    def test_copy_never_overwrites_and_move_renames(self):
        src, dst = self.dir / "src.txt", self.dir / "dst.txt"
        src.write_bytes(b"new")
        dst.write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            syscalls.copy_file(src, dst)
        self.assertEqual(dst.read_bytes(), b"old")
        moved = self.dir / "moved.txt"
        syscalls.move_file(src, moved)
        self.assertFalse(src.exists())
        self.assertEqual(moved.read_bytes(), b"new")
        self.assertEqual(LOG.snapshot()[1]["rename"], 1)

    def test_errors_are_logged_and_raised(self):
        with self.assertRaises(FileNotFoundError):
            syscalls.sys_open(self.dir / "missing.bin", os.O_RDONLY)
        call, result = LOG.snapshot()[3][-1][2], LOG.snapshot()[3][-1][4]
        self.assertEqual(call, "open")
        self.assertTrue(result.startswith("error"))

    def test_zonefs_disk_io_goes_through_system_calls(self):
        fs = ZoneFS.format(self.dir / "disk.img", size_mb=4)
        LOG.clear()
        data = os.urandom(50_000)
        fs.write_file("photo.jpg", data)
        counts = LOG.snapshot()[1]
        self.assertGreater(counts.get("write", 0), 0)
        self.assertGreater(counts.get("lseek", 0), 0)
        LOG.clear()
        self.assertEqual(fs.read_file("photo.jpg"), data)
        self.assertGreater(LOG.snapshot()[1].get("read", 0), 0)
        fs.close()
        self.assertEqual(LOG.snapshot()[3][-1][2], "close")


if __name__ == "__main__":
    unittest.main()
