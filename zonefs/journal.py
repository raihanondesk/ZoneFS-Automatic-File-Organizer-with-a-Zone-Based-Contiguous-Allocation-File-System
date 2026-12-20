"""Step 5 - write-ahead journal for block moves.

Before ZoneFS moves any file (compaction, zone shifts) it writes the whole
plan here: the list of (inode, from, to) moves and, for zone resizes, the
zone layout the moves lead to. While copying it records progress (which move,
how many blocks done) after every chunk. When the plan finishes the journal
is cleared.

On start-up a non-empty journal means the program stopped mid-plan:
  * nothing copied yet   -> the plan is undone (dropped); data is untouched
  * otherwise            -> the plan is finished from the recorded point

Journal layout (inside the image's journal region):
  block 0  header: magic, op, move count, current move, blocks done,
           has-target flag, then up to 8 zone records (start, length)
  block 1+ move records, 12 bytes each: inode, source block, target block
"""
import struct
from dataclasses import dataclass, field

JMAGIC = b"ZJNL"
HEADER = struct.Struct("<4sIIIII")       # magic, op, nmoves, cur, done, has_target
ZONE_REC = struct.Struct("<II")          # start, length
MOVE_REC = struct.Struct("<III")         # ino, src, dst
MAX_ZONES = 8

OP_COMPACT = 1
OP_ZONE_RESIZE = 2
OP_NAMES = {OP_COMPACT: "compaction", OP_ZONE_RESIZE: "zone resize"}


@dataclass
class JournalRecord:
    op: int
    moves: list[tuple[int, int, int]]
    cur: int = 0
    done: int = 0
    target: dict[int, tuple[int, int]] | None = None

    @property
    def started(self) -> bool:
        return self.cur > 0 or self.done > 0


@dataclass
class Journal:
    disk: "object"
    records_written: int = 0
    _header: JournalRecord | None = field(default=None, repr=False)

    @property
    def _start(self) -> int:
        return self.disk.sb.journal_start

    @property
    def capacity(self) -> int:
        per_block = self.disk.sb.block_size // MOVE_REC.size
        return (self.disk.sb.journal_blocks - 1) * per_block

    def begin(self, op: int, moves: list[tuple[int, int, int]],
              target: dict[int, tuple[int, int]] | None = None) -> None:
        if len(moves) > self.capacity:
            raise ValueError("Too many moves for the journal")
        bs = self.disk.sb.block_size
        raw = b"".join(MOVE_REC.pack(*m) for m in moves)
        for b in range(0, len(raw), bs):           # move list first...
            self.disk.dev.write_block(self._start + 1 + b // bs, raw[b:b + bs])
        self._header = JournalRecord(op, list(moves), 0, 0, target)
        self._write_header()                        # ...then the header commits it

    def progress(self, cur: int, done: int) -> None:
        self._header.cur, self._header.done = cur, done
        self._write_header()

    def clear(self) -> None:
        self.disk.dev.write_block(self._start, b"")
        self._header = None

    def _write_header(self) -> None:
        h = self._header
        raw = HEADER.pack(JMAGIC, h.op, len(h.moves), h.cur, h.done, int(h.target is not None))
        if h.target is not None:
            raw += b"".join(ZONE_REC.pack(*h.target[z]) for z in sorted(h.target))
        self.disk.dev.write_block(self._start, raw)
        self.records_written += 1

    def load(self) -> JournalRecord | None:
        """Read an unfinished plan from disk, or None if the journal is clean."""
        raw = self.disk.dev.read_block(self._start)
        magic, op, nmoves, cur, done, has_target = HEADER.unpack_from(raw)
        if magic != JMAGIC:
            return None
        target = None
        if has_target:
            target = {z: ZONE_REC.unpack_from(raw, HEADER.size + z * ZONE_REC.size)
                      for z in range(self.disk.sb.zone_count)}
        bs = self.disk.sb.block_size
        blocks = -(-nmoves * MOVE_REC.size // bs)
        moves_raw = self.disk.dev.read_blocks(self._start + 1, blocks) if blocks else b""
        moves = [MOVE_REC.unpack_from(moves_raw, i * MOVE_REC.size) for i in range(nmoves)]
        record = JournalRecord(op, moves, cur, done, target)
        self._header = record
        return record
