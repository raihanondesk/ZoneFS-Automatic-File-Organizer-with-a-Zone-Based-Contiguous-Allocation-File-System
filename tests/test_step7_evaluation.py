import os
import tempfile
import unittest

from zonefs import evaluate as ev


class EvaluationTests(unittest.TestCase):
    def test_workload_is_reproducible(self):
        self.assertEqual(ev.generate_workload(5, 300, 4000), ev.generate_workload(5, 300, 4000))

    def test_baseline_first_fit_and_best_fit(self):
        with tempfile.TemporaryDirectory() as tmp:
            for strategy, expected in (("first", 10), ("best", 30)):
                b = ev.ContiguousBaseline(os.path.join(tmp, f"{strategy}.img"), 100, 10,
                                          strategy)
                for name, blocks in [("a", 10), ("hole1", 8), ("b", 2), ("hole2", 3),
                                     ("c", 5)]:
                    b.create(name, blocks * 4096)
                b.delete("hole1")                 # 8-block hole at 20
                b.delete("hole2")                 # 3-block hole at 30
                b.create("new", 3 * 4096)
                start = b.files["new"][0]
                self.assertEqual(start, 20 if strategy == "first" else 30)
                b.close()

    def test_baseline_reports_fragmentation_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = ev.ContiguousBaseline(os.path.join(tmp, "f.img"), 30, 0, "first")
            for i in range(6):
                b.create(f"f{i}", 5 * 4096)       # disk completely full
            b.delete("f1")
            b.delete("f3")                        # 10 free blocks, in two holes of 5
            with self.assertRaises(ev.AllocationFailed) as ctx:
                b.create("big", 8 * 4096)
            self.assertEqual(ctx.exception.reason, "fragmentation")
            b.close()

    def test_small_comparison_run(self):
        res = ev.run_all(None, disk_mb=8, n_ops=200, seeds=(1,), progress=lambda m: None)
        z = res["ZoneFS"][0]
        self.assertEqual(z["failed_frag"], 0)
        self.assertAlmostEqual(z["type_spread"], 1.0)
        self.assertLessEqual(z["holes_final"], 10)  # a zone tail + a gap per zone at most
        summary = ev.summarize(res)
        self.assertEqual(len(ev.table_rows(summary)), len(ev.METRICS))
        self.assertEqual(len(ev.findings(summary)), 5)


if __name__ == "__main__":
    unittest.main()
