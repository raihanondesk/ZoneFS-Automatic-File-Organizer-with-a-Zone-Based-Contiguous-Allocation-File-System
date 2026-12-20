"""Watches the organized folders so ZoneFS mirrors what is really in them.

A Watchdog observer thread watches every organized folder, with its category
subfolders (Images, Documents, ...). Windows reports changes late, sometimes
out of order and sometimes twice (a rename can arrive as "created" for the
new name before "moved"). So no single event is trusted: any event only
marks the folders as changed. Once the folders have been quiet for a moment,
the worker thread calls `on_change()`, and the service compares what is
really in the folders with what ZoneFS holds. As a safety net for events
Windows never reports, it also does this every `resync` seconds.
"""
import logging
import queue
import threading

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

log = logging.getLogger(__name__)


class _Handler(FileSystemEventHandler):
    def __init__(self, put):
        self._put = put

    def on_any_event(self, event):
        if event.event_type in ("created", "deleted", "moved"):
            self._put("change")


class FolderMirror:
    def __init__(self, folders, on_change, quiet: float = 0.5, resync: float = 10.0):
        self.folders = list(folders)
        self.on_change = on_change
        self.quiet = quiet      # seconds without events before comparing
        self.resync = resync    # compare at least this often anyway
        self._queue: "queue.Queue" = queue.Queue()
        self._observer = None
        self._worker = None

    @property
    def running(self) -> bool:
        return self._observer is not None

    def start(self) -> None:
        if self.running:
            return
        self._worker = threading.Thread(target=self._work, name="mirror-worker", daemon=True)
        self._worker.start()
        self._observer = Observer()
        handler = _Handler(self._queue.put)
        for folder in self.folders:
            folder.mkdir(parents=True, exist_ok=True)
            self._observer.schedule(handler, str(folder), recursive=True)
        self._observer.start()

    def stop(self) -> None:
        if not self.running:
            return
        self._observer.stop()
        self._observer.join()
        self._observer = None
        self._queue.put(None)
        self._worker.join()
        self._worker = None

    def wait_idle(self, timeout: float = 15.0) -> bool:
        """Handle every change reported so far, then return (used by tests)."""
        done = threading.Event()
        self._queue.put(("mark", done))
        return done.wait(timeout)

    def _compare(self) -> None:
        try:
            self.on_change()
        except Exception as exc:  # report and keep the worker alive
            log.warning("Could not compare the organized folders: %s", exc)

    def _work(self) -> None:
        dirty = False
        while True:
            try:
                item = self._queue.get(timeout=self.quiet if dirty else self.resync)
            except queue.Empty:  # quiet for a moment after changes, or time for a resync
                self._compare()
                dirty = False
                continue
            if item is None:
                return
            if item == "change":
                dirty = True
            else:  # ("mark", event)
                if dirty:
                    self._compare()
                    dirty = False
                item[1].set()
