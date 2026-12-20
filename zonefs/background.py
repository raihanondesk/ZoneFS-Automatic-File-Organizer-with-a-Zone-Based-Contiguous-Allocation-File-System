"""Running in the background.

Single instance: the first ZoneFS process listens on a local port (127.0.0.1
only, never the network). When ZoneFS is opened again, the new process finds
that port taken, asks the running one to show its window, and exits. So a
ZoneFS hidden in the background is brought back instead of a second copy
fighting over the same disk image.

Start with Windows: a small script in the user's Startup folder starts
ZoneFS hidden (`main.py --background`) at log-in, and it resumes watching.
"""
import os
import queue
import socket
import sys
import threading
import time
from pathlib import Path

PORT = int(os.environ.get("ZONEFS_PORT", "47391"))  # local port: "ZoneFS is running"
HELLO = b"zonefs?"     # what a new process sends
REPLY = b"zonefs!"     # what the running process answers


class SingleInstance:
    """Owns the port while this process runs; collects 'show' requests."""

    def __init__(self, port: int | None = None):
        self.port = port or PORT
        self.requests: "queue.Queue[str]" = queue.Queue()
        self._server: socket.socket | None = None

    def acquire(self, attempts: int = 6) -> bool:
        """True if this is the only ZoneFS. False if another one was asked to show itself."""
        for _ in range(attempts):
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: nobody else may share it
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                srv.bind(("127.0.0.1", self.port))
            except OSError:
                srv.close()
                if self._ask_running_to_show():
                    return False
                time.sleep(0.5)  # e.g. Restart: the old ZoneFS is still closing
                continue
            srv.listen(4)
            self._server = srv
            threading.Thread(target=self._serve, name="single-instance", daemon=True).start()
            return True
        return True  # the port is used by some other program: just run without it

    def _ask_running_to_show(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as s:
                s.sendall(HELLO + b"show")
                return s.recv(16) == REPLY
        except OSError:
            return False

    def _serve(self) -> None:
        srv = self._server
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return  # closed by release()
            with conn:
                try:
                    conn.settimeout(3)
                    msg = conn.recv(64)
                    if msg.startswith(HELLO):
                        conn.sendall(REPLY)
                        self.requests.put(msg[len(HELLO):].decode() or "show")
                        conn.recv(16)  # let the caller hang up first, so the port stays free
                except OSError:
                    pass

    def release(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None


# ---------------------------------------------------------------- start with Windows
def startup_folder() -> Path:
    return (Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
            / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup")


STARTUP_NAME = "ZoneFS (background).vbs"


def pythonw() -> str:
    """The windowless Python next to the one running now (no console window)."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def launch_command(main_py, workspace=None, background: bool = False) -> list[str]:
    cmd = [pythonw(), str(Path(main_py).resolve())]
    if workspace:
        cmd += ["--workspace", str(Path(workspace).resolve())]
    if background:
        cmd.append("--background")
    return cmd


def startup_enabled(folder: Path | None = None) -> bool:
    return ((folder or startup_folder()) / STARTUP_NAME).exists()


def set_startup(enabled: bool, main_py, workspace=None, folder: Path | None = None) -> Path:
    """Add or remove the script that starts ZoneFS hidden at log-in."""
    path = (folder or startup_folder()) / STARTUP_NAME
    if not enabled:
        if path.exists():
            path.unlink()
        return path
    cmd = launch_command(main_py, workspace, background=True)
    quoted = " ".join('""' + part + '""' for part in cmd)  # VBScript doubles inner quotes
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "' Starts ZoneFS hidden at log-in so it keeps watching your folders.\n"
        "' Untick 'Start with Windows' in ZoneFS (or delete this file) to stop it.\n"
        f'CreateObject("WScript.Shell").Run "{quoted}", 0, False\n', encoding="utf-8")
    return path
