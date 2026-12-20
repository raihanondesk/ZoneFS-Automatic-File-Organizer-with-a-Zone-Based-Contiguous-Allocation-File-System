import os
import tempfile
import unittest

from zonefs.disk import (Disk, Inode, ZoneFSError, fit_name, get_bit, set_bits,
                         blocks_for)


class DiskImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "disk.img")
        self.disk = Disk.format(self.path, size_mb=8)

    def tearDown(self):
        self.disk.close()
        self.tmp.cleanup()

    def test_layout_and_superblock(self):
        sb = self.disk.sb
        self.assertEqual(os.path.getsize(self.path), 8 * 1024 * 1024)
        self.assertEqual(sb.total_blocks, 2048)
        self.assertEqual(sb.inode_blocks, 32)        # 1024 inodes x 128 bytes
        self.assertEqual(sb.data_start, 2 + 32 + 1 + 16)
        self.disk.close()
        again = Disk.open(self.path)
        self.assertEqual(again.sb, sb)
        again.close()

    def test_zones_are_separate_and_leave_unassigned_space(self):
        zones = self.disk.read_zones()
        self.assertEqual([z.name for z in zones],
                         ["Images", "Documents", "Videos", "Audio", "Others"])
        for a, b in zip(zones, zones[1:]):
            self.assertLess(a.end, b.start)  # a gap of unassigned space
        self.assertGreaterEqual(zones[0].start, self.disk.data_start)
        self.assertLessEqual(zones[-1].end, self.disk.total_blocks)

    def test_inode_round_trip(self):
        node = Inode(7, True, 2, 500, 3, 9000, 123.5, "clip.mp4")
        self.disk.write_inode(node)
        self.disk.close()
        self.disk = Disk.open(self.path)
        self.assertEqual(self.disk.read_inode(7), node)
        self.assertFalse(self.disk.read_inode(8).in_use)

    def test_bitmap_marks_metadata_used(self):
        bm = self.disk.read_bitmap()
        self.assertTrue(get_bit(bm, 0))
        self.assertTrue(get_bit(bm, self.disk.data_start - 1))
        self.assertFalse(get_bit(bm, self.disk.data_start))
        set_bits(bm, 100, 5, True)
        self.disk.write_bitmap(bm, 100, 104)
        self.assertTrue(get_bit(self.disk.read_bitmap(), 104))

    def test_data_blocks_and_cache(self):
        data = os.urandom(10_000)  # 3 blocks
        self.disk.write_data(200, data)
        self.assertEqual(self.disk.read_data(200, blocks_for(len(data)), len(data)), data)
        dev = self.disk.dev
        dev.read_block(300); dev.read_block(300); dev.read_block(300)
        self.assertGreaterEqual(dev.hits, 2)

    def test_bad_image_rejected(self):
        bad = os.path.join(self.tmp.name, "bad.img")
        with open(bad, "wb") as f:
            f.write(b"\0" * 4096)
        with self.assertRaises(ZoneFSError):
            Disk.open(bad)

    def test_long_names_keep_extension(self):
        name = fit_name("x" * 300 + ".pdf")
        self.assertTrue(name.endswith(".pdf"))
        self.assertLessEqual(len(name.encode()), 100)


if __name__ == "__main__":
    unittest.main()
