"""Step 1 - automatic file organizer.

A Watchdog observer thread reports new files in the inbox folder. A separate
worker thread waits until each file has finished writing, classifies it by
type and moves it into <output>/<Category>/ without overwriting anything.
"""
import logging
import os
import queue
import threading
import time
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .config import classify, is_temporary
from .syscalls import move_file, sys_close, sys_open, sys_stat

log = logging.getLogger(__name__)


def unique_destination(folder: Path, name: str) -> Path:
    """Return folder/name, or folder/'name (1).ext' etc. if that is taken."""
    dest = folder / name
    if not dest.exists():
        return dest
    stem, suffix = Path(name).stem, Path(name).suffix
    i = 1
    while True:
        candidate = folder / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
        i += 1


def wait_until_stable(path: Path, timeout: float = 30.0, interval: float = 0.5) -> bool:
    """Wait until the file size stops changing and no other program holds it.

    Returns False if the file disappears or never settles within `timeout`.
    """
    deadline = time.monotonic() + timeout
    last_size = -1
    while time.monotonic() < deadline:
        try:
            size = sys_stat(path).st_size
            if size == last_size:
                sys_close(sys_open(path, os.O_RDWR))  # fails while a writer has it locked
                return True
            last_size = size
        except FileNotFoundError:
            return False
        except OSError:  # PermissionError: still being written
            last_size = -1
        time.sleep(interval)
    return False


class _InboxHandler(FileSystemEventHandler):
    def __init__(self, enqueue):
        self._enqueue = enqueue

    def on_created(self, event):
        if not event.is_directory:
            self._enqueue(event.src_path)

    def on_moved(self, event):  # e.g. "video.mp4.part" renamed to "video.mp4"
        if not event.is_directory:
            self._enqueue(event.dest_path)


class FileOrganizer:
    """Watches `inbox` and sorts files into `output/<Category>/`.

    on_organized(info) is called after each successful move, from the worker
    thread. on_error(path, exception) is called when a file cannot be moved.
    claim(dest) is called just before a file is moved to dest, and release(dest)
    if that move fails, so other watchers know the file is being handled.
    """

    def __init__(self, inbox, output, on_organized=None, on_error=None,
                 stable_interval: float = 0.5, stable_timeout: float = 30.0,
                 rescan_interval: float = 5.0, claim=None, release=None):
        self.rescan_interval = rescan_interval  # safety net for missed events
        self.inbox = Path(inbox)
        self.output = Path(output)
        self.on_organized = on_organized
        self.on_error = on_error
        self.claim = claim
        self.release = release
        self.stable_interval = stable_interval
        self.stable_timeout = stable_timeout
        self._queue: "queue.Queue[str | None]" = queue.Queue()
        self._pending: set[str] = set()
        self._pending_lock = threading.Lock()
        self._observer = None
        self._worker = None

    # ----------------------------------------------------------- one file
    def organize(self, path) -> dict | None:
        """Classify and move one file. Returns details, or None if skipped."""
        path = Path(path)
        if is_temporary(path.name) or not path.is_file():
            return None
        if path.parent.resolve() != self.inbox.resolve():
            return None  # only files placed directly in the inbox
        if not wait_until_stable(path, self.stable_timeout, self.stable_interval):
            if path.exists():
                raise TimeoutError(f"{path.name} is still in use")
            return None
        category = classify(path.name)
        folder = self.output / category
        folder.mkdir(parents=True, exist_ok=True)
        dest = unique_destination(folder, path.name)
        if self.claim:
            self.claim(dest)
        try:
            move_file(path, dest)  # rename(), or copy + unlink across drives
        except BaseException:
            if self.release:
                self.release(dest)
            raise
        info = {
            "name": dest.name,
            "original": path.name,
            "category": category,
            "source": str(path),
            "destination": str(dest),
            "size": sys_stat(dest).st_size,
        }
        log.info("Organized %s -> %s", path.name, dest)
        if self.on_organized:
            self.on_organized(info)
        return info

    def organize_existing(self) -> None:
        """Queue every file already sitting in the inbox."""
        for p in sorted(self.inbox.iterdir()):
            if p.is_file():
                self._enqueue(str(p))

    # ----------------------------------------------------------- threads
    @property
    def running(self) -> bool:
        return self._observer is not None

    def start(self) -> None:
        if self.running:
            return
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.output.mkdir(parents=True, exist_ok=True)
        self._worker = threading.Thread(target=self._work, name="organizer-worker",
                                        daemon=True)
        self._worker.start()
        self._observer = Observer()
        self._observer.schedule(_InboxHandler(self._enqueue), str(self.inbox),
                                recursive=False)
        self._observer.start()
        self.organize_existing()

    def stop(self) -> None:
        if not self.running:
            return
        self._observer.stop()
        self._observer.join()
        self._observer = None
        self._queue.put(None)
        self._worker.join()
        self._worker = None

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Block until every queued file has been handled (used by tests)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._pending_lock:
                if not self._pending and self._queue.empty():
                    return True
            time.sleep(0.05)
        return False

    def _enqueue(self, path: str) -> None:
        with self._pending_lock:
            if path in self._pending:
                return
            self._pending.add(path)
        self._queue.put(path)

    def _work(self) -> None:
        while True:
            try:
                path = self._queue.get(timeout=self.rescan_interval)
            except queue.Empty:
                # Watchdog can miss events (e.g. right after start-up), so
                # sweep the inbox regularly as well.
                if self.inbox.exists():
                    self.organize_existing()
                continue
            if path is None:
                return
            try:
                self.organize(path)
            except Exception as exc:  # report and keep the worker alive
                log.warning("Could not organize %s: %s", path, exc)
                if self.on_error:
                    self.on_error(path, exc)
            finally:
                with self._pending_lock:
                    self._pending.discard(path)
