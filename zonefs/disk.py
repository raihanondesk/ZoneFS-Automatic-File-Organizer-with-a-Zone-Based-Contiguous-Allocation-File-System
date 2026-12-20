"""Step 2 - the ZoneFS disk image.

The disk image is one ordinary file split into fixed-size blocks:

    block 0               superblock (magic, sizes, where each region starts)
    block 1               zone table (5 zones: name, start, length, fill)
    inode table           128-byte file records (name, zone, start, count, size)
    free-block bitmap     1 bit per block, 1 = in use
    journal               write-ahead log for block moves (step 5)
    data region           the 5 zones, with unassigned space between them

All block I/O goes through BlockDevice, which keeps recently used blocks in
an LRU buffer cache. Writes are write-through, so the image on disk is always
up to date (this keeps crash recovery simple). BlockDevice talks to the image
with system calls only: open, lseek, read, write, fsync and close on a file
descriptor (see syscalls.py).
"""
import math
import os
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass

from .config import BLOCK_SIZE, CATEGORIES
from .syscalls import (read_exact, sys_close, sys_fsync, sys_ftruncate, sys_lseek, sys_open,
                       write_all)

MAGIC = b"ZONEFS01"
VERSION = 1
SUPERBLOCK = struct.Struct("<8s13I")
ZONE_ENTRY = struct.Struct("<16sIII")       # name, start, length, fill
INODE = struct.Struct("<BB2xIIQd100s")      # in_use, zone, start, count, size, mtime, name
NAME_BYTES = 100
assert INODE.size == 128


# --------------------------------------------------------------- errors
class ZoneFSError(Exception):
    """Base class for every ZoneFS error shown to the user."""


class DiskFullError(ZoneFSError):
    pass


class ZoneError(ZoneFSError):
    pass


class NoSuchFile(ZoneFSError):
    pass


class FileAlreadyExists(ZoneFSError):
    pass


class OutOfInodes(ZoneFSError):
    pass


# --------------------------------------------------------------- records
@dataclass
class Superblock:
    version: int
    block_size: int
    total_blocks: int
    zone_table_start: int
    zone_count: int
    inode_start: int
    inode_blocks: int
    max_inodes: int
    bitmap_start: int
    bitmap_blocks: int
    journal_start: int
    journal_blocks: int
    data_start: int

    def pack(self) -> bytes:
        return SUPERBLOCK.pack(MAGIC, self.version, self.block_size, self.total_blocks,
                               self.zone_table_start, self.zone_count, self.inode_start,
                               self.inode_blocks, self.max_inodes, self.bitmap_start,
                               self.bitmap_blocks, self.journal_start, self.journal_blocks,
                               self.data_start)

    @classmethod
    def unpack(cls, raw: bytes) -> "Superblock":
        magic, *fields = SUPERBLOCK.unpack_from(raw)
        if magic != MAGIC:
            raise ZoneFSError("Not a ZoneFS disk image (bad magic number)")
        return cls(*fields)


@dataclass
class Zone:
    zid: int
    name: str
    start: int    # first block of the zone
    length: int   # blocks reserved for the zone
    fill: int = 0  # blocks used; files are packed, so free space is the tail

    @property
    def end(self) -> int:
        return self.start + self.length

    @property
    def free(self) -> int:
        return self.length - self.fill

    @property
    def next_free(self) -> int:
        return self.start + self.fill


@dataclass
class Inode:
    ino: int
    in_use: bool = False
    zone: int = 0
    start: int = 0
    count: int = 0
    size: int = 0
    mtime: float = 0.0
    name: str = ""

    @property
    def end(self) -> int:  # one past the last block
        return self.start + self.count

    def pack(self) -> bytes:
        return INODE.pack(int(self.in_use), self.zone, self.start, self.count, self.size,
                          self.mtime, self.name.encode("utf-8"))

    @classmethod
    def unpack(cls, ino: int, raw: bytes) -> "Inode":
        in_use, zone, start, count, size, mtime, name = INODE.unpack(raw)
        return cls(ino, bool(in_use), zone, start, count, size, mtime,
                   name.rstrip(b"\0").decode("utf-8", "replace"))


def fit_name(name: str) -> str:
    """Shorten a name to fit the 100-byte inode field, keeping the extension."""
    if len(name.encode("utf-8")) <= NAME_BYTES:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 10:
        stem, ext, dot = name, "", ""
    room = NAME_BYTES - len((dot + ext).encode("utf-8"))
    short = stem.encode("utf-8")[:room].decode("utf-8", "ignore")
    return short + dot + ext


def blocks_for(size: int, block_size: int = BLOCK_SIZE) -> int:
    """Blocks a file of `size` bytes needs. Empty files still get one block."""
    return max(1, math.ceil(size / block_size))


# --------------------------------------------------------------- block I/O
def create_image(path, size: int) -> None:
    """Create (or empty) an image file of `size` zero bytes."""
    fd = sys_open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        sys_ftruncate(fd, size)
    finally:
        sys_close(fd)


class BlockDevice:
    """Reads and writes whole blocks of the image, with an LRU buffer cache.

    Block n lives at byte n * block_size of the image: lseek there, then read
    or write. Callers hold the zone-table lock, so lseek + read/write on the
    shared file descriptor is never interleaved between threads.
    """

    def __init__(self, path, block_size: int, total_blocks: int, cache_blocks: int = 256):
        self.path = path
        self.block_size = block_size
        self.total_blocks = total_blocks
        self.capacity = cache_blocks
        self.fd: int | None = sys_open(path, os.O_RDWR)
        self._cache: "OrderedDict[int, bytes]" = OrderedDict()
        self.hits = self.misses = 0
        self.blocks_read = self.blocks_written = 0

    def _check(self, n: int, count: int = 1) -> None:
        if n < 0 or n + count > self.total_blocks:
            raise ZoneFSError(f"Block {n}..{n + count - 1} is outside the disk")

    def _remember(self, n: int, data: bytes) -> None:
        self._cache[n] = data
        self._cache.move_to_end(n)
        while len(self._cache) > self.capacity:
            self._cache.popitem(last=False)

    def read_block(self, n: int) -> bytes:
        self._check(n)
        if n in self._cache:
            self.hits += 1
            self._cache.move_to_end(n)
            return self._cache[n]
        self.misses += 1
        sys_lseek(self.fd, n * self.block_size)
        data = read_exact(self.fd, self.block_size).ljust(self.block_size, b"\0")
        self.blocks_read += 1
        self._remember(n, data)
        return data

    def write_block(self, n: int, data: bytes) -> None:
        self._check(n)
        data = data.ljust(self.block_size, b"\0")
        if len(data) != self.block_size:
            raise ValueError("block data larger than block size")
        sys_lseek(self.fd, n * self.block_size)
        write_all(self.fd, data)
        self.blocks_written += 1
        self._remember(n, data)

    def read_blocks(self, start: int, count: int) -> bytes:
        """Read a run of blocks. Long runs bypass the cache (file data)."""
        self._check(start, count)
        if count <= 4:
            return b"".join(self.read_block(start + i) for i in range(count))
        sys_lseek(self.fd, start * self.block_size)
        data = read_exact(self.fd, count * self.block_size)
        self.blocks_read += count
        return data.ljust(count * self.block_size, b"\0")

    def write_blocks(self, start: int, data: bytes) -> None:
        """Write data starting at block `start`, padding the last block."""
        count = blocks_for(len(data), self.block_size)
        self._check(start, count)
        data = data.ljust(count * self.block_size, b"\0")
        sys_lseek(self.fd, start * self.block_size)
        write_all(self.fd, data)
        self.blocks_written += count
        for n in range(start, start + count):
            if n in self._cache:
                off = (n - start) * self.block_size
                self._cache[n] = data[off:off + self.block_size]

    def sync(self) -> None:
        sys_fsync(self.fd)

    def close(self) -> None:
        if self.fd is not None:
            sys_close(self.fd)
            self.fd = None

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return self.hits / total if total else 0.0


# --------------------------------------------------------------- the image
class Disk:
    """Structured access to a ZoneFS disk image."""

    def __init__(self, path, dev: BlockDevice, sb: Superblock):
        self.path = path
        self.dev = dev
        self.sb = sb

    # ----------------------------------------------------- create / open
    @classmethod
    def format(cls, path, size_mb: float | None = 64, total_blocks: int | None = None,
               block_size: int = BLOCK_SIZE, max_inodes: int = 1024,
               journal_blocks: int = 16, zone_fraction: float = 0.6,
               cache_blocks: int = 256) -> "Disk":
        """Create a new, empty disk image (overwrites `path`)."""
        if total_blocks is None:
            total_blocks = int(size_mb * 1024 * 1024) // block_size
        inode_blocks = math.ceil(max_inodes * INODE.size / block_size)
        bitmap_blocks = math.ceil(total_blocks / 8 / block_size)
        zone_table_start = 1
        inode_start = 2
        bitmap_start = inode_start + inode_blocks
        journal_start = bitmap_start + bitmap_blocks
        data_start = journal_start + journal_blocks
        data_blocks = total_blocks - data_start
        if data_blocks < len(CATEGORIES) * 4:
            raise ZoneFSError("Disk is too small")

        sb = Superblock(VERSION, block_size, total_blocks, zone_table_start, len(CATEGORIES),
                        inode_start, inode_blocks, max_inodes, bitmap_start, bitmap_blocks,
                        journal_start, journal_blocks, data_start)
        create_image(path, total_blocks * block_size)  # all zeros: empty inodes/journal
        disk = cls(path, BlockDevice(path, block_size, total_blocks, cache_blocks), sb)
        disk.dev.write_block(0, sb.pack())

        # Each zone gets an equal slot; it starts with `zone_fraction` of the
        # slot and the rest of the slot is unassigned space it can grow into.
        slot = data_blocks // len(CATEGORIES)
        zones = [Zone(i, name, data_start + i * slot, max(1, int(slot * zone_fraction)))
                 for i, name in enumerate(CATEGORIES)]
        disk.write_zones(zones)

        bitmap = bytearray(bitmap_blocks * block_size)
        set_bits(bitmap, 0, data_start, True)  # metadata blocks are always used
        disk.write_bitmap(bitmap)
        disk.dev.sync()
        return disk

    @classmethod
    def open(cls, path, cache_blocks: int = 256) -> "Disk":
        fd = sys_open(path, os.O_RDONLY)
        try:
            sb = Superblock.unpack(read_exact(fd, SUPERBLOCK.size))
        finally:
            sys_close(fd)
        return cls(path, BlockDevice(path, sb.block_size, sb.total_blocks, cache_blocks), sb)

    def close(self) -> None:
        self.dev.close()

    # ----------------------------------------------------- zone table
    def read_zones(self) -> list[Zone]:
        raw = self.dev.read_block(self.sb.zone_table_start)
        zones = []
        for i in range(self.sb.zone_count):
            name, start, length, fill = ZONE_ENTRY.unpack_from(raw, i * ZONE_ENTRY.size)
            zones.append(Zone(i, name.rstrip(b"\0").decode(), start, length, fill))
        return zones

    def write_zones(self, zones: list[Zone]) -> None:
        raw = b"".join(ZONE_ENTRY.pack(z.name.encode(), z.start, z.length, z.fill)
                       for z in zones)
        self.dev.write_block(self.sb.zone_table_start, raw)

    # ----------------------------------------------------- inode table
    def _inode_pos(self, ino: int) -> tuple[int, int]:
        if not 0 <= ino < self.sb.max_inodes:
            raise ZoneFSError(f"Bad inode number {ino}")
        per_block = self.sb.block_size // INODE.size
        return self.sb.inode_start + ino // per_block, (ino % per_block) * INODE.size

    def read_inode(self, ino: int) -> Inode:
        block, off = self._inode_pos(ino)
        return Inode.unpack(ino, self.dev.read_block(block)[off:off + INODE.size])

    def write_inode(self, inode: Inode) -> None:
        block, off = self._inode_pos(inode.ino)
        raw = bytearray(self.dev.read_block(block))
        raw[off:off + INODE.size] = inode.pack()
        self.dev.write_block(block, bytes(raw))

    def read_all_inodes(self) -> list[Inode]:
        per_block = self.sb.block_size // INODE.size
        inodes = []
        for b in range(self.sb.inode_blocks):
            raw = self.dev.read_block(self.sb.inode_start + b)
            for i in range(per_block):
                ino = b * per_block + i
                if ino >= self.sb.max_inodes:
                    break
                inodes.append(Inode.unpack(ino, raw[i * INODE.size:(i + 1) * INODE.size]))
        return inodes

    # ----------------------------------------------------- bitmap
    def read_bitmap(self) -> bytearray:
        return bytearray(self.dev.read_blocks(self.sb.bitmap_start, self.sb.bitmap_blocks))

    def write_bitmap(self, bitmap: bytearray, first: int = 0, last: int | None = None) -> None:
        """Write the bitmap blocks that hold bits for disk blocks first..last."""
        if last is None:
            last = self.sb.total_blocks - 1
        bits_per_block = self.sb.block_size * 8
        for b in range(first // bits_per_block, last // bits_per_block + 1):
            off = b * self.sb.block_size
            self.dev.write_block(self.sb.bitmap_start + b,
                                 bytes(bitmap[off:off + self.sb.block_size]))

    # ----------------------------------------------------- data blocks
    def read_data(self, start: int, count: int, size: int) -> bytes:
        return self.dev.read_blocks(start, count)[:size]

    def write_data(self, start: int, data: bytes) -> None:
        self.dev.write_blocks(start, data)

    def copy_blocks(self, src: int, dst: int, count: int) -> None:
        self.dev.write_blocks(dst, self.dev.read_blocks(src, count))

    # ----------------------------------------------------- info
    @property
    def data_start(self) -> int:
        return self.sb.data_start

    @property
    def total_blocks(self) -> int:
        return self.sb.total_blocks

    def layout(self) -> list[tuple[str, int, int]]:
        """(region name, first block, block count) for every metadata region."""
        sb = self.sb
        return [("Superblock", 0, 1),
                ("Zone table", sb.zone_table_start, 1),
                ("Inode table", sb.inode_start, sb.inode_blocks),
                ("Bitmap", sb.bitmap_start, sb.bitmap_blocks),
                ("Journal", sb.journal_start, sb.journal_blocks),
                ("Data", sb.data_start, sb.total_blocks - sb.data_start)]


# --------------------------------------------------------------- bit helpers
def get_bit(bitmap, n: int) -> bool:
    return bool(bitmap[n >> 3] & (1 << (n & 7)))


def set_bits(bitmap: bytearray, start: int, count: int, value: bool) -> None:
    for n in range(start, start + count):
        if value:
            bitmap[n >> 3] |= 1 << (n & 7)
        else:
            bitmap[n >> 3] &= ~(1 << (n & 7)) & 0xFF


def now() -> float:
    return time.time()
