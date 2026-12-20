"""Low-level system calls.

Every file operation ZoneFS makes on the real disk goes through this module,
using Python's low-level `os` functions. Each one is a thin wrapper around one
system call, with the same name as in an OS textbook:

    os.open      open a file, get a file descriptor (fd)
    os.read      read up to n bytes from an fd
    os.write     write bytes to an fd
    os.lseek     move an fd's read/write position
    os.fsync     force an fd's data onto the physical disk
    os.ftruncate set a file's length
    os.close     release an fd
    os.fstat     size and times of an open file
    os.stat      size and times of a file, by path
    os.rename    move a file within one drive
    os.unlink    delete a file
    os.utime     set a file's access and modification times

On Windows these go through the C runtime (_open, _read, _write, _lseeki64,
_commit ...) straight into the Windows kernel. There is no Python file object
and no buffering in between.

Every call is counted and logged in LOG, so the app can show which system
calls ran, with what arguments and what they returned.
"""
import errno
import os
import threading
import time
from collections import Counter, deque

O_BINARY = getattr(os, "O_BINARY", 0)  # Windows: no newline translation; 0 elsewhere
CHUNK = 1024 * 1024                    # bytes per read/write when copying files

_FLAG_NAMES = [(os.O_WRONLY, "O_WRONLY"), (os.O_RDWR, "O_RDWR"), (os.O_CREAT, "O_CREAT"),
               (os.O_TRUNC, "O_TRUNC"), (os.O_EXCL, "O_EXCL"), (os.O_APPEND, "O_APPEND")]
if O_BINARY:
    _FLAG_NAMES.append((O_BINARY, "O_BINARY"))


def flag_names(flags: int) -> str:
    names = [name for bit, name in _FLAG_NAMES if flags & bit]
    if not flags & (os.O_WRONLY | os.O_RDWR):
        names.insert(0, "O_RDONLY")
    return "|".join(names)


# ---------------------------------------------------------------- the log
class SyscallLog:
    """Thread-safe count of every system call, plus the most recent ones."""

    def __init__(self, keep: int = 1000):
        self._lock = threading.Lock()
        self.total = 0
        self.counts: Counter = Counter()
        self.bytes: Counter = Counter()
        self.recent: deque = deque(maxlen=keep)

    def record(self, call: str, args: str, result: str, nbytes: int = 0) -> None:
        with self._lock:
            self.total += 1
            self.counts[call] += 1
            self.bytes[call] += nbytes
            self.recent.append((time.time(), threading.current_thread().name,
                                call, args, result))

    def snapshot(self):
        """(total, counts, bytes, recent calls oldest first) at this moment."""
        with self._lock:
            return self.total, dict(self.counts), dict(self.bytes), list(self.recent)

    def clear(self) -> None:
        with self._lock:
            self.total = 0
            self.counts.clear()
            self.bytes.clear()
            self.recent.clear()


LOG = SyscallLog()


def _name(path) -> str:
    return os.path.basename(os.fspath(path)) or os.fspath(path)


def _failed(call: str, args: str, exc: OSError):
    LOG.record(call, args, f"error: {exc.strerror or exc}")
    raise exc


# ---------------------------------------------------------------- the calls
def sys_open(path, flags: int, mode: int = 0o666) -> int:
    flags |= O_BINARY
    args = f"{_name(path)}, {flag_names(flags)}"
    try:
        fd = os.open(path, flags, mode)
    except OSError as exc:
        _failed("open", args, exc)
    LOG.record("open", args, f"fd {fd}")
    return fd


def sys_read(fd: int, n: int) -> bytes:
    try:
        data = os.read(fd, n)
    except OSError as exc:
        _failed("read", f"fd {fd}, {n:,} bytes", exc)
    LOG.record("read", f"fd {fd}, {n:,} bytes", f"{len(data):,} bytes", len(data))
    return data


def sys_write(fd: int, data) -> int:
    try:
        n = os.write(fd, data)
    except OSError as exc:
        _failed("write", f"fd {fd}, {len(data):,} bytes", exc)
    LOG.record("write", f"fd {fd}, {len(data):,} bytes", f"{n:,} bytes", n)
    return n


def sys_lseek(fd: int, offset: int, whence: int = os.SEEK_SET) -> int:
    where = {os.SEEK_SET: "SEEK_SET", os.SEEK_CUR: "SEEK_CUR", os.SEEK_END: "SEEK_END"}[whence]
    args = f"fd {fd}, {offset:,}, {where}"
    try:
        pos = os.lseek(fd, offset, whence)
    except OSError as exc:
        _failed("lseek", args, exc)
    LOG.record("lseek", args, f"position {pos:,}")
    return pos


def sys_fsync(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        _failed("fsync", f"fd {fd}", exc)
    LOG.record("fsync", f"fd {fd}", "ok")


def sys_ftruncate(fd: int, length: int) -> None:
    try:
        os.ftruncate(fd, length)
    except OSError as exc:
        _failed("ftruncate", f"fd {fd}, {length:,}", exc)
    LOG.record("ftruncate", f"fd {fd}, {length:,} bytes", "ok")


def sys_close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError as exc:
        _failed("close", f"fd {fd}", exc)
    LOG.record("close", f"fd {fd}", "ok")


def sys_fstat(fd: int) -> os.stat_result:
    try:
        st = os.fstat(fd)
    except OSError as exc:
        _failed("fstat", f"fd {fd}", exc)
    LOG.record("fstat", f"fd {fd}", f"size {st.st_size:,}")
    return st


def sys_stat(path) -> os.stat_result:
    try:
        st = os.stat(path)
    except OSError as exc:
        _failed("stat", _name(path), exc)
    LOG.record("stat", _name(path), f"size {st.st_size:,}")
    return st


def sys_rename(src, dst) -> None:
    args = f"{_name(src)} -> {os.fspath(dst)}"
    try:
        os.rename(src, dst)
    except OSError as exc:
        _failed("rename", args, exc)
    LOG.record("rename", args, "ok")


def sys_unlink(path) -> None:
    try:
        os.unlink(path)
    except OSError as exc:
        _failed("unlink", _name(path), exc)
    LOG.record("unlink", _name(path), "ok")


def sys_utime(path, times: tuple[float, float]) -> None:
    try:
        os.utime(path, times)
    except OSError as exc:
        _failed("utime", _name(path), exc)
    LOG.record("utime", _name(path), "ok")


# ---------------------------------------------------------------- built from the calls
def read_exact(fd: int, n: int) -> bytes:
    """Read n bytes, or fewer only at the end of the file."""
    parts, left = [], n
    while left > 0:
        chunk = sys_read(fd, left)
        if not chunk:
            break
        parts.append(chunk)
        left -= len(chunk)
    return b"".join(parts)


def write_all(fd: int, data) -> None:
    """write() may write less than asked; repeat until every byte is written."""
    view = memoryview(data)
    while view:
        view = view[sys_write(fd, view):]


def read_file(path) -> bytes:
    fd = sys_open(path, os.O_RDONLY)
    try:
        size = sys_fstat(fd).st_size
        parts = []
        while True:
            chunk = sys_read(fd, min(CHUNK, max(size, 1)))
            if not chunk:
                return b"".join(parts)
            parts.append(chunk)
    finally:
        sys_close(fd)


def write_file(path, data) -> None:
    fd = sys_open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        write_all(fd, data)
    finally:
        sys_close(fd)


def copy_file(src, dst) -> None:
    """Copy src to a new file dst (never overwrites), keeping its modification time."""
    fd_in = sys_open(src, os.O_RDONLY)
    try:
        st = sys_fstat(fd_in)
        fd_out = sys_open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            while chunk := sys_read(fd_in, CHUNK):
                write_all(fd_out, chunk)
        except BaseException:
            sys_close(fd_out)
            sys_unlink(dst)  # no half-copied file left behind
            raise
        sys_close(fd_out)
    finally:
        sys_close(fd_in)
    sys_utime(dst, (st.st_atime, st.st_mtime))


def move_file(src, dst) -> None:
    """rename() within a drive; across drives, copy and then unlink the original."""
    try:
        sys_rename(src, dst)
    except OSError as exc:
        other_drive = exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17
        if not other_drive:
            raise
        copy_file(src, dst)
        sys_unlink(src)
