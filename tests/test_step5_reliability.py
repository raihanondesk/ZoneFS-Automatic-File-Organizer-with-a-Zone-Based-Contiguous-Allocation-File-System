import os
import random
import tempfile
import threading
import unittest

from zonefs.fs import SimulatedCrash, ZoneFS, ZoneFSError

BS = 4096


def blob(blocks: float, seed: int) -> bytes:
    return random.Random(seed).randbytes(int(blocks * BS))


class CrashRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "disk.img")

    def tearDown(self):
        self.tmp.cleanup()

    def power_cut(self, fs):
        """Drop the in-memory state without any clean-up, like a power cut."""
        fs.disk.close()

    def reopen_and_verify(self, expected: dict, maybe: dict | None = None) -> ZoneFS:
        fs = ZoneFS.open(self.path)
        self.assertEqual(fs.check(), [], fs.recovery)
        for name, data in expected.items():
            self.assertEqual(fs.read_file(name), data, name)
        for name, options in (maybe or {}).items():   # the interrupted operation
            got = fs.read_file(name) if fs.exists(name) else None
            self.assertIn(got, options, name)
        return fs

    def test_crash_at_every_point_of_a_compaction(self):
        crashed = 0
        for k in range(0, 60, 3):
            fs = ZoneFS.format(self.path, size_mb=8)
            files = {f"f{i}.png": blob(n, i) for i, n in enumerate([3, 2, 40, 7, 90, 1])}
            for n, d in files.items():
                fs.write_file(n, d)
            fs.fail_after = k
            try:
                fs.delete_file("f1.png")             # 4 files slide 2 blocks left
                fs.close()
            except SimulatedCrash:
                crashed += 1
                self.power_cut(fs)
            del files["f1.png"]
            self.reopen_and_verify(files).close()
        self.assertGreater(crashed, 10)

    def test_crash_during_zone_shift(self):
        for k in range(0, 40, 4):
            fs = ZoneFS.format(self.path, size_mb=8)
            docs = {f"d{i}.pdf": blob(30, i) for i in range(6)}
            for n, d in docs.items():
                fs.write_file(n, d)
            fs.expand_zone("Images", 160)
            big = blob(420, 99)                       # forces Documents to shift right
            fs.fail_after = k
            try:
                fs.write_file("big.jpg", big)
                fs.close()
            except SimulatedCrash:
                self.power_cut(fs)
            self.reopen_and_verify(docs, {"big.jpg": [None, big]}).close()

    def test_crash_while_growing_file_moves(self):
        for k in range(0, 30, 2):
            fs = ZoneFS.format(self.path, size_mb=8)
            files = {"a.txt": blob(5, 1), "b.txt": blob(20, 2), "c.txt": blob(3, 3)}
            for n, d in files.items():
                fs.write_file(n, d)
            fs.fail_after = k
            try:
                fs.append_file("a.txt", blob(10, 4))
                fs.close()
            except SimulatedCrash:
                self.power_cut(fs)
            old = files.pop("a.txt")
            self.reopen_and_verify(files, {"a.txt": [old, old + blob(10, 4)]}).close()

    def test_crash_before_any_copy_is_undone(self):
        fs = ZoneFS.format(self.path, size_mb=8)
        fs.write_file("a.mp3", blob(4, 1))
        fs.write_file("b.mp3", blob(50, 2))
        fs.fail_after = 0
        with self.assertRaises(SimulatedCrash):
            fs.delete_file("a.mp3")
        self.power_cut(fs)
        fs = self.reopen_and_verify({"b.mp3": blob(50, 2)})
        self.assertTrue(fs.recovery["journal"].startswith("undone"))
        self.assertIn("closed gaps in Audio (1 files moved)", fs.recovery["repairs"])
        fs.close()

    def test_random_operations_with_random_crashes(self):
        rng = random.Random(2026)
        fs = ZoneFS.format(self.path, size_mb=8)
        model: dict[str, bytes] = {}
        exts = [".jpg", ".pdf", ".mp4", ".mp3", ".bin"]
        for step in range(250):
            names = list(model)
            op = rng.choice(["write", "write", "delete", "append", "expand", "shrink"])
            if rng.random() < 0.25:
                fs.fail_after = rng.randint(0, 20)
            maybe = {}
            try:
                if op == "write" or not names:
                    name = f"file{step}{rng.choice(exts)}"
                    data = blob(rng.uniform(0.1, 60), step)
                    maybe = {name: [None, data]}
                    fs.write_file(name, data)
                    model[name] = data
                elif op == "delete":
                    name = rng.choice(names)
                    maybe = {name: [None]}
                    del model[name]
                    fs.delete_file(name)
                elif op == "append":
                    name = rng.choice(names)
                    extra = blob(rng.uniform(0.1, 30), step)
                    maybe = {name: [model[name], model[name] + extra]}
                    old = model.pop(name)
                    fs.append_file(name, extra)
                    model[name] = old + extra
                elif op == "expand":
                    fs.expand_zone(rng.randrange(5), rng.randint(1, 80))
                else:
                    fs.shrink_zone(rng.randrange(5), rng.randint(1, 80))
                maybe = {}
                fs.fail_after = None
            except SimulatedCrash:
                self.power_cut(fs)
                fs = self.reopen_and_verify(model, maybe)
                for name in maybe:                       # learn what survived
                    if fs.exists(name):
                        model[name] = fs.read_file(name)
                    else:
                        model.pop(name, None)
            except ZoneFSError:                         # disk full / refused shrink
                fs.fail_after = None
                for name, options in maybe.items():
                    if options[0] is not None:
                        model[name] = options[0]
            self.assertEqual(fs.check(), [], f"step {step} {op}")
        fs.close()
        self.reopen_and_verify(model).close()


class ConcurrencyTests(unittest.TestCase):
    def test_parallel_writers_never_share_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            fs = ZoneFS.format(os.path.join(tmp, "disk.img"), size_mb=16)
            written, errors = {}, []

            def worker(t: int):
                rng = random.Random(t)
                try:
                    for i in range(25):
                        name = f"t{t}_{i}{rng.choice(['.jpg', '.pdf', '.mp3'])}"
                        data = blob(rng.uniform(0.5, 8), t * 100 + i)
                        fs.write_file(name, data)
                        written[name] = data
                        if i % 5 == 4:
                            victim = f"t{t}_{i - 2}"
                            for n in [k for k in written if k.startswith(victim + ".")]:
                                fs.delete_file(n)
                                written.pop(n)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(fs.check(), [])
            blocks = [b for f in fs.list_files() for b in range(f.start, f.end)]
            self.assertEqual(len(blocks), len(set(blocks)))  # no block given out twice
            for name, data in written.items():
                self.assertEqual(fs.read_file(name), data)
            fs.close()


if __name__ == "__main__":
    unittest.main()
