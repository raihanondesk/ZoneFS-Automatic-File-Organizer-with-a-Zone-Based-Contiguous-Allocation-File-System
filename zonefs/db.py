"""SQLite storage for the activity history and the app settings."""
import sqlite3
import threading
import time


class History:
    def __init__(self, path):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self._conn:
            self._conn.execute("""CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                action TEXT NOT NULL, name TEXT, zone TEXT,
                start INTEGER, "end" INTEGER, detail TEXT)""")
            self._conn.execute("""CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT)""")
            # which real file (in an organized folder) each ZoneFS file is a copy of;
            # real_key is the path normalised for comparison (case, slashes) and
            # real_ino the file's ID, which stays the same when it is renamed or moved
            self._conn.execute("""CREATE TABLE IF NOT EXISTS links (
                zfs_name TEXT PRIMARY KEY, real_path TEXT NOT NULL,
                real_key TEXT NOT NULL UNIQUE, real_ino INTEGER NOT NULL DEFAULT 0)""")
            # real files the user chose to keep out of ZoneFS ("delete only the ZoneFS copy")
            self._conn.execute("""CREATE TABLE IF NOT EXISTS left_out (
                real_key TEXT PRIMARY KEY, real_path TEXT NOT NULL)""")
            cols = [row[1] for row in self._conn.execute("PRAGMA table_info(links)")]
            if "real_ino" not in cols:
                self._conn.execute(
                    "ALTER TABLE links ADD COLUMN real_ino INTEGER NOT NULL DEFAULT 0")

    def log(self, action: str, name: str = "", zone: str = "", start: int | None = None,
            end: int | None = None, detail: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                'INSERT INTO history (ts, action, name, zone, start, "end", detail) '
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (time.time(), action, name, zone, start, end, detail))

    def recent(self, limit: int = 500) -> list[tuple]:
        with self._lock:
            return self._conn.execute(
                'SELECT ts, action, name, zone, start, "end", detail FROM history '
                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def rows(self) -> list[tuple]:
        """Every history row, oldest first: (action, name, zone, detail)."""
        with self._lock:
            return self._conn.execute(
                "SELECT action, name, zone, detail FROM history ORDER BY id").fetchall()

    def clear(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM history")

    # ------------------------------------------------------------ links
    def link(self, zfs_name: str, real_path, real_key: str, real_ino: int = 0) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM links WHERE zfs_name = ? OR real_key = ?",
                               (zfs_name, real_key))
            self._conn.execute(
                "INSERT INTO links (zfs_name, real_path, real_key, real_ino) "
                "VALUES (?, ?, ?, ?)", (zfs_name, str(real_path), real_key, real_ino))

    def unlink(self, zfs_name: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM links WHERE zfs_name = ?", (zfs_name,))

    def zfs_for(self, real_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT zfs_name FROM links WHERE real_key = ?",
                                     (real_key,)).fetchone()
        return row[0] if row else None

    def real_for(self, zfs_name: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT real_path FROM links WHERE zfs_name = ?",
                                     (zfs_name,)).fetchone()
        return row[0] if row else None

    def links(self) -> list[tuple[str, str, int]]:
        """Every (ZoneFS name, real path, real file ID)."""
        with self._lock:
            return self._conn.execute(
                "SELECT zfs_name, real_path, real_ino FROM links").fetchall()

    def clear_links(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM links")

    # ------------------------------------------------------------ left out
    def leave_out(self, real_key: str, real_path) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO left_out VALUES (?, ?)",
                               (real_key, str(real_path)))

    def keep_in(self, real_key: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM left_out WHERE real_key = ?", (real_key,))

    def left_out(self) -> dict[str, str]:
        """{path key: real path} of every file kept out of ZoneFS."""
        with self._lock:
            return dict(self._conn.execute("SELECT real_key, real_path FROM left_out"))

    def get(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?",
                                     (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)",
                               (key, str(value)))

    def close(self) -> None:
        with self._lock:
            self._conn.close()
