"""Step 3 - the ZoneFS allocator.

Rules (from the proposal):
  * Zones by type: a file is stored only in its own type's zone.
  * Contiguous allocation: a file needing n blocks gets n consecutive blocks,
    placed right after the last file in its zone.
  * No gaps: deleting a file slides the later files in that zone forward, so
    free space always sits at the end of the zone.
  * File growth: if the next block is taken, the file moves to the free space
    at the end of its zone (and the hole it leaves is closed).

All public methods hold `self.lock`, the zone-table lock, so two threads can
never be handed the same blocks.
"""
import threading

from .config import CATEGORIES, classify
from .disk import (Disk, DiskFullError, FileAlreadyExists, Inode, NoSuchFile, OutOfInodes,
                   ZoneError, ZoneFSError, blocks_for, fit_name, get_bit, now, set_bits)
from .journal import OP_COMPACT, OP_NAMES, OP_ZONE_RESIZE, Journal

COPY_CHUNK = 64      # blocks copied per step when moving a file
GROWTH_SLACK = 0.25  # a full zone grows by the shortfall + 25% of its length


class SimulatedCrash(Exception):
    """Raised by the test hook to imitate a power cut mid-operation."""


class ZoneFS:
    def __init__(self, disk: Disk):
        self.disk = disk
        self.lock = threading.RLock()
        self.bs = disk.sb.block_size
        self.stats = {"blocks_moved": 0, "files_moved": 0, "zone_resizes": 0}
        self.fail_after = None  # test hook: simulate a crash after N steps
        self._mount()

    # ------------------------------------------------------------ lifecycle
    @classmethod
    def format(cls, path, **kwargs) -> "ZoneFS":
        return cls(Disk.format(path, **kwargs))

    @classmethod
    def open(cls, path, **kwargs) -> "ZoneFS":
        return cls(Disk.open(path, **kwargs))

    def close(self) -> None:
        with self.lock:
            self.disk.dev.sync()
            self.disk.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _mount(self) -> None:
        self.zones = self.disk.read_zones()
        self.inodes = {i.ino: i for i in self.disk.read_all_inodes() if i.in_use}
        self.by_name = {i.name: i.ino for i in self.inodes.values()}
        self.bitmap = self.disk.read_bitmap()
        self.journal = Journal(self.disk)
        self.recovery = self._recover()

    # ------------------------------------------------------------ recovery (step 5)
    def _recover(self) -> dict:
        """Finish or undo an interrupted plan, then repair derived metadata."""
        report = {"journal": "clean", "repairs": []}
        rec = self.journal.load()
        if rec is not None:
            what = OP_NAMES.get(rec.op, "operation")
            if not rec.started:
                self.journal.clear()
                report["journal"] = (f"undone: the interrupted {what} had not copied "
                                     f"any blocks yet")
            else:
                self._execute_plan(rec.moves, rec.target, rec.cur, rec.done)
                report["journal"] = (f"finished: the interrupted {what} was completed "
                                     f"from move {rec.cur + 1} of {len(rec.moves)}")
        # The bitmap and zone fill levels can always be rebuilt from the
        # file table, which is updated atomically one record at a time.
        expected = bytearray(len(self.bitmap))
        set_bits(expected, 0, self.disk.data_start, True)
        for f in self.inodes.values():
            set_bits(expected, f.start, f.count, True)
        if expected != self.bitmap:
            self.bitmap = expected
            self.disk.write_bitmap(self.bitmap)
            report["repairs"].append("rebuilt the free-block bitmap")
        for z in self.zones:
            files = self.files_in_zone(z.zid)
            packed = all(f.start == z.start + sum(g.count for g in files[:i])
                         for i, f in enumerate(files))
            used = sum(f.count for f in files)
            if not packed:
                moved = self._compact_zone(z.zid)
                report["repairs"].append(f"closed gaps in {z.name} ({moved} files moved)")
            elif z.fill != used:
                z.fill = used
                self._save_zones()
                report["repairs"].append(f"corrected the {z.name} fill level")
        return report

    def _fault(self) -> None:
        """Test hook: raise SimulatedCrash once `fail_after` steps have run."""
        if self.fail_after is not None:
            self.fail_after -= 1
            if self.fail_after < 0:
                self.fail_after = None
                raise SimulatedCrash("simulated power cut")

    # ------------------------------------------------------------ lookups
    def zone(self, name_or_id) -> "object":
        if isinstance(name_or_id, int):
            return self.zones[name_or_id]
        for z in self.zones:
            if z.name.lower() == str(name_or_id).lower():
                return z
        raise ZoneError(f"No zone called {name_or_id!r}")

    def _get(self, name: str) -> Inode:
        ino = self.by_name.get(name)
        if ino is None:
            raise NoSuchFile(f"No file called {name!r}")
        return self.inodes[ino]

    def files_in_zone(self, zid: int) -> list[Inode]:
        return sorted((i for i in self.inodes.values() if i.zone == zid),
                      key=lambda i: i.start)

    def list_files(self) -> list[Inode]:
        with self.lock:
            return sorted(self.inodes.values(), key=lambda i: i.start)

    def exists(self, name: str) -> bool:
        return fit_name(name) in self.by_name

    def _free_inode(self) -> int:
        for ino in range(self.disk.sb.max_inodes):
            if ino not in self.inodes:
                return ino
        raise OutOfInodes("The file table is full")

    def _mark(self, start: int, count: int, used: bool) -> None:
        if count <= 0:
            return
        set_bits(self.bitmap, start, count, used)
        self.disk.write_bitmap(self.bitmap, start, start + count - 1)

    def _save_zones(self) -> None:
        self.disk.write_zones(self.zones)

    # ------------------------------------------------------------ file API
    def write_file(self, name: str, data: bytes, category: str | None = None,
                   overwrite: bool = False) -> dict:
        """Store a new file contiguously at the end of its zone."""
        with self.lock:
            name = fit_name(name)
            if name in self.by_name:
                if not overwrite:
                    raise FileAlreadyExists(f"{name!r} already exists")
                self.delete_file(name)
            zid = self.zone(category or classify(name)).zid
            need = blocks_for(len(data), self.bs)
            ino = self._free_inode()
            grew = self._ensure_space(zid, need)     # may grow the zone
            zone = self.zones[zid]
            start = zone.next_free
            self.disk.write_data(start, data)
            inode = Inode(ino, True, zid, start, need, len(data), now(), name)
            self.disk.write_inode(inode)              # commit point
            self.inodes[ino] = inode
            self.by_name[name] = ino
            self._mark(start, need, True)
            zone.fill += need
            self._save_zones()
            info = self.locate(name)
            info["zone_grew"] = grew
            return info

    def read_file(self, name: str) -> bytes:
        with self.lock:
            inode = self._get(fit_name(name))
            return self.disk.read_data(inode.start, inode.count, inode.size)

    def delete_file(self, name: str) -> dict:
        """Remove a file and slide the later files in its zone forward."""
        with self.lock:
            inode = self._get(fit_name(name))
            self.disk.write_inode(Inode(inode.ino))   # clear the record
            del self.inodes[inode.ino]
            del self.by_name[inode.name]
            self._mark(inode.start, inode.count, False)
            moved = self._compact_zone(inode.zone)
            return {"name": inode.name, "zone": self.zones[inode.zone].name,
                    "freed": inode.count, "files_moved": moved}

    def append_file(self, name: str, extra: bytes) -> dict:
        """Grow a file. Moves it to the end of its zone if the next block is taken."""
        with self.lock:
            inode = self._get(fit_name(name))
            zid = inode.zone
            data = self.disk.read_data(inode.start, inode.count, inode.size) + extra
            need = blocks_for(len(data), self.bs)
            moved = False
            if need == inode.count:
                self.disk.write_data(inode.start, data)
            elif inode.end == self.zones[zid].next_free:
                # Last file in the zone: the next block is free, grow in place.
                self._ensure_space(zid, need - inode.count)
                self.disk.write_data(inode.start, data)
                self._mark(inode.end, need - inode.count, True)
                self.zones[zid].fill += need - inode.count
                inode.count = need
            else:
                # Next block belongs to another file: move to the zone's free tail.
                self._ensure_space(zid, need)
                zone = self.zones[zid]
                new_start = zone.next_free
                self.disk.write_data(new_start, data)
                self._mark(new_start, need, True)
                old_start, old_count = inode.start, inode.count
                inode.start, inode.count = new_start, need
                inode.size, inode.mtime = len(data), now()
                self.disk.write_inode(inode)          # commit point
                self._mark(old_start, old_count, False)
                zone.fill += need
                self.stats["files_moved"] += 1
                self.stats["blocks_moved"] += old_count
                self._compact_zone(zid)               # close the hole left behind
                moved = True
            inode.size, inode.mtime = len(data), now()
            self.disk.write_inode(inode)
            self._save_zones()
            info = self.locate(inode.name)
            info["moved"] = moved
            return info

    def locate(self, name: str) -> dict:
        """Where a file lives: zone, start block, end block and block list."""
        with self.lock:
            inode = self._get(fit_name(name))
            return {"name": inode.name, "zone": self.zones[inode.zone].name,
                    "start": inode.start, "end": inode.end - 1, "count": inode.count,
                    "size": inode.size, "blocks": list(range(inode.start, inode.end))}

    # ------------------------------------------------------------ compaction
    def _compact_zone(self, zid: int) -> int:
        """Slide files forward so the zone has no gaps. Returns files moved."""
        zone = self.zones[zid]
        expected = zone.start
        moves = []
        for f in self.files_in_zone(zid):
            if f.start != expected:
                moves.append((f.ino, expected))
            expected += f.count
        self._run_moves(moves)
        zone.fill = expected - zone.start
        self._save_zones()
        return len(moves)

    def _run_moves(self, moves: list[tuple[int, int]], target=None) -> None:
        """Move each file (inode number) to its new start block, in order.

        The whole plan is written to the journal first. `target` is the zone
        layout the moves lead to; it is applied when every move is done.
        """
        if not moves and target is None:
            return
        plan = [(ino, self.inodes[ino].start, dst) for ino, dst in moves]
        self.journal.begin(OP_COMPACT if target is None else OP_ZONE_RESIZE, plan, target)
        self._execute_plan(plan, target, 0, 0)

    def _execute_plan(self, plan, target, cur: int, done: int) -> None:
        """Run journaled moves from move `cur` (with `done` blocks copied)."""
        for idx in range(cur, len(plan)):
            ino, _src, dst = plan[idx]
            inode = self.inodes.get(ino)
            if inode is not None and inode.start != dst:
                self._move_file(ino, dst, done if idx == cur else 0,
                                progress=lambda d, i=idx: self.journal.progress(i, d))
            self.journal.progress(idx + 1, 0)
        if target is not None:
            for z in self.zones:
                z.start, z.length = target[z.zid]
            self._save_zones()
        self.journal.clear()

    def _move_file(self, ino: int, dst: int, done: int = 0, progress=None) -> None:
        inode = self.inodes[ino]
        src, count = inode.start, inode.count
        if src == dst:
            return
        self._copy_range(src, dst, count, done, progress)
        self._mark(src, count, False)
        self._mark(dst, count, True)
        inode.start = dst
        self.disk.write_inode(inode)
        self._fault()
        self.stats["files_moved"] += 1
        self.stats["blocks_moved"] += count

    def _copy_range(self, src: int, dst: int, count: int, done: int = 0,
                    progress=None) -> None:
        """Copy blocks src..src+count-1 to dst, safe when the ranges overlap.

        Moving left copies front-to-back, moving right copies back-to-front, and
        a chunk is never larger than the shift, so a chunk can always be
        copied again after a crash without reading already-overwritten blocks.
        `done` = blocks already copied (resume point); `progress(done)` is
        called after every chunk (used by the journal in step 5).
        """
        shift = abs(dst - src)
        chunk = COPY_CHUNK if shift >= count else max(1, min(COPY_CHUNK, shift))
        while done < count:
            n = min(chunk, count - done)
            off = done if dst < src else count - done - n
            self.disk.copy_blocks(src + off, dst + off, n)
            self._fault()
            done += n
            if progress:
                progress(done)

    # ------------------------------------------------------------ zone space
    def _ensure_space(self, zid: int, need: int) -> dict | None:
        """Make sure zone `zid` has `need` free blocks at its tail.

        If it does not, the zone grows into unassigned space (step 4).
        Returns details of the growth, or None if none was needed.
        """
        zone = self.zones[zid]
        if zone.free >= need:
            return None
        shortfall = need - zone.free
        # Grow a little extra (from unassigned space only) so the next files
        # don't trigger another round of zone shifting straight away.
        spare = self.unassigned_blocks() - shortfall
        slack = max(0, min(spare, int(zone.length * GROWTH_SLACK)))
        return self._grow_zone(zid, shortfall + slack, reclaim=True)

    def expand_zone(self, name, blocks: int) -> dict:
        """User request: give a zone `blocks` more blocks."""
        with self.lock:
            if blocks <= 0:
                raise ZoneError("Enter a positive number of blocks")
            return self._grow_zone(self.zone(name).zid, blocks)

    def shrink_zone(self, name, blocks: int) -> dict:
        """User request: take `blocks` blocks away from the end of a zone."""
        with self.lock:
            zone = self.zone(name)
            if blocks <= 0:
                raise ZoneError("Enter a positive number of blocks")
            smallest = max(zone.fill, 1)
            if zone.length - blocks < smallest:
                raise ZoneError(
                    f"Cannot shrink {zone.name} by {blocks} blocks: {zone.fill} blocks "
                    f"are in use, so it can shrink by at most {zone.length - smallest}.")
            zone.length -= blocks
            self._save_zones()
            self.stats["zone_resizes"] += 1
            return {"zone": zone.name, "shrunk_by": blocks, "length": zone.length}

    def _grow_zone(self, zid: int, k: int, reclaim: bool = False) -> dict:
        """Grow zone `zid` by k blocks, shifting neighbouring zones if needed.

        With `reclaim`, free space at the end of other zones is handed back
        to the unassigned pool first when the pool alone is too small, so
        "disk full" only happens when the whole disk is really full.
        """
        zone = self.zones[zid]
        free = self.unassigned_blocks()
        reclaimed = {}
        if free < k:
            others = [z for z in self.zones if z.zid != zid]
            if not reclaim:
                raise DiskFullError(
                    f"Not enough unassigned space: the {zone.name} zone needs {k} more "
                    f"blocks but only {free} are unassigned. Shrink another zone first.")
            if free + sum(z.free for z in others) < k:
                raise DiskFullError(
                    f"Disk full: the {zone.name} zone needs {k} more blocks but the "
                    f"whole disk has only {free + sum(z.free for z in others)} free.")
            short = k - free
            for z in sorted(others, key=lambda z: -z.free):
                take = min(z.free, short)
                if take:
                    z.length -= take
                    reclaimed[z.name] = take
                    short -= take
                if not short:
                    break
            self._save_zones()
        new = self._plan_growth(zid, k)
        shifted = [z.name for z in self.zones if z.zid != zid and new[z.zid][0] != z.start]
        moves = self._moves_for_layout(new)
        self._run_moves(moves, target=new)        # journaled; applies `new`
        self.stats["zone_resizes"] += 1
        return {"zone": zone.name, "grew_by": k, "zones_shifted": shifted,
                "files_moved": len(moves), "reclaimed": reclaimed}

    def _plan_growth(self, zid: int, k: int) -> dict[int, tuple[int, int]]:
        """New (start, length) for every zone after growing zone zid by k.

        Two candidate plans are built - take unassigned space from the right
        first, or from the left first - and the one that moves fewer blocks
        of file data wins.
        """
        plans = [self._growth_layout(zid, k, prefer_right=True),
                 self._growth_layout(zid, k, prefer_right=False)]
        return min(plans, key=lambda new: sum(z.fill for z in self.zones
                                              if new[z.zid][0] != z.start))

    def _growth_layout(self, zid: int, k: int, prefer_right: bool) -> dict:
        """Shift neighbours only as far as needed to give zone zid k blocks."""
        order = sorted(range(len(self.zones)), key=lambda i: self.zones[i].start)
        p = order.index(zid)
        z = self.zones[zid]
        right_free = (self.disk.total_blocks - z.end
                      - sum(self.zones[j].length for j in order[p + 1:]))
        left_free = z.start - self.disk.data_start - sum(self.zones[j].length
                                                         for j in order[:p])
        if prefer_right:
            take_right = min(k, right_free)
            take_left = k - take_right
        else:
            take_left = min(k, left_free)
            take_right = k - take_left

        new = {j: (self.zones[j].start, self.zones[j].length) for j in order}
        new[zid] = (z.start - take_left, z.length + k)
        prev_end = z.end + take_right
        for j in order[p + 1:]:
            start = max(self.zones[j].start, prev_end)
            new[j] = (start, self.zones[j].length)
            prev_end = start + self.zones[j].length
        next_start = z.start - take_left
        for j in reversed(order[:p]):
            end = min(self.zones[j].end, next_start)
            new[j] = (end - self.zones[j].length, self.zones[j].length)
            next_start = new[j][0]
        return new

    def _moves_for_layout(self, new: dict[int, tuple[int, int]]) -> list[tuple[int, int]]:
        """File moves that carry every zone's files to its new start.

        Left-moving zones go first, front to back; right-moving zones go
        back to front. That order never overwrites a file not yet moved.
        """
        left, right = [], []
        for z in sorted(self.zones, key=lambda z: z.start):
            delta = new[z.zid][0] - z.start
            files = self.files_in_zone(z.zid)
            if delta < 0:
                left += [(f.ino, f.start + delta) for f in files]
            elif delta > 0:
                right += [(f.ino, f.start + delta) for f in reversed(files)]
        right.sort(key=lambda m: -m[1])
        return left + right

    # ------------------------------------------------------------ reporting
    @property
    def data_blocks(self) -> int:
        return self.disk.total_blocks - self.disk.data_start

    def unassigned_blocks(self) -> int:
        return self.data_blocks - sum(z.length for z in self.zones)

    def unassigned_ranges(self) -> list[tuple[int, int]]:
        """(start, length) of each run of data blocks not in any zone."""
        ranges, pos = [], self.disk.data_start
        for z in sorted(self.zones, key=lambda z: z.start):
            if z.start > pos:
                ranges.append((pos, z.start - pos))
            pos = z.end
        if pos < self.disk.total_blocks:
            ranges.append((pos, self.disk.total_blocks - pos))
        return ranges

    def zone_info(self) -> list[dict]:
        with self.lock:
            return [{"zone": z.name, "start": z.start, "end": z.end - 1, "length": z.length,
                     "used": z.fill, "free": z.free,
                     "files": sum(1 for i in self.inodes.values() if i.zone == z.zid)}
                    for z in self.zones]

    def usage(self) -> dict:
        with self.lock:
            used = sum(z.fill for z in self.zones)
            return {"data_blocks": self.data_blocks, "used": used,
                    "zone_free": sum(z.free for z in self.zones),
                    "unassigned": self.unassigned_blocks(), "files": len(self.inodes),
                    "block_size": self.bs, "cache_hit_rate": self.disk.dev.hit_rate,
                    **self.stats}

    def check(self) -> list[str]:
        """Consistency check. Returns a list of problems (empty = healthy)."""
        with self.lock:
            problems = []
            zones = sorted(self.zones, key=lambda z: z.start)
            if zones[0].start < self.disk.data_start or zones[-1].end > self.disk.total_blocks:
                problems.append("a zone lies outside the data region")
            for a, b in zip(zones, zones[1:]):
                if a.end > b.start:
                    problems.append(f"zones {a.name} and {b.name} overlap")
            for z in self.zones:
                pos = z.start
                for f in self.files_in_zone(z.zid):
                    if f.start != pos:
                        problems.append(f"gap or overlap before {f.name} in {z.name}")
                    pos = f.end
                if pos - z.start != z.fill:
                    problems.append(f"{z.name} fill is {z.fill}, files use {pos - z.start}")
                if z.fill > z.length:
                    problems.append(f"{z.name} files run past the end of the zone")
            expected = bytearray(len(self.bitmap))
            set_bits(expected, 0, self.disk.data_start, True)
            for f in self.inodes.values():
                set_bits(expected, f.start, f.count, True)
            if expected != self.bitmap:
                problems.append("free-block bitmap does not match the file table")
            if len(self.by_name) != len(self.inodes):
                problems.append("duplicate file names")
            return problems

    def block_owner(self, n: int) -> str:
        """Human-readable owner of block n (for the visualizer)."""
        if n < self.disk.data_start:
            for name, first, count in self.disk.layout():
                if first <= n < first + count:
                    return name
        for f in self.inodes.values():
            if f.start <= n < f.end:
                return f"{f.name} ({self.zones[f.zone].name})"
        for z in self.zones:
            if z.start <= n < z.end:
                return f"free ({z.name} zone)"
        return "unassigned"

    def is_used(self, n: int) -> bool:
        return get_bit(self.bitmap, n)


__all__ = ["ZoneFS", "ZoneFSError", "DiskFullError", "ZoneError", "NoSuchFile",
           "FileAlreadyExists", "OutOfInodes", "CATEGORIES"]
