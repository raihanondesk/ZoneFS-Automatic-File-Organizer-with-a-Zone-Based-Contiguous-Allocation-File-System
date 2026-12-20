import os
import random
import tempfile
import unittest

from zonefs.fs import FileAlreadyExists, NoSuchFile, ZoneFS

BS = 4096


def blob(blocks: float, seed: int) -> bytes:
    """Recognisable test data of the given size in blocks."""
    return random.Random(seed).randbytes(int(blocks * BS))


class AllocatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "disk.img")
        self.fs = ZoneFS.format(self.path, size_mb=8)

    def tearDown(self):
        self.fs.close()
        self.tmp.cleanup()

    def assertHealthy(self):
        self.assertEqual(self.fs.check(), [])

    def test_files_go_to_their_zone_contiguously(self):
        a = self.fs.write_file("a.jpg", blob(8, 1))
        b = self.fs.write_file("b.jpg", blob(3, 2))
        doc = self.fs.write_file("report.pdf", blob(2, 3))
        images, docs = self.fs.zone("Images"), self.fs.zone("Documents")
        self.assertEqual((a["zone"], a["start"], a["count"]), ("Images", images.start, 8))
        self.assertEqual(b["start"], a["end"] + 1)          # right after the last file
        self.assertEqual(doc["start"], docs.start)
        self.assertEqual(b["blocks"], list(range(b["start"], b["start"] + 3)))
        self.assertHealthy()

    def test_data_round_trip_and_reopen(self):
        data = blob(5.3, 9)
        self.fs.write_file("song.mp3", data)
        self.fs.close()
        self.fs = ZoneFS.open(self.path)
        self.assertEqual(self.fs.read_file("song.mp3"), data)
        self.assertHealthy()

    def test_delete_slides_later_files_forward(self):
        data = {n: blob(c, i) for i, (n, c) in
                enumerate([("1.png", 4), ("2.png", 6), ("3.png", 2), ("4.png", 5)])}
        for n, d in data.items():
            self.fs.write_file(n, d)
        start = self.fs.zone("Images").start
        result = self.fs.delete_file("2.png")
        self.assertEqual(result["files_moved"], 2)
        self.assertEqual(self.fs.locate("3.png")["start"], start + 4)
        self.assertEqual(self.fs.locate("4.png")["start"], start + 6)
        self.assertEqual(self.fs.zone("Images").fill, 11)   # free space is the tail
        for n in ("1.png", "3.png", "4.png"):
            self.assertEqual(self.fs.read_file(n), data[n])
        self.assertHealthy()

    def test_growth_in_place_when_next_block_free(self):
        self.fs.write_file("a.txt", blob(2, 1))
        before = self.fs.locate("a.txt")
        info = self.fs.append_file("a.txt", blob(3, 2))
        self.assertFalse(info["moved"])
        self.assertEqual(info["start"], before["start"])
        self.assertEqual(info["count"], 5)
        self.assertEqual(self.fs.read_file("a.txt"), blob(2, 1) + blob(3, 2))
        self.assertHealthy()

    def test_growth_moves_file_when_next_block_taken(self):
        self.fs.write_file("a.txt", blob(2, 1))
        self.fs.write_file("b.txt", blob(3, 2))
        self.fs.write_file("c.txt", blob(1, 3))
        start = self.fs.zone("Documents").start
        info = self.fs.append_file("a.txt", blob(4, 4))
        self.assertTrue(info["moved"])
        # b and c slid forward into a's old place; a now sits after them.
        self.assertEqual(self.fs.locate("b.txt")["start"], start)
        self.assertEqual(self.fs.locate("c.txt")["start"], start + 3)
        self.assertEqual(info["start"], start + 4)
        self.assertEqual(self.fs.read_file("a.txt"), blob(2, 1) + blob(4, 4))
        self.assertEqual(self.fs.read_file("b.txt"), blob(3, 2))
        self.assertHealthy()

    def test_errors(self):
        self.fs.write_file("a.txt", b"hi")
        with self.assertRaises(FileAlreadyExists):
            self.fs.write_file("a.txt", b"again")
        with self.assertRaises(NoSuchFile):
            self.fs.delete_file("missing.txt")

    def test_empty_file_gets_one_block(self):
        info = self.fs.write_file("empty.txt", b"")
        self.assertEqual(info["count"], 1)
        self.assertEqual(self.fs.read_file("empty.txt"), b"")


if __name__ == "__main__":
    unittest.main()
