import tempfile
import time
import unittest
from pathlib import Path

from zonefs.config import classify, is_temporary
from zonefs.organizer import FileOrganizer


class ClassifyTests(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(classify("photo.JPG"), "Images")
        self.assertEqual(classify("report.pdf"), "Documents")
        self.assertEqual(classify("clip.mp4"), "Videos")
        self.assertEqual(classify("song.mp3"), "Audio")
        self.assertEqual(classify("setup.exe"), "Others")
        self.assertEqual(classify("noextension"), "Others")

    def test_temporary(self):
        self.assertTrue(is_temporary("movie.mp4.crdownload"))
        self.assertTrue(is_temporary("~$report.docx"))
        self.assertFalse(is_temporary("report.docx"))


class OrganizerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.inbox, self.out = root / "Inbox", root / "Organized"
        self.events = []
        self.org = FileOrganizer(self.inbox, self.out, on_organized=self.events.append,
                                 stable_interval=0.05, rescan_interval=0.5)
        self.org.start()
        time.sleep(0.3)  # let the Windows watcher attach

    def tearDown(self):
        self.org.stop()
        self.tmp.cleanup()

    def test_watch_classify_and_move(self):
        files = {"holiday.jpg": b"img", "notes.txt": b"text", "clip.mp4": b"vid",
                 "song.mp3": b"aud", "tool.exe": b"bin"}
        for name, data in files.items():
            (self.inbox / name).write_bytes(data)
        time.sleep(0.5)
        self.assertTrue(self.org.wait_idle())
        for name, data in files.items():
            dest = self.out / classify(name) / name
            self.assertEqual(dest.read_bytes(), data, name)
        self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertEqual(len(self.events), 5)

    def test_duplicate_names_are_not_overwritten(self):
        (self.out / "Documents").mkdir(parents=True)
        (self.out / "Documents" / "a.txt").write_bytes(b"old")
        (self.inbox / "a.txt").write_bytes(b"new")
        time.sleep(0.5)
        self.assertTrue(self.org.wait_idle())
        self.assertEqual((self.out / "Documents" / "a.txt").read_bytes(), b"old")
        self.assertEqual((self.out / "Documents" / "a (1).txt").read_bytes(), b"new")

    def test_partial_download_waits_for_rename(self):
        part = self.inbox / "movie.mp4.crdownload"
        part.write_bytes(b"x" * 1000)
        time.sleep(0.4)
        self.assertTrue(part.exists(), "partial download must be left alone")
        part.rename(self.inbox / "movie.mp4")
        time.sleep(0.5)
        self.assertTrue(self.org.wait_idle())
        self.assertTrue((self.out / "Videos" / "movie.mp4").exists())


if __name__ == "__main__":
    unittest.main()
