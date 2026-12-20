import os
import random
import tempfile
import unittest

from zonefs.fs import DiskFullError, ZoneError, ZoneFS

BS = 4096


def blob(blocks: float, seed: int) -> bytes:
    return random.Random(seed).randbytes(int(blocks * BS))


class ZoneManagementTests(unittest.TestCase):
    """8 MB disk: each zone is 239 blocks with a 160-block gap after it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fs = ZoneFS.format(os.path.join(self.tmp.name, "disk.img"), size_mb=8)
        self.z = {z.name: (z.start, z.length) for z in self.fs.zones}

    def tearDown(self):
        self.fs.close()
        self.tmp.cleanup()

    def assertHealthy(self):
        self.assertEqual(self.fs.check(), [])

    def test_full_zone_grows_into_the_gap_after_it(self):
        self.fs.write_file("big.jpg", blob(239, 1))       # fills Images exactly
        info = self.fs.write_file("more.jpg", blob(10, 2))
        grew = info["zone_grew"]
        self.assertEqual(grew["grew_by"], 10 + int(239 * 0.25))  # shortfall + 25% slack
        self.assertEqual(grew["zones_shifted"], [])
        self.assertEqual(self.fs.zone("Images").length, 239 + grew["grew_by"])
        self.assertEqual(self.fs.zone("Documents").start, self.z["Documents"][0])
        self.assertHealthy()

    def test_neighbour_zone_shifts_when_in_the_way(self):
        docs = {f"d{i}.pdf": blob(20, i) for i in range(5)}
        for n, d in docs.items():
            self.fs.write_file(n, d)
        self.fs.expand_zone("Images", 160)                # use up the whole gap
        self.assertEqual(self.fs.zone("Images").end, self.fs.zone("Documents").start)
        info = self.fs.write_file("huge.png", blob(399 + 30, 9))  # 30 more than it has
        grew = info["zone_grew"]["grew_by"]
        self.assertGreaterEqual(grew, 30)
        self.assertEqual(info["zone_grew"]["zones_shifted"], ["Documents"])
        self.assertEqual(self.fs.zone("Documents").start, self.z["Documents"][0] + grew)
        for n, d in docs.items():                         # Documents data moved intact
            self.assertEqual(self.fs.read_file(n), d)
            self.assertEqual(self.fs.locate(n)["zone"], "Documents")
        self.assertHealthy()

    def test_last_zone_borrows_from_the_left(self):
        self.fs.write_file("a.exe", blob(50, 1))
        gap_after_others = self.fs.unassigned_ranges()[-1][1]
        self.fs.expand_zone("Others", gap_after_others + 25)
        self.assertEqual(self.fs.zone("Others").start, self.z["Others"][0] - 25)
        self.assertEqual(self.fs.read_file("a.exe"), blob(50, 1))
        self.assertHealthy()

    def test_disk_full_shows_error_and_changes_nothing(self):
        before = self.fs.zone_info()
        with self.assertRaises(DiskFullError):
            self.fs.write_file("enormous.mp4", blob(2500, 1))
        self.assertEqual(self.fs.zone_info(), before)
        self.assertEqual(self.fs.list_files(), [])
        self.assertHealthy()

    def test_free_space_in_other_zones_is_taken_back_before_disk_full(self):
        for name in ("Images", "Documents", "Videos", "Audio", "Others"):
            gap = next((g for s, g in self.fs.unassigned_ranges()
                        if s == self.fs.zone(name).end), 0)
            if gap:
                self.fs.expand_zone(name, gap)
        self.assertEqual(self.fs.unassigned_blocks(), 0)
        with self.assertRaises(DiskFullError):              # manual expand: pool only
            self.fs.expand_zone("Videos", 10)
        info = self.fs.write_file("long.mp4", blob(399 + 100, 5))  # needs 100 more
        self.assertGreaterEqual(sum(info["zone_grew"]["reclaimed"].values()), 100)
        self.assertEqual(self.fs.read_file("long.mp4"), blob(399 + 100, 5))
        self.assertHealthy()

    def test_file_never_spills_into_another_zone(self):
        for i in range(12):
            self.fs.write_file(f"v{i}.mp4", blob(40, i))
            self.fs.write_file(f"a{i}.mp3", blob(25, i + 100))
        for f in self.fs.list_files():
            z = self.fs.zones[f.zone]
            self.assertTrue(z.start <= f.start and f.end <= z.end, f.name)
        self.assertHealthy()

    def test_shrink_below_used_is_refused(self):
        self.fs.write_file("x.txt", blob(100, 1))
        with self.assertRaises(ZoneError):
            self.fs.shrink_zone("Documents", 200)          # would leave 39 < 100
        self.assertEqual(self.fs.zone("Documents").length, 239)
        free_before = self.fs.unassigned_blocks()
        self.fs.shrink_zone("Documents", 139)              # exactly down to used
        self.assertEqual(self.fs.zone("Documents").length, 100)
        self.assertEqual(self.fs.unassigned_blocks(), free_before + 139)
        self.assertHealthy()


if __name__ == "__main__":
    unittest.main()
