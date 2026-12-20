import os
import tempfile
import time
import unittest
from pathlib import Path

from zonefs.disk import ZoneFSError
from zonefs.service import ZoneFSApp


class ServiceTests(unittest.TestCase):
    def test_inbox_files_end_up_in_zonefs_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = ZoneFSApp(tmp, disk_mb=16)
            app.start_watching()
            time.sleep(0.5)
            files = {"cat.png": os.urandom(20_000), "cv.pdf": os.urandom(9_000),
                     "talk.mp4": os.urandom(150_000), "beat.mp3": os.urandom(40_000)}
            for name, data in files.items():
                (app.inbox / name).write_bytes(data)
            deadline = time.time() + 15
            while time.time() < deadline and len(app.fs.list_files()) < len(files):
                time.sleep(0.2)
            app.stop_watching()
            for name, data in files.items():
                self.assertEqual(app.fs.read_file(name), data)
            self.assertEqual(app.fs.locate("talk.mp4")["zone"], "Videos")
            self.assertTrue((Path(tmp) / "Organized" / "Videos" / "talk.mp4").exists())
            actions = [row[1] for row in app.db.recent()]
            self.assertEqual(actions.count("organize"), 4)
            self.assertEqual(actions.count("store"), 4)

            # a second file with the same name gets a unique name inside ZoneFS
            src = Path(tmp) / "cat.png"
            src.write_bytes(b"other")
            self.assertEqual(app.store(src)["name"], "cat (1).png")

            # settings survive a restart
            app.set_folders(inbox=Path(tmp) / "Elsewhere")
            app.close()
            again = ZoneFSApp(tmp)
            self.assertEqual(again.inbox, Path(tmp) / "Elsewhere")
            self.assertEqual(len(again.fs.list_files()), 5)
            again.close()

    def test_folder_pairs_share_one_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            app = ZoneFSApp(tmp, disk_mb=16)
            app.update_pair(0, inbox=tmp / "A", output=tmp / "a")
            app.add_pair(tmp / "B", tmp / "b")
            with self.assertRaises(ZoneFSError):  # a folder can be watched by one pair only
                app.add_pair(tmp / "B", tmp / "elsewhere")
            app.start_watching()
            time.sleep(0.5)
            (tmp / "A" / "photo.jpg").write_bytes(os.urandom(30_000))
            (tmp / "B" / "photo.jpg").write_bytes(os.urandom(30_000))  # same name, other pair
            (tmp / "B" / "notes.txt").write_bytes(b"hello")
            deadline = time.time() + 15
            while time.time() < deadline and len(app.fs.list_files()) < 3:
                time.sleep(0.2)
            app.stop_watching()

            # each pair sorts into its own organized folder...
            self.assertTrue((tmp / "a" / "Images" / "photo.jpg").exists())
            self.assertTrue((tmp / "b" / "Images" / "photo.jpg").exists())
            self.assertTrue((tmp / "b" / "Documents" / "notes.txt").exists())
            self.assertFalse((tmp / "a" / "Documents").exists())
            # ...but every file is stored on the same disk, in its type's zone
            names = sorted(i.name for i in app.fs.list_files())
            self.assertEqual(names, ["notes.txt", "photo (1).jpg", "photo.jpg"])
            images = next(z for z in app.fs.zone_info() if z["zone"] == "Images")
            self.assertEqual(images["files"], 2)  # both photos in the one Images zone

            # the Add files button can target any organized folder
            src = tmp / "cv.pdf"
            src.write_bytes(b"pdf")
            self.assertEqual(app.import_files([src], tmp / "b"), (1, []))
            self.assertTrue((tmp / "b" / "Documents" / "cv.pdf").exists())

            # pairs survive a restart; the last pair cannot be removed
            app.close()
            again = ZoneFSApp(tmp)
            self.assertEqual(again.pairs, [(tmp / "A", tmp / "a"), (tmp / "B", tmp / "b")])
            again.remove_pair(0)
            with self.assertRaises(ZoneFSError):
                again.remove_pair(0)
            again.close()


if __name__ == "__main__":
    unittest.main()
