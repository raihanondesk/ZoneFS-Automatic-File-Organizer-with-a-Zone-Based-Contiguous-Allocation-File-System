import os
import tempfile
import time
import unittest
from pathlib import Path

from zonefs.service import ZoneFSApp


def wait_for(condition, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


class MirrorTests(unittest.TestCase):
    """ZoneFS follows what happens to the real files in the organized folders."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.app = ZoneFSApp(self.dir, disk_mb=16)
        self.app.stable_interval = 0.1
        self.organized = self.app.output

    def tearDown(self):
        self.app.close()
        self.tmp.cleanup()

    def names(self):
        return sorted(i.name for i in self.app.fs.list_files())

    def drop(self, name, data=None):
        """Put a file in the inbox and wait until it is organized and stored."""
        (self.app.inbox / name).write_bytes(data or os.urandom(9000))
        self.assertTrue(wait_for(lambda: self.app.fs.exists(name)
                                 and self.app.real_file(name) is not None))

    def settle(self):
        self.assertTrue(self.app.mirror.wait_idle())
        time.sleep(1.5)  # Windows reports changes about a second late
        self.assertTrue(self.app.mirror.wait_idle())

    def test_deleting_the_real_file_deletes_it_from_zonefs(self):
        self.app.start_watching()
        self.drop("photo.jpg")
        self.drop("notes.txt")
        real = self.organized / "Images" / "photo.jpg"
        self.assertEqual(Path(self.app.real_file("photo.jpg")), real)
        real.unlink()
        self.assertTrue(wait_for(lambda: not self.app.fs.exists("photo.jpg")))
        self.assertEqual(self.names(), ["notes.txt"])
        self.assertIsNone(self.app.real_file("photo.jpg"))
        details = [r[6] for r in self.app.db.recent() if r[1] == "delete"]
        self.assertIn("real file deleted", details[0])

    def test_rename_keeps_the_data_and_follows_the_file(self):
        self.app.start_watching()
        self.drop("song.mp3")
        old = self.organized / "Audio" / "song.mp3"
        new = self.organized / "Audio" / "renamed.mp3"
        old.rename(new)
        self.assertTrue(wait_for(lambda: self.app.real_file("song.mp3") is not None
                                 and Path(self.app.real_file("song.mp3")) == new))
        self.settle()
        self.assertEqual(self.names(), ["song.mp3"])  # same data, nothing re-stored
        new.unlink()
        self.assertTrue(wait_for(lambda: self.names() == []))

    def test_a_restored_file_is_stored_again(self):
        self.app.start_watching()
        data = os.urandom(12000)
        self.drop("cv.pdf", data)
        real = self.organized / "Documents" / "cv.pdf"
        real.unlink()
        self.assertTrue(wait_for(lambda: self.names() == []))
        real.write_bytes(data)  # e.g. restored from the Recycle Bin
        self.assertTrue(wait_for(lambda: self.app.fs.exists("cv.pdf")))
        self.assertEqual(self.app.fs.read_file("cv.pdf"), data)
        self.settle()
        self.assertEqual(self.names(), ["cv.pdf"])  # stored once, not twice

    def test_organizing_a_file_stores_it_only_once(self):
        self.app.start_watching()
        for i in range(5):
            (self.app.inbox / f"pic{i}.png").write_bytes(os.urandom(5000))
        self.assertTrue(wait_for(lambda: len(self.names()) == 5))
        self.settle()
        self.assertEqual(len(self.names()), 5)

    def test_changes_while_not_watching_are_caught_up(self):
        self.app.start_watching()
        self.drop("a.jpg")
        self.drop("b.jpg")
        self.app.stop_watching()
        (self.organized / "Images" / "a.jpg").unlink()             # deleted while closed
        (self.organized / "Images" / "new.jpg").write_bytes(b"x")  # added while closed
        self.app.start_watching()
        self.assertTrue(wait_for(lambda: self.names() == ["b.jpg", "new.jpg"]))

    def test_files_stored_before_links_existed_are_linked_from_history(self):
        self.app.start_watching()
        self.drop("old.jpg")
        self.drop("old2.jpg")
        self.app.stop_watching()
        self.app.db.clear_links()  # as if stored by the version without links
        self.app.db.set("links_ready", "0")
        (self.organized / "Images" / "old.jpg").unlink()
        self.app.start_watching()
        self.assertTrue(wait_for(lambda: self.names() == ["old2.jpg"]))
        self.assertIsNotNone(self.app.real_file("old2.jpg"))

    def test_delete_in_the_app_can_also_delete_the_real_file(self):
        self.app.start_watching()
        self.drop("keep.txt")
        self.drop("both.txt")
        self.app.delete("keep.txt")  # ZoneFS copy only
        self.assertTrue((self.organized / "Documents" / "keep.txt").exists())
        self.app.delete("both.txt", delete_real=True)
        self.assertFalse((self.organized / "Documents" / "both.txt").exists())
        self.settle()
        self.assertEqual(self.names(), [])  # keep.txt stays out; nothing re-stored or failed
        errors = [r for r in self.app.db.recent() if r[1] == "error"]
        self.assertEqual(errors, [])

        # once the kept-out file is gone, the choice is forgotten: restoring it stores it
        keep = self.organized / "Documents" / "keep.txt"
        data = keep.read_bytes()
        keep.unlink()
        self.settle()
        keep.write_bytes(data)
        self.assertTrue(wait_for(lambda: self.names() == ["keep.txt"]))


if __name__ == "__main__":
    unittest.main()
