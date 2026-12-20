"""Step 7 - evaluation: ZoneFS vs first-fit vs best-fit contiguous allocation.

The same workload (a seeded sequence of creates, deletes and file growth)
is run through three allocators. All three write real data to a disk image
of the same size, so timings include real disk I/O.

  ZoneFS      zones by type, packed with compaction, journaled (this project)
  First-fit   one contiguous area, first hole that is big enough, no compaction
  Best-fit    one contiguous area, smallest hole that is big enough, no compaction

Metrics
  external fragmentation  1 - largest free run / total free blocks (0% = one piece)
  free holes              separate runs of free blocks on the disk
  failed (fragmentation)  requests refused although enough free space existed
  failed (disk full)      requests refused because the disk really was full
  blocks moved            blocks of file data copied to make room
  type spread             span of a type's files / blocks they use (1.0 = side by side)
  time                    wall-clock seconds for the whole workload
"""
import csv
import os
import random
import tempfile
import time
from pathlib import Path

from .config import BLOCK_SIZE, CATEGORIES, classify
from .disk import BlockDevice, DiskFullError, blocks_for, create_image
from .syscalls import sys_unlink
from .fs import ZoneFS

DISK_MB = 64
N_OPS = 1500
SEEDS = (11, 22, 33)
SAMPLE_EVERY = 10

# (weight, min KB, max KB, extension) per file type
FILE_TYPES = {
    "Images": (30, 20, 800, ".jpg"),
    "Documents": (30, 4, 500, ".pdf"),
    "Videos": (8, 1024, 4096, ".mp4"),
    "Audio": (12, 512, 3072, ".mp3"),
    "Others": (20, 10, 1536, ".zip"),
}
COLORS = {"ZoneFS": "#2F6DB5", "First-fit": "#D9730D", "Best-fit": "#7752A6"}


# ---------------------------------------------------------------- workload
def generate_workload(seed: int, n_ops: int, data_blocks: int) -> list[tuple]:
    """A reproducible list of ('create', name, size) / ('delete', name) /
    ('grow', name, extra) operations keeping the disk 60-82% full."""
    rng = random.Random(seed)
    types = list(FILE_TYPES)
    weights = [FILE_TYPES[t][0] for t in types]
    live: dict[str, int] = {}
    ops, counter = [], 0
    used = lambda: sum(blocks_for(s) for s in live.values())
    while len(ops) < n_ops:
        util = used() / data_blocks
        if util < 0.60 or not live:
            action = "create"
        elif util > 0.82:
            action = rng.choices(["delete", "grow"], [0.85, 0.15])[0]
        else:
            action = rng.choices(["create", "delete", "grow"], [0.42, 0.40, 0.18])[0]
        if action == "create":
            t = rng.choices(types, weights)[0]
            _, lo, hi, ext = FILE_TYPES[t]
            counter += 1
            name = f"f{counter}{ext}"
            size = rng.randint(lo, hi) * 1024
            live[name] = size
            ops.append(("create", name, size))
        elif action == "delete":
            name = rng.choice(list(live))
            del live[name]
            ops.append(("delete", name))
        else:
            name = rng.choice(list(live))
            extra = max(1024, int(live[name] * rng.uniform(0.05, 0.5)))
            live[name] += extra
            ops.append(("grow", name, extra))
    return ops


# ---------------------------------------------------------------- allocators
class AllocationFailed(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason  # "fragmentation" or "full"


class ContiguousBaseline:
    """Classic contiguous allocation over one area: first-fit or best-fit."""

    def __init__(self, path, total_blocks: int, data_start: int, strategy: str):
        create_image(path, total_blocks * BLOCK_SIZE)
        self.dev = BlockDevice(path, BLOCK_SIZE, total_blocks, cache_blocks=64)
        self.total, self.data_start = total_blocks, data_start
        self.strategy = strategy
        self.files: dict[str, list[int]] = {}   # name -> [start, count, size]
        self.blocks_moved = 0

    def _holes(self, ignore: str | None = None) -> list[tuple[int, int]]:
        holes, pos = [], self.data_start
        for name, (start, count, _) in sorted(self.files.items(), key=lambda kv: kv[1][0]):
            if name == ignore:
                continue
            if start > pos:
                holes.append((pos, start - pos))
            pos = start + count
        if pos < self.total:
            holes.append((pos, self.total - pos))
        return holes

    def _find(self, need: int) -> int:
        fits = [h for h in self._holes() if h[1] >= need]
        if not fits:
            free = sum(h[1] for h in self._holes())
            raise AllocationFailed("fragmentation" if free >= need else "full")
        hole = fits[0] if self.strategy == "first" else min(fits, key=lambda h: h[1])
        return hole[0]

    def create(self, name: str, size: int) -> None:
        need = blocks_for(size)
        start = self._find(need)
        self.dev.write_blocks(start, bytes(size))
        self.files[name] = [start, need, size]

    def delete(self, name: str) -> None:
        del self.files[name]

    def grow(self, name: str, extra: int) -> None:
        start, count, size = self.files[name]
        need = blocks_for(size + extra)
        if need == count:
            self.dev.write_blocks(start, bytes(size + extra))
        else:
            after = next((h for h in self._holes() if h[0] == start + count), None)
            if after and after[1] >= need - count:      # next blocks are free: extend
                self.dev.write_blocks(start, bytes(size + extra))
            else:                                        # relocate (realloc)
                new_start = self._find(need)
                self.dev.write_blocks(new_start, self.dev.read_blocks(start, count)
                                      + bytes(extra))
                self.blocks_moved += count
                start = new_start
        self.files[name] = [start, need, size + extra]

    def occupancy(self) -> list[tuple[int, int, str]]:
        return [(s, c, n) for n, (s, c, _) in self.files.items()]

    def close(self) -> None:
        self.dev.close()


class ZoneFSAdapter:
    def __init__(self, path, total_blocks: int):
        self.fs = ZoneFS.format(path, total_blocks=total_blocks)
        self.data_start = self.fs.disk.data_start
        self.total = total_blocks

    @property
    def blocks_moved(self) -> int:
        return self.fs.stats["blocks_moved"]

    def create(self, name: str, size: int) -> None:
        try:
            self.fs.write_file(name, bytes(size))
        except DiskFullError:
            raise AllocationFailed("full")

    def delete(self, name: str) -> None:
        self.fs.delete_file(name)

    def grow(self, name: str, extra: int) -> None:
        try:
            self.fs.append_file(name, bytes(extra))
        except DiskFullError:
            raise AllocationFailed("full")

    def occupancy(self) -> list[tuple[int, int, str]]:
        return [(f.start, f.count, f.name) for f in self.fs.list_files()]

    def close(self) -> None:
        self.fs.close()


# ---------------------------------------------------------------- metrics
def free_runs(occ, data_start: int, total: int) -> list[int]:
    runs, pos = [], data_start
    for start, count, _ in sorted(occ):
        if start > pos:
            runs.append(start - pos)
        pos = max(pos, start + count)
    if pos < total:
        runs.append(total - pos)
    return runs


def external_fragmentation(occ, data_start: int, total: int) -> float:
    runs = free_runs(occ, data_start, total)
    free = sum(runs)
    return 1 - max(runs) / free if free else 0.0


def type_spread(occ) -> float:
    """Mean over types of (span of the type's files / blocks they use)."""
    by_type: dict[str, list[tuple[int, int]]] = {}
    for start, count, name in occ:
        by_type.setdefault(classify(name), []).append((start, count))
    spreads = []
    for runs in by_type.values():
        span = max(s + c for s, c in runs) - min(s for s, _ in runs)
        spreads.append(span / sum(c for _, c in runs))
    return sum(spreads) / len(spreads) if spreads else 1.0


def run_one(alloc, ops) -> dict:
    present: set[str] = set()
    failed = {"fragmentation": 0, "full": 0}
    timeline = []
    t0 = time.perf_counter()
    for i, op in enumerate(ops):
        kind, name = op[0], op[1]
        try:
            if kind == "create":
                alloc.create(name, op[2])
                present.add(name)
            elif name in present:              # skip files whose create failed
                if kind == "delete":
                    alloc.delete(name)
                    present.discard(name)
                else:
                    alloc.grow(name, op[2])
        except AllocationFailed as exc:
            failed[exc.reason] += 1
        if i % SAMPLE_EVERY == 0:
            occ = alloc.occupancy()
            timeline.append((i, external_fragmentation(occ, alloc.data_start, alloc.total),
                             len(free_runs(occ, alloc.data_start, alloc.total))))
    elapsed = time.perf_counter() - t0
    occ = alloc.occupancy()
    frag = [f for _, f, _ in timeline]
    holes = [h for _, _, h in timeline]
    return {
        "frag_final": external_fragmentation(occ, alloc.data_start, alloc.total),
        "frag_mean": sum(frag) / len(frag),
        "holes_final": len(free_runs(occ, alloc.data_start, alloc.total)),
        "holes_mean": sum(holes) / len(holes),
        "failed_frag": failed["fragmentation"],
        "failed_full": failed["full"],
        "blocks_moved": alloc.blocks_moved,
        "type_spread": type_spread(occ),
        "time_s": elapsed,
        "timeline": timeline,
    }


def run_all(outdir=None, disk_mb: float = DISK_MB, n_ops: int = N_OPS, seeds=SEEDS,
            progress=print) -> dict:
    """Run every allocator on every seed. Returns {allocator: [result per seed]}."""
    total = int(disk_mb * 1024 * 1024) // BLOCK_SIZE
    results = {name: [] for name in COLORS}
    with tempfile.TemporaryDirectory() as tmp:
        probe = ZoneFSAdapter(os.path.join(tmp, "probe.img"), total)
        data_start = probe.data_start
        probe.close()
        for seed in seeds:
            ops = generate_workload(seed, n_ops, total - data_start)
            for name in COLORS:
                path = os.path.join(tmp, f"{name}-{seed}.img")
                alloc = (ZoneFSAdapter(path, total) if name == "ZoneFS" else
                         ContiguousBaseline(path, total, data_start,
                                            "first" if name == "First-fit" else "best"))
                progress(f"seed {seed}: running {name} ({len(ops)} operations)…")
                results[name].append(run_one(alloc, ops))
                alloc.close()
                sys_unlink(path)
    if outdir is not None:
        save(results, Path(outdir), disk_mb, n_ops, seeds)
    return results


# ---------------------------------------------------------------- output
METRICS = [  # key, label, format
    ("frag_mean", "External fragmentation, mean", "{:.1%}"),
    ("frag_final", "External fragmentation, final", "{:.1%}"),
    ("holes_mean", "Free holes, mean", "{:.1f}"),
    ("failed_frag", "Failed: fragmentation", "{:.1f}"),
    ("failed_full", "Failed: disk full", "{:.1f}"),
    ("blocks_moved", "Blocks moved", "{:,.0f}"),
    ("type_spread", "Type spread (1.0 = grouped)", "{:.2f}"),
    ("time_s", "Time (s)", "{:.2f}"),
]


def summarize(results: dict) -> dict:
    return {name: {k: sum(r[k] for r in runs) / len(runs) for k, _, _ in METRICS}
            for name, runs in results.items()}


def table_rows(summary: dict) -> list[list[str]]:
    return [[label] + [fmt.format(summary[name][key]) for name in summary]
            for key, label, fmt in METRICS]


def make_figure(results: dict, fig=None):
    """Fragmentation over time + bar charts of failures, blocks moved and time."""
    from matplotlib.figure import Figure
    fig = fig or Figure(figsize=(11, 7), dpi=100)
    fig.clear()
    summary = summarize(results)
    names = list(results)
    gs = fig.add_gridspec(2, 3, height_ratios=[1.25, 1])
    ax = fig.add_subplot(gs[0, :])
    for name in names:
        run = results[name][0]
        xs = [t[0] for t in run["timeline"]]
        ax.plot(xs, [t[2] for t in run["timeline"]], color=COLORS[name], lw=1.6)
        ax.annotate(name, xy=(xs[-1], run["timeline"][-1][2]), xytext=(6, 0),
                    textcoords="offset points", color=COLORS[name], fontsize=9,
                    fontweight="bold", va="center")
    ax.set_title("Free holes on the disk during the workload (first seed)",
                 fontsize=10, loc="left")
    ax.set_xlabel("operation number", fontsize=8)
    ax.set_ylabel("separate free runs", fontsize=8)
    ax.set_ylim(bottom=0)
    ax.margins(x=0.08)
    first = None
    for key, title, col in [("failed_frag", "Failed allocations\n(enough space, no hole)", 0),
                            ("blocks_moved", "Blocks of data moved", 1),
                            ("time_s", "Time (s)", 2)]:
        a = fig.add_subplot(gs[1, col], sharey=first)
        first = first or a
        vals = [summary[n][key] for n in names]
        bars = a.barh(names[::-1], vals[::-1], color=[COLORS[n] for n in names[::-1]],
                      height=0.6)
        a.bar_label(bars, labels=[f"{v:,.0f}" if key != "time_s" else f"{v:.1f}"
                                  for v in vals[::-1]], fontsize=8, padding=3)
        a.set_title(title, fontsize=9, loc="left")
        a.tick_params(labelsize=8)
        a.set_xticks([])
        a.spines["bottom"].set_visible(False)
        a.set_xlim(0, max(vals) * 1.45 or 1)
        if col:
            a.tick_params(labelleft=False, left=False)
    for a in fig.axes:
        for side in ("top", "right"):
            a.spines[side].set_visible(False)
    fig.tight_layout()
    return fig


def save(results: dict, outdir: Path, disk_mb, n_ops, seeds) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    summary = summarize(results)
    names = list(results)
    with open(outdir / "results.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["allocator", "seed"] + [k for k, _, _ in METRICS])
        for name, runs in results.items():
            for seed, r in zip(seeds, runs):
                w.writerow([name, seed] + [round(r[k], 4) for k, _, _ in METRICS])
    fig = make_figure(results)
    fig.savefig(outdir / "comparison.png", dpi=130)
    lines = [f"# ZoneFS evaluation", "",
             f"{len(seeds)} seeds × {n_ops} operations on a {disk_mb} MB disk "
             f"({BLOCK_SIZE // 1024} KB blocks), kept 60–82% full. Mean of the seeds.", "",
             "| Metric | " + " | ".join(names) + " |",
             "|---|" + "---|" * len(names)]
    lines += ["| " + " | ".join(row) + " |" for row in table_rows(summary)]
    lines += ["", "## Reading the results", ""] + [f"- {s}" for s in findings(summary)]
    (outdir / "results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def findings(summary: dict) -> list[str]:
    """Plain-language conclusions computed from the numbers."""
    z, ff, bf = summary["ZoneFS"], summary["First-fit"], summary["Best-fit"]
    out = [
        f"ZoneFS refused {z['failed_frag']:.0f} requests because of fragmentation; "
        f"first-fit refused {ff['failed_frag']:.1f} and best-fit {bf['failed_frag']:.1f} "
        f"per run, although enough free space existed.",
        f"ZoneFS kept free space in {z['holes_mean']:.1f} runs on average (at most a zone "
        f"tail and a gap per zone); first-fit averaged {ff['holes_mean']:.1f} and best-fit "
        f"{bf['holes_mean']:.1f} holes.",
        f"Files of one type sit side by side in ZoneFS (spread {z['type_spread']:.2f}); "
        f"first-fit scatters them over {ff['type_spread']:.1f}x and best-fit over "
        f"{bf['type_spread']:.1f}x the space they use.",
        f"The cost: ZoneFS copied {z['blocks_moved']:,.0f} blocks to keep zones packed and "
        f"move zones, {z['blocks_moved'] / max(1, ff['blocks_moved']):.0f}x first-fit's "
        f"{ff['blocks_moved']:,.0f}, and took {z['time_s']:.1f} s against "
        f"{ff['time_s']:.1f} s.",
        "The textbook fragmentation figure (1 - largest free run / free space) stays "
        "high for ZoneFS because each zone keeps its own free tail by design; those tails "
        "are still usable, because a full zone grows and takes them back.",
    ]
    return out


def main(outdir) -> None:
    results = run_all(outdir)
    summary = summarize(results)
    names = list(results)
    print()
    print(f"{'Metric':34}" + "".join(f"{n:>14}" for n in names))
    for row in table_rows(summary):
        print(f"{row[0]:34}" + "".join(f"{v:>14}" for v in row[1:]))
    print()
    for line in findings(summary):
        print("-", line)
    print(f"\nSaved results.csv, results.md and comparison.png to {outdir}")
