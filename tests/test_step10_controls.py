import os
import tempfile
import time
import unittest
from pathlib import Path

from zonefs import background as bg
from zonefs.disk import ZoneFSError
from zonefs.service import ZoneFSApp


class ResizeAndDeleteAllTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.app = ZoneFSApp(self.dir, disk_mb=16)

    def tearDown(self):
        self.app.close()
        self.tmp.cleanup()

    def test_resize_to_an_exact_size(self):
        lim = self.app.zone_limits("Images")
        start = lim["length"]
        self.assertEqual(lim["max"], start + self.app.fs.unassigned_blocks())
        r = self.app.resize_zone("Images", start + 100)          # grow
        self.assertEqual((r["change"], self.app.zone_limits("Images")["length"]),
                         (100, start + 100))
        r = self.app.resize_zone("Images", start - 50)           # shrink
        self.assertEqual(self.app.zone_limits("Images")["length"], start - 50)
        self.assertEqual(r["change"], -150)
        self.assertEqual(self.app.resize_zone("Images", start - 50)["change"], 0)  # same
        self.assertEqual(self.app.fs.check(), [])

    def test_resize_refuses_impossible_sizes_and_changes_nothing(self):
        src = self.dir / "big.jpg"
        src.write_bytes(os.urandom(200 * 4096))
        self.app.import_files([src])
        lim = self.app.zone_limits("Images")
        with self.assertRaisesRegex(ZoneFSError, "in use"):
            self.app.resize_zone("Images", lim["used"] - 1)
        with self.assertRaisesRegex(ZoneFSError, "unassigned"):
            self.app.resize_zone("Images", lim["max"] + 1)
        self.assertEqual(self.app.zone_limits("Images"), lim)
        self.app.resize_zone("Images", lim["max"])  # every unassigned block
        self.assertEqual(self.app.fs.unassigned_blocks(), 0)
        self.assertEqual(self.app.fs.read_file("big.jpg"), src.read_bytes())

    def test_delete_all_empties_the_disk_but_not_the_pc(self):
        srcs = []
        for name in ("a.jpg", "b.pdf", "c.mp3", "d.zip"):
            p = self.dir / name
            p.write_bytes(os.urandom(5000))
            srcs.append(p)
        self.app.import_files(srcs)
        organized = sorted(self.app.output.rglob("*.*"))
        self.assertEqual(len(organized), 4)
        self.assertEqual(self.app.delete_all(), 4)
        self.assertEqual(self.app.fs.list_files(), [])
        self.assertEqual(self.app.fs.usage()["used"], 0)
        self.assertEqual(self.app.fs.check(), [])
        self.assertTrue(all(p.exists() for p in srcs))                    # originals kept
        self.assertEqual(sorted(self.app.output.rglob("*.*")), organized)  # organized kept
        self.app.sync_folders()  # the mirror must not store them straight back
        self.assertEqual(self.app.fs.list_files(), [])
        self.assertEqual(self.app.delete_all(), 0)


class BackgroundTests(unittest.TestCase):
    def test_single_instance(self):
        port = 47000 + os.getpid() % 1000
        first = bg.SingleInstance(port)
        self.assertTrue(first.acquire())
        second = bg.SingleInstance(port)
        self.assertFalse(second.acquire())  # another ZoneFS runs: it is asked to show
        self.assertEqual(first.requests.get(timeout=3), "show")
        first.release()
        third = bg.SingleInstance(port)
        self.assertTrue(third.acquire())   # free again once the first one has quit
        third.release()

    def test_start_with_windows_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.assertFalse(bg.startup_enabled(folder))
            path = bg.set_startup(True, "C:/x/ZoneFS/main.py", "C:/x/ZoneFS/workspace", folder)
            self.assertTrue(bg.startup_enabled(folder))
            text = path.read_text(encoding="utf-8")
            self.assertIn("--background", text)
            self.assertIn("main.py", text)
            self.assertIn("pythonw", text.lower())
            self.assertIn(", 0, False", text)  # 0 = hidden window
            bg.set_startup(False, "C:/x/ZoneFS/main.py", folder=folder)
            self.assertFalse(bg.startup_enabled(folder))


if __name__ == "__main__":
    unittest.main()
