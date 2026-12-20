"""Application controller: connects the organizers, ZoneFS and the history.

The user sets up folder pairs: each watch folder (inbox) has its own
organized folder, so files from folder A are sorted into a and files from
folder B into b. Every pair gets its own organizer (Watchdog observer +
worker thread), but all of them store into the same ZoneFS disk image, so
disk allocation covers the files of every pair together.

ZoneFS mirrors the organized folders. Each ZoneFS file is linked to the real
file it is a copy of (the `links` table). A FolderMirror watches the organized
folders: when a real file is deleted, its ZoneFS copy is deleted; when it is
renamed or moved, the link follows it; when a file appears there (restored
from the Recycle Bin, copied in by hand), it is stored. Changes made while the
app was not watching are caught up when watching starts.

Every change is logged to SQLite and announced on `events`, a thread-safe
queue the interface polls, so Tkinter is only ever touched from the main thread.
"""
import json
import os
import queue
import re
import threading
from pathlib import Path

from .config import CATEGORIES, classify, is_temporary
from .db import History
from .disk import ZoneFSError, fit_name
from .fs import ZoneFS
from .mirror import FolderMirror
from .organizer import FileOrganizer, unique_destination, wait_until_stable
from .syscalls import copy_file, read_file, sys_stat, sys_unlink, write_file


def path_key(path) -> str:
    """A path normalised for comparison: absolute, same case, same slashes."""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _stored_as(real_name: str, zfs_name: str) -> bool:
    """True if ZoneFS may have stored a file called real_name as zfs_name."""
    base = fit_name(real_name)
    if zfs_name == base:
        return True
    stem, ext = os.path.splitext(base)
    return re.fullmatch(re.escape(stem) + r" \(\d+\)" + re.escape(ext), zfs_name) is not None

DEFAULT_DISK_MB = 256


class ZoneFSApp:
    def __init__(self, workspace, disk_mb: float = DEFAULT_DISK_MB):
        self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.db = History(self.workspace / "zonefs.db")
        self.events: "queue.Queue[str]" = queue.Queue()
        self.pairs: list[tuple[Path, Path]] = self._load_pairs()
        self.disk_path = Path(self.db.get("disk", str(self.workspace / "zonefs.img")))
        self.organizers: list[FileOrganizer] = []
        self.mirror: FolderMirror | None = None
        self._catch_up: threading.Thread | None = None
        # _sync guards the links and ZoneFS changes made to follow the folders.
        # Lock order: _sync first, then the ZoneFS lock (never the other way round).
        self._sync = threading.RLock()
        self._claimed: set[str] = set()  # real paths being moved/copied in right now
        self.stable_interval = 0.5       # how often a new file's size is checked
        if self.disk_path.exists():
            self.fs = ZoneFS.open(self.disk_path)
            rec = self.fs.recovery
            if rec["journal"] != "clean" or rec["repairs"]:
                self.db.log("recovery", detail=f"{rec['journal']}; "
                            + ("; ".join(rec["repairs"]) or "no repairs"))
        else:
            self.fs = ZoneFS.format(self.disk_path, size_mb=disk_mb)
            self.db.log("format", detail=f"new {disk_mb:g} MB disk image")

    # ------------------------------------------------------------ helpers
    def _changed(self, what: str = "fs") -> None:
        self.events.put(what)

    def _log_file(self, action: str, info: dict, detail: str = "") -> None:
        self.db.log(action, info["name"], info["zone"], info["start"], info["end"],
                    detail or f"{info['count']} blocks, {info['size']:,} bytes")

    def _free_name(self, name: str) -> str:
        """A name not yet used inside ZoneFS ('a.txt' -> 'a (1).txt')."""
        name = fit_name(name)
        if not self.fs.exists(name):
            return name
        stem, ext = os.path.splitext(name)
        i = 1
        while self.fs.exists(f"{stem} ({i}){ext}"):
            i += 1
        return fit_name(f"{stem} ({i}){ext}")

    # ------------------------------------------------------------ folder pairs
    def _load_pairs(self) -> list[tuple[Path, Path]]:
        saved = self.db.get("pairs")
        if saved:
            return [(Path(i), Path(o)) for i, o in json.loads(saved)]
        # first run, or settings from before folder pairs existed
        return [(Path(self.db.get("inbox", str(self.workspace / "Inbox"))),
                 Path(self.db.get("output", str(self.workspace / "Organized"))))]

    def _save_pairs(self) -> None:
        self.db.set("pairs", json.dumps([[str(i), str(o)] for i, o in self.pairs]))

    @property
    def inbox(self) -> Path:
        """The first pair's watch folder."""
        return self.pairs[0][0]

    @property
    def output(self) -> Path:
        """The first pair's organized folder."""
        return self.pairs[0][1]

    def _check_inbox(self, inbox: Path, skip: int | None = None) -> None:
        for i, (other, _) in enumerate(self.pairs):
            if i != skip and other.resolve() == inbox.resolve():
                raise ZoneFSError(f"{inbox} is already a watch folder")

    def _change_pairs(self, change) -> None:
        """Apply a change to the pairs, restarting the organizers around it."""
        was_running = self.watching
        self.stop_watching()
        try:
            change()
            self._save_pairs()
        finally:
            if was_running:
                self.start_watching()
        self._changed("watch")

    def add_pair(self, inbox, output) -> None:
        inbox, output = Path(inbox), Path(output)
        self._check_inbox(inbox)
        self._change_pairs(lambda: self.pairs.append((inbox, output)))
        self.db.log("folders", detail=f"added {inbox} -> {output}")

    def update_pair(self, index: int, inbox=None, output=None) -> None:
        old_inbox, old_output = self.pairs[index]
        new = (Path(inbox) if inbox else old_inbox, Path(output) if output else old_output)
        self._check_inbox(new[0], skip=index)

        def change():
            self.pairs[index] = new
        self._change_pairs(change)
        self.db.log("folders", detail=f"pair {index + 1} is now {new[0]} -> {new[1]}")

    def remove_pair(self, index: int) -> None:
        if len(self.pairs) == 1:
            raise ZoneFSError("At least one folder pair is needed")
        inbox, output = self.pairs[index]
        self._change_pairs(lambda: self.pairs.pop(index))
        self.db.log("folders", detail=f"removed {inbox} -> {output}")

    def set_folders(self, inbox=None, output=None) -> None:
        """Change the first pair's folders."""
        self.update_pair(0, inbox, output)

    # ------------------------------------------------------------ organizers
    @property
    def watching(self) -> bool:
        return any(o.running for o in self.organizers)

    def organized_folders(self) -> list[Path]:
        """Every organized folder once (pairs may share one)."""
        seen, folders = set(), []
        for _, output in self.pairs:
            if path_key(output) not in seen:
                seen.add(path_key(output))
                folders.append(output)
        return folders

    def start_watching(self) -> None:
        if self.watching:
            return
        for inbox, output in self.pairs:
            organizer = FileOrganizer(inbox, output, on_organized=self._on_organized,
                                      on_error=self._on_error, claim=self._claim,
                                      release=self._release,
                                      stable_interval=self.stable_interval)
            organizer.start()
            self.organizers.append(organizer)
            self.db.log("watch", detail=f"watching {inbox} -> {output}")
        self.mirror = FolderMirror(self.organized_folders(), self.sync_folders)
        self.mirror.start()
        # catch up on changes made while not watching, without freezing the window
        self._catch_up = threading.Thread(target=self.catch_up, name="catch-up", daemon=True)
        self._catch_up.start()
        self._changed("watch")

    def stop_watching(self) -> None:
        if self._catch_up is not None:
            self._catch_up.join()
            self._catch_up = None
        if self.mirror is not None:
            self.mirror.stop()
            self.mirror = None
        if self.organizers:
            for organizer in self.organizers:
                organizer.stop()
            self.organizers = []
            self.db.log("watch", detail="stopped watching")
            self._changed("watch")

    def _on_organized(self, info: dict) -> None:
        self.db.log("organize", info["name"], info["category"],
                    detail=f"moved to {info['destination']}")
        try:
            with self._sync:
                stored = self.store(info["destination"], info["category"])
                self._link(stored["name"], info["destination"])
        except (ZoneFSError, OSError) as exc:
            self.db.log("error", info["name"], info["category"], detail=str(exc))
        finally:
            self._release(info["destination"])
        self._changed()

    # ------------------------------------------------------------ mirroring
    def _claim(self, path) -> None:
        with self._sync:
            self._claimed.add(path_key(path))

    def _release(self, path) -> None:
        with self._sync:
            self._claimed.discard(path_key(path))

    def _link(self, zfs_name: str, real_path) -> None:
        try:
            ino = sys_stat(real_path).st_ino  # the file's ID, kept across renames
        except OSError:
            ino = 0
        self.db.link(zfs_name, real_path, path_key(real_path), ino)
        self.db.keep_in(path_key(real_path))

    def real_file(self, zfs_name: str) -> str | None:
        """The real file a ZoneFS file is a copy of, if known."""
        return self.db.real_for(zfs_name)

    def _under_organized(self, path) -> bool:
        key = path_key(path)
        return any(key.startswith(path_key(o) + os.sep) for o in self.organized_folders())

    def _files_in_organized(self) -> dict[str, Path]:
        """Every file in <organized folder>/<Category>/, by path key."""
        found = {}
        for folder in self.organized_folders():
            for category in CATEGORIES:
                sub = folder / category
                if sub.is_dir():
                    for p in sorted(sub.iterdir()):
                        if p.is_file() and not is_temporary(p.name):
                            found[path_key(p)] = p
        return found

    def sync_folders(self, why: str = "real file deleted") -> None:
        """Make ZoneFS match the organized folders.

        Compares the files really there with the links:
          linked file gone, same file ID found at a new path -> renamed/moved: relink
          linked file gone                                    -> delete the ZoneFS copy
          file not linked, ZoneFS has an unlinked file of that name -> link them
          file not linked                                     -> store it (new or restored)
        Files the organizer is moving in right now (claimed) are left to it, and
        files the user chose to keep out of ZoneFS are skipped until they are gone.
        """
        with self._sync:
            present = self._files_in_organized()
            for key in self.db.left_out():
                if key in present:
                    del present[key]  # kept out by the user
                else:
                    self.db.keep_in(key)  # gone: if it comes back, store it again
            linked, missing = set(), []
            for zfs_name, real, ino in self.db.links():
                if not self.fs.exists(zfs_name):
                    self.db.unlink(zfs_name)
                    continue
                key = path_key(real)
                if key in present:
                    linked.add(key)
                elif (key not in self._claimed and self._under_organized(real)
                      and not Path(real).exists()):
                    missing.append((zfs_name, real, ino))
            new = [p for key, p in present.items()
                   if key not in linked and key not in self._claimed]

            if missing and new:  # a renamed or moved file keeps its ID
                by_ino = {}
                for p in new:
                    try:
                        ino = sys_stat(p).st_ino
                    except OSError:
                        continue
                    if ino:
                        by_ino[ino] = p
                still_missing = []
                for zfs_name, real, ino in missing:
                    p = by_ino.pop(ino, None) if ino else None
                    if p is None:
                        still_missing.append((zfs_name, real, ino))
                        continue
                    self._link(zfs_name, p)
                    new.remove(p)
                    self.db.log("relink", zfs_name, detail=f"real file moved to {p}")
                    self._changed("log")
                missing = still_missing

            for zfs_name, real, _ in missing:
                self.delete(zfs_name, why=f"{why}: {real}")

            to_store = []
            for p in new:
                if self.fs.exists(p.name) and not self.db.real_for(p.name):
                    self._link(p.name, p)  # stored before links existed: match by name
                else:
                    to_store.append(p)
        for p in to_store:
            self._store_new(p)

    def _store_new(self, p: Path) -> None:
        """Store a file found in an organized folder once it has finished copying."""
        if not wait_until_stable(p, interval=self.stable_interval):
            return
        with self._sync:
            if (path_key(p) in self._claimed or self.db.zfs_for(path_key(p))
                    or not p.is_file()):
                return
            try:
                stored = self.store(p, classify(p.name))
                self._link(stored["name"], p)
                self.db.log("mirror", stored["name"], stored["zone"],
                            detail=f"new file in an organized folder: {p}")
            except (ZoneFSError, OSError) as exc:
                self.db.log("error", p.name, detail=str(exc))
        self._changed()

    def catch_up(self) -> None:
        """Bring ZoneFS in line with the organized folders after time away."""
        with self._sync:
            if self.db.get("links_ready") != "1":
                self._links_from_history()
                self.db.set("links_ready", "1")
        self.sync_folders(why="real file deleted while not watching")

    def _links_from_history(self) -> None:
        """Rebuild links for files stored before links existed, from the activity log.

        Each "organize" entry names the real file; the "store" entry after it
        names the ZoneFS copy (the same name, or 'name (1).ext').
        """
        pending: list[str] = []
        links: dict[str, str] = {}
        for action, name, _zone, detail in self.db.rows():
            if action == "format":
                pending.clear()
                links.clear()
            elif action == "organize" and detail:
                for prefix in ("moved to ", "copied to "):
                    if detail.startswith(prefix):
                        pending.append(detail[len(prefix):])
            elif action == "store" and name:
                for i in range(len(pending) - 1, -1, -1):
                    if _stored_as(Path(pending[i]).name, name):
                        links[name] = pending.pop(i)
                        break
            elif action == "delete" and name:
                links.pop(name, None)
        for zfs_name, real in links.items():
            if (self.fs.exists(zfs_name) and not self.db.real_for(zfs_name)
                    and not self.db.zfs_for(path_key(real))):
                self._link(zfs_name, real)

    def _on_error(self, path, exc) -> None:
        self.db.log("error", Path(path).name, detail=str(exc))
        self._changed()

    # ------------------------------------------------------------ ZoneFS actions
    def store(self, path, category: str | None = None) -> dict:
        """Copy a real file's data into ZoneFS."""
        path = Path(path)
        data = read_file(path)
        with self.fs.lock:  # several organizers may store at once: pick name + write together
            info = self.fs.write_file(self._free_name(path.name), data,
                                      category or classify(path.name))
        grew = info.get("zone_grew")
        if grew:
            shifted = ", ".join(grew["zones_shifted"]) or "none"
            taken = ", ".join(f"{n} -{b}" for n, b in grew["reclaimed"].items())
            self.db.log("zone grow", zone=grew["zone"],
                        detail=f"+{grew['grew_by']} blocks; zones shifted: {shifted}; "
                               f"files moved: {grew['files_moved']}"
                               + (f"; free space taken back from {taken}" if taken else ""))
        self._log_file("store", info)
        self._changed()
        return info

    def import_files(self, paths, output=None) -> tuple[int, list[str]]:
        """Copy each file into <output>/<Category>/ and store it in ZoneFS.

        `output` is one of the organized folders (default: the first pair's).
        The original stays where it was; only the copy is organized.
        """
        output = Path(output) if output else self.output
        ok, errors = 0, []
        for p in paths:
            try:
                p = Path(p)
                category = classify(p.name)
                folder = output / category
                folder.mkdir(parents=True, exist_ok=True)
                dest = unique_destination(folder, p.name)
                self._claim(dest)
                try:
                    copy_file(p, dest)
                    self.db.log("organize", dest.name, category, detail=f"copied to {dest}")
                    with self._sync:
                        stored = self.store(dest, category)
                        self._link(stored["name"], dest)
                finally:
                    self._release(dest)
                ok += 1
            except (ZoneFSError, OSError) as exc:
                errors.append(f"{Path(p).name}: {exc}")
                self.db.log("error", Path(p).name, detail=str(exc))
        return ok, errors

    def delete(self, name: str, delete_real: bool = False, why: str = "") -> dict:
        """Delete a file from ZoneFS; with delete_real, also its real file."""
        with self._sync:
            real = self.db.real_for(name)
            self.db.unlink(name)  # first, so the mirror ignores the real file's deletion
            info = self.fs.locate(name)
            result = self.fs.delete_file(name)
            detail = (f"freed {result['freed']} blocks; {result['files_moved']} later "
                      f"files slid forward")
            self._log_file("delete", info, f"{why}; {detail}" if why else detail)
            if delete_real and real and Path(real).exists():
                sys_unlink(real)
                self.db.log("delete real", Path(real).name, info["zone"],
                            detail=f"deleted {real}")
            elif real and Path(real).exists():
                self.db.leave_out(path_key(real), real)  # don't store it again
        self._changed()
        return result

    def grow(self, name: str, kilobytes: int) -> dict:
        info = self.fs.append_file(name, os.urandom(kilobytes * 1024))
        self._log_file("grow", info, f"+{kilobytes} KB"
                       + ("; moved to the end of its zone" if info["moved"] else "; in place"))
        self._changed()
        return info

    def export(self, name: str, dest) -> None:
        write_file(dest, self.fs.read_file(name))
        self.db.log("export", name, detail=f"saved to {dest}")
        self._changed("log")

    def expand_zone(self, zone: str, blocks: int) -> dict:
        r = self.fs.expand_zone(zone, blocks)
        self.db.log("zone expand", zone=r["zone"],
                    detail=f"+{blocks} blocks; zones shifted: "
                           f"{', '.join(r['zones_shifted']) or 'none'}")
        self._changed()
        return r

    def shrink_zone(self, zone: str, blocks: int) -> dict:
        r = self.fs.shrink_zone(zone, blocks)
        self.db.log("zone shrink", zone=r["zone"], detail=f"-{blocks} blocks")
        self._changed()
        return r

    def zone_limits(self, zone: str) -> dict:
        """Current size of a zone, the smallest and largest size it can be resized to."""
        with self.fs.lock:
            z = self.fs.zone(zone)
            return {"zone": z.name, "length": z.length, "used": z.fill,
                    "min": max(z.fill, 1), "max": z.length + self.fs.unassigned_blocks()}

    def resize_zone(self, zone: str, new_length: int) -> dict:
        """Set a zone to exactly `new_length` blocks (expands or shrinks as needed)."""
        with self.fs.lock:
            lim = self.zone_limits(zone)
            if new_length < lim["min"]:
                raise ZoneFSError(
                    f"{lim['zone']} cannot be smaller than {lim['min']:,} blocks: "
                    f"{lim['used']:,} blocks are in use.")
            if new_length > lim["max"]:
                raise ZoneFSError(
                    f"{lim['zone']} can be at most {lim['max']:,} blocks: only "
                    f"{lim['max'] - lim['length']:,} blocks are unassigned. "
                    "Make another zone smaller first.")
            change = new_length - lim["length"]
            if change > 0:
                r = self.expand_zone(zone, change)
            elif change < 0:
                r = self.shrink_zone(zone, -change)
            else:
                r = {"zone": lim["zone"], "zones_shifted": []}
        r.update(old_length=lim["length"], length=new_length, change=change)
        return r

    def delete_all(self) -> int:
        """Delete every file from the disk image (real files are not touched).

        Real files that are still in an organized folder are kept out, so the
        mirror does not store them straight back.
        """
        with self._sync:
            files = sorted(self.fs.list_files(), key=lambda i: -i.start)  # last first: no sliding
            for inode in files:
                self.delete(inode.name, why="delete all files")
        self.db.log("delete all", detail=f"deleted {len(files)} files from the disk image")
        self._changed()
        return len(files)

    def check(self) -> list[str]:
        problems = self.fs.check()
        self.db.log("check", detail="; ".join(problems) or "disk is consistent")
        self._changed("log")
        return problems

    def new_disk(self, size_mb: float) -> None:
        self.stop_watching()  # no background import may touch the old disk
        with self._sync, self.fs.lock:
            self.fs.close()
            self.fs = ZoneFS.format(self.disk_path, size_mb=size_mb)
            self.db.clear_links()  # the old copies are gone
        self.db.log("format", detail=f"new {size_mb:g} MB disk image")
        self._changed()

    def close(self) -> None:
        self.stop_watching()
        self.fs.close()
        self.db.close()
