"""Step 6 - the ZoneFS window (Tkinter + Matplotlib).

Tabs:
  Dashboard        organizer controls, zone table, disk statistics, zone resizing
  Disk map         allocation visualizer: pick a file, see its zone, start/end
                   block and block list highlighted on a map of the whole disk
  Activity log     the SQLite history
  Evaluation       ZoneFS vs first-fit vs best-fit (step 7)
"""
import math
import queue
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import numpy as np
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.colors import ListedColormap
from matplotlib.figure import Figure
from matplotlib.patches import Patch

from . import background as bg
from . import evaluate, syscalls
from .config import CATEGORIES
from .disk import ZoneFSError
from .service import ZoneFSApp

# used (shade A), used (shade B, so neighbouring files are distinguishable), free
ZONE_COLORS = {
    "Images": ("#2F6DB5", "#5E93D1", "#DCE7F5"),
    "Documents": ("#D9730D", "#F0A04B", "#FBE7D0"),
    "Videos": ("#C23B4E", "#DE6E7E", "#F6D8DC"),
    "Audio": ("#2B8F45", "#5CB874", "#D7EEDC"),
    "Others": ("#7752A6", "#9F80C6", "#E8E0F2"),
}
META, UNASSIGNED, HIGHLIGHT, PAD = 0, 1, 17, 18
COLORS = ["#8A8A8A", "#EEEEEE"]
for _name in CATEGORIES:
    a, b, free = ZONE_COLORS[_name]
    COLORS += [free, a, b]
COLORS += ["#000000", "#FFFFFF"]
CMAP = ListedColormap(COLORS)


def block_ranges(blocks: list[int]) -> str:
    return f"{blocks[0]}–{blocks[-1]}" if len(blocks) > 1 else str(blocks[0])


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


class ZoneFSWindow:
    def __init__(self, root: tk.Tk, app: ZoneFSApp, instance=None, main_py=None,
                 background: bool = False):
        self.root, self.app = root, app
        self.instance = instance  # SingleInstance: "show" requests from new launches
        self.main_py = main_py    # for Restart and Start with Windows
        self.selected: str | None = None
        root.title("ZoneFS - Automatic File Organizer")
        root.geometry("1320x840")
        root.minsize(1000, 780)
        style = ttk.Style(root)
        style.configure("Treeview", rowheight=22)
        style.configure("Big.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("Stat.TLabel", font=("Segoe UI", 10))
        style.configure("Small.TButton", padding=(6, 1))

        bar = ttk.Frame(root)
        bar.pack(fill="x", side="bottom")
        self.status = ttk.Label(bar, anchor="w", padding=(10, 2), text="Ready")
        self.status.pack(side="left", fill="x", expand=True)
        ttk.Button(bar, text="Restart", style="Small.TButton",
                   command=self.restart).pack(side="right", padx=(0, 8), pady=2)
        ttk.Button(bar, text="⟳ Refresh", style="Small.TButton",
                   command=self.manual_refresh).pack(side="right", padx=(0, 4), pady=2)
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        self._build_dashboard()
        self._build_map()
        self._build_log()
        self._build_syscalls()
        self._build_evaluation()

        # keep watching across restarts and log-ins if it was on
        if app.db.get("watching") == "1" or background:
            app.start_watching()
        self.refresh()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if background:
            root.withdraw()  # hidden: open ZoneFS again to bring the window back
        root.after(400, self._poll)

    # ================================================================ dashboard
    def _build_dashboard(self):
        tab = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(tab, text="  Dashboard  ")

        org = ttk.LabelFrame(tab, text="Automatic organizer · folder pairs", padding=10)
        org.pack(fill="x")
        # One row per pair: files from the watch folder are sorted into its organized folder.
        self.pair_tree = ttk.Treeview(org, columns=("n", "inbox", "output"), show="headings",
                                      height=3, selectmode="browse")
        for c, h, w in (("n", "#", 36), ("inbox", "Watch folder (inbox)", 420),
                        ("output", "Organized folder", 420)):
            self.pair_tree.heading(c, text=h, anchor="w")
            self.pair_tree.column(c, width=w, anchor="w", stretch=(c != "n"))
        self.pair_tree.grid(row=0, column=0, sticky="ew")
        pair_btns = ttk.Frame(org)
        pair_btns.grid(row=1, column=0, sticky="w", pady=(6, 0))
        for text, cmd in [("Add folder pair…", self.add_pair),
                          ("Change watch folder…", lambda: self.change_pair("inbox")),
                          ("Change organized folder…", lambda: self.change_pair("output")),
                          ("Remove pair", self.remove_pair)]:
            ttk.Button(pair_btns, text=text, command=cmd).pack(side="left", padx=(0, 6))
        org.columnconfigure(0, weight=1)
        self.watch_btn = ttk.Button(org, text="Start watching", command=self.toggle_watch)
        self.watch_btn.grid(row=0, column=1, padx=(10, 0), ipadx=10, ipady=8)
        self.watch_state = ttk.Label(org, text="")
        self.watch_state.grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.startup_var = tk.BooleanVar(value=bg.startup_enabled())
        ttk.Checkbutton(org, text="Start with Windows (watch in the background)",
                        variable=self.startup_var,
                        command=self.toggle_startup).grid(row=2, column=1, sticky="e",
                                                          pady=(6, 0))

        stats = ttk.Frame(tab, padding=(0, 12))
        stats.pack(fill="x")
        self.stat_labels = {}
        for i, (key, title) in enumerate([("files", "Files"), ("used", "Used blocks"),
                                          ("unassigned", "Unassigned blocks"),
                                          ("moved", "Blocks moved (session)"),
                                          ("cache", "Cache hit rate"),
                                          ("disk", "Disk image")]):
            box = ttk.Frame(stats, padding=(0, 0, 28, 0))
            box.grid(row=0, column=i, sticky="w")
            ttk.Label(box, text=title, style="Stat.TLabel").pack(anchor="w")
            self.stat_labels[key] = ttk.Label(box, text="-", style="Big.TLabel")
            self.stat_labels[key].pack(anchor="w")

        # the button row is packed first at the bottom, so it is never pushed off-screen
        btns = ttk.Frame(tab, padding=(0, 10, 0, 0))
        btns.pack(fill="x", side="bottom")
        zones = ttk.LabelFrame(tab, text="Zones", padding=10)
        zones.pack(fill="both", expand=True)
        cols = ("zone", "start", "end", "length", "used", "free", "files", "pct")
        heads = ("Zone", "Start block", "End block", "Length", "Used", "Free", "Files", "% used")
        self.zone_tree = ttk.Treeview(zones, columns=cols, show="headings", height=6)
        for c, h in zip(cols, heads):
            self.zone_tree.heading(c, text=h)
            self.zone_tree.column(c, width=110, anchor="e" if c != "zone" else "w")
        for name in CATEGORIES:
            self.zone_tree.tag_configure(name, background=ZONE_COLORS[name][2])
        self.zone_tree.tag_configure("unassigned", background="#EEEEEE", foreground="#555")
        self.zone_tree.pack(fill="x")
        self.zone_chart_fig = Figure(figsize=(8, 2.2), dpi=100)
        self.zone_chart = FigureCanvasTkAgg(self.zone_chart_fig, zones)
        self.zone_chart.get_tk_widget().pack(fill="both", expand=True, pady=(8, 0))

        for text, cmd in [("Add files to ZoneFS…", self.add_files),
                          ("Resize zone…", self.resize_zone),
                          ("Check disk", self.check_disk),
                          ("New disk image…", self.new_disk)]:
            ttk.Button(btns, text=text, command=cmd).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="Delete all files…",
                   command=self.delete_all).pack(side="right")

    def _draw_zone_chart(self, info, unassigned: int):
        fig = self.zone_chart_fig
        fig.clear()
        ax = fig.add_subplot(111)
        # bottom bar: space not given to any zone, available to whichever zone grows
        names = ["Unassigned"] + [z["zone"] for z in info][::-1]
        used = [0] + [z["used"] for z in info][::-1]
        free = [unassigned] + [z["free"] for z in info][::-1]
        zones = names[1:]
        ax.barh(["Unassigned"], [unassigned], color="#E4E4E4", edgecolor="#8A8A8A",
                linewidth=0.6, hatch="//")
        ax.barh(zones, used[1:], color=[ZONE_COLORS[n][0] for n in zones])
        ax.barh(zones, free[1:], left=used[1:], color=[ZONE_COLORS[n][2] for n in zones],
                edgecolor=[ZONE_COLORS[n][0] for n in zones], linewidth=0.6)
        pad = max(1, sum(used + free) * 0.004)
        ax.text(unassigned + pad, 0, f"{unassigned:,} blocks available to any zone",
                va="center", fontsize=8, color="#444")
        for y, (u, f) in enumerate(zip(used[1:], free[1:]), start=1):
            ax.text(u + f + pad, y, f"{u}/{u + f}", va="center", fontsize=8, color="#444")
        ax.set_xlim(0, max(u + f for u, f in zip(used, free)) * 1.4 or 1)  # room for labels
        ax.set_xlabel("blocks", fontsize=8)
        ax.tick_params(labelsize=8)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        fig.tight_layout(pad=0.4)
        self.zone_chart.draw_idle()

    # ================================================================ disk map
    def _build_map(self):
        tab = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(tab, text="  Disk map & files  ")
        pane = ttk.PanedWindow(tab, orient="horizontal")
        pane.pack(fill="both", expand=True)

        left = ttk.Frame(pane)
        pane.add(left, weight=2)
        search = ttk.Frame(left)
        search.pack(fill="x", pady=(0, 6))
        ttk.Label(search, text="Search").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self.refresh_files())
        ttk.Entry(search, textvariable=self.search_var).pack(side="left", fill="x",
                                                             expand=True, padx=6)
        cols = ("name", "zone", "start", "end", "blocks", "size")
        self.file_tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        for c, h, w in zip(cols, ("Name", "Zone", "Start", "End", "Blocks", "Size"),
                           (190, 85, 60, 60, 55, 75)):
            self.file_tree.heading(c, text=h)
            self.file_tree.column(c, width=w, anchor="w" if c in ("name", "zone") else "e")
        for name in CATEGORIES:
            self.file_tree.tag_configure(name, background=ZONE_COLORS[name][2])
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=scroll.set)
        self.file_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        self.file_tree.bind("<<TreeviewSelect>>", self.on_select_file)

        right = ttk.Frame(pane)
        pane.add(right, weight=5)
        # Bottom widgets are packed first so the map only takes what is left.
        self.block_text = tk.Text(right, height=3, wrap="word", font=("Consolas", 9),
                                  relief="flat", background="#F7F7F7")
        self.block_text.pack(side="bottom", fill="x", pady=(6, 0))
        actions = ttk.Frame(right, padding=(0, 6, 0, 0))
        actions.pack(side="bottom", fill="x")
        for text, cmd in [("Grow file…", self.grow_file), ("Delete file", self.delete_file),
                          ("Export file…", self.export_file)]:
            ttk.Button(actions, text=text, command=cmd).pack(side="left", padx=(0, 8))
        self.zoom_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(actions, text="Zoom to selected file", variable=self.zoom_var,
                        command=self.draw_map).pack(side="right")
        self.detail = ttk.Label(right, text="Select a file to see where it lives on the disk. "
                                            "Click the map to identify any block.",
                                justify="left", font=("Segoe UI", 10, "bold"),
                                padding=(0, 6, 0, 0))
        self.detail.pack(side="bottom", fill="x", anchor="w")
        self.map_fig = Figure(figsize=(8, 5), dpi=100)
        self.map_canvas = FigureCanvasTkAgg(self.map_fig, right)
        self.map_canvas.get_tk_widget().pack(fill="both", expand=True)
        self.map_canvas.mpl_connect("button_press_event", self.on_map_click)

    def _map_grid(self):
        fs = self.app.fs
        total = fs.disk.total_blocks
        cols = 256 if total >= 16384 else 128 if total >= 4096 else 64
        rows = math.ceil(total / cols)
        arr = np.full(rows * cols, PAD, dtype=np.int16)
        arr[:total] = UNASSIGNED
        arr[:fs.disk.data_start] = META
        with fs.lock:
            for z in fs.zones:
                arr[z.start:z.end] = 2 + 3 * z.zid
                for i, f in enumerate(fs.files_in_zone(z.zid)):
                    arr[f.start:f.end] = 3 + 3 * z.zid + (i % 2)
            if self.selected and fs.exists(self.selected):
                loc = fs.locate(self.selected)
                arr[loc["start"]:loc["end"] + 1] = HIGHLIGHT
        return arr.reshape(rows, cols), cols

    def draw_map(self):
        grid, cols = self._map_grid()
        self._map_cols = cols
        fig = self.map_fig
        fig.clear()
        ax = fig.add_subplot(111)
        ax.imshow(grid, cmap=CMAP, vmin=0, vmax=len(COLORS) - 1, interpolation="nearest",
                  aspect="auto")
        ax.set_xticks([])
        ax.set_ylabel(f"block number ÷ {cols}", fontsize=8)
        ax.tick_params(labelsize=7)
        ax.set_title(f"Disk map · {self.app.fs.disk.total_blocks:,} blocks of "
                     f"{self.app.fs.bs // 1024} KB · one cell = one block", fontsize=9)
        fs = self.app.fs
        if self.selected and fs.exists(self.selected):
            loc = fs.locate(self.selected)
            r0, r1 = loc["start"] // cols, loc["end"] // cols
            ax.annotate(self.selected, xy=(loc["start"] % cols, r0), xytext=(8, -14),
                        textcoords="offset points", fontsize=8, fontweight="bold",
                        bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="black", lw=0.6),
                        arrowprops=dict(arrowstyle="-", color="black", lw=0.8))
            if self.zoom_var.get():
                pad = max(6, (r1 - r0) // 3)
                ax.set_ylim(min(grid.shape[0], r1 + pad) - 0.5, max(0, r0 - pad) - 0.5)
        handles = [Patch(color=ZONE_COLORS[n][0], label=n) for n in CATEGORIES]
        handles += [Patch(facecolor=ZONE_COLORS["Images"][2], edgecolor="#999",
                          label="free in zone"),
                    Patch(facecolor=COLORS[UNASSIGNED], edgecolor="#999", label="unassigned"),
                    Patch(color=COLORS[META], label="metadata"),
                    Patch(color=COLORS[HIGHLIGHT], label="selected file")]
        ax.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, -0.02), ncol=5,
                  fontsize=7.5, frameon=False)
        fig.tight_layout(pad=0.5)
        self.map_canvas.draw_idle()

    def on_map_click(self, event):
        if event.inaxes is None or event.xdata is None:
            return
        n = int(round(event.ydata)) * self._map_cols + int(round(event.xdata))
        if 0 <= n < self.app.fs.disk.total_blocks:
            self.status.config(text=f"Block {n}: {self.app.fs.block_owner(n)}")

    def on_select_file(self, _event=None):
        sel = self.file_tree.selection()
        if not sel:
            return
        self.selected = self.file_tree.item(sel[0], "values")[0]
        self.show_selected()
        self.draw_map()

    def show_selected(self):
        fs = self.app.fs
        self.block_text.delete("1.0", "end")
        if not self.selected or not fs.exists(self.selected):
            self.detail.config(text="Select a file to see where it lives on the disk.")
            return
        loc = fs.locate(self.selected)
        self.detail.config(
            text=f"{loc['name']}  ·  zone {loc['zone']}  ·  start {loc['start']}  ·  "
                 f"end {loc['end']}  ·  {loc['count']} blocks  ·  {human(loc['size'])}")
        blocks = loc["blocks"]
        shown = ", ".join(map(str, blocks[:400]))
        more = f" … (+{len(blocks) - 400} more)" if len(blocks) > 400 else ""
        real = self.app.real_file(self.selected)
        source = f"Real file: {real}" if real else "Real file: not linked (ZoneFS copy only)"
        self.block_text.insert("1.0", f"{source}\n\nBlock list ({block_ranges(blocks)}): "
                                      f"{shown}{more}")

    def refresh_files(self):
        query = self.search_var.get().lower()
        tree = self.file_tree
        tree.delete(*tree.get_children())
        fs = self.app.fs
        for f in fs.list_files():
            if query and query not in f.name.lower():
                continue
            zone = fs.zones[f.zone].name
            iid = tree.insert("", "end", values=(f.name, zone, f.start, f.end - 1, f.count,
                                                 human(f.size)), tags=(zone,))
            if f.name == self.selected:
                tree.selection_set(iid)
                tree.see(iid)

    # ================================================================ log
    def _build_log(self):
        tab = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(tab, text="  Activity log  ")
        cols = ("time", "action", "name", "zone", "blocks", "detail")
        self.log_tree = ttk.Treeview(tab, columns=cols, show="headings")
        for c, h, w in zip(cols, ("Time", "Action", "File", "Zone", "Blocks", "Details"),
                           (140, 90, 220, 90, 100, 520)):
            self.log_tree.heading(c, text=h)
            self.log_tree.column(c, width=w, anchor="w")
        self.log_tree.tag_configure("error", foreground="#B00020")
        self.log_tree.tag_configure("recovery", foreground="#8A4B00")
        self.log_tree.tag_configure("delete real", foreground="#B00020")
        scroll = ttk.Scrollbar(tab, orient="vertical", command=self.log_tree.yview)
        self.log_tree.configure(yscrollcommand=scroll.set)
        bar = ttk.Frame(tab)
        bar.pack(fill="x", side="bottom", pady=(8, 0))
        ttk.Button(bar, text="Clear log", command=self.clear_log).pack(side="left")
        self.log_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")

    def refresh_log(self):
        tree = self.log_tree
        tree.delete(*tree.get_children())
        for ts, action, name, zone, start, end, detail in self.app.db.recent():
            blocks = "" if start is None else f"{start}–{end}"
            tree.insert("", "end", values=(time.strftime("%Y-%m-%d %H:%M:%S",
                                                         time.localtime(ts)),
                                           action, name or "", zone or "", blocks,
                                           detail or ""),
                        tags=(action,))

    def clear_log(self):
        if messagebox.askyesno("Clear log", "Delete the whole activity history?"):
            self.app.db.clear()
            self.refresh_log()

    # ================================================================ system calls
    def _build_syscalls(self):
        tab = ttk.Frame(self.tabs, padding=10)
        self.syscall_tab = tab
        self.tabs.add(tab, text="  System calls  ")
        self._syscall_seen = -1
        ttk.Label(tab, foreground="#555", wraplength=1200, justify="left", text=(
            "Every read and write of the disk image, and every move or copy of a real file, "
            "is made with low-level system calls (os.open, os.read, os.write, os.lseek, "
            "os.fsync, os.close, os.rename ...). The table counts each call since the app "
            "started; the list shows the most recent ones, newest first.")).pack(anchor="w")
        body = ttk.PanedWindow(tab, orient="horizontal")
        body.pack(fill="both", expand=True, pady=(8, 0))

        left = ttk.Frame(body)
        body.add(left, weight=1)
        self.syscall_total = ttk.Label(left, text="", style="Big.TLabel")
        self.syscall_total.pack(anchor="w", pady=(0, 6))
        self.syscall_counts = ttk.Treeview(left, columns=("call", "count", "bytes"),
                                           show="headings")
        for c, h, w in (("call", "System call", 110), ("count", "Calls", 90),
                        ("bytes", "Bytes moved", 120)):
            self.syscall_counts.heading(c, text=h, anchor="w" if c == "call" else "e")
            self.syscall_counts.column(c, width=w, anchor="w" if c == "call" else "e")
        self.syscall_counts.pack(fill="both", expand=True)

        right = ttk.Frame(body)
        body.add(right, weight=4)
        cols = ("time", "thread", "call", "args", "result")
        self.syscall_tree = ttk.Treeview(right, columns=cols, show="headings")
        for c, h, w in zip(cols, ("Time", "Thread", "Call", "Arguments", "Result"),
                           (100, 140, 80, 440, 160)):
            self.syscall_tree.heading(c, text=h, anchor="w")
            self.syscall_tree.column(c, width=w, anchor="w")
        self.syscall_tree.tag_configure("error", foreground="#B00020")
        scroll = ttk.Scrollbar(right, orient="vertical", command=self.syscall_tree.yview)
        self.syscall_tree.configure(yscrollcommand=scroll.set)
        bar = ttk.Frame(right)
        bar.pack(fill="x", side="bottom", pady=(8, 0))
        ttk.Button(bar, text="Clear", command=self.clear_syscalls).pack(side="left")
        self.syscall_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")

    def refresh_syscalls(self, force: bool = False):
        total, counts, nbytes, recent = syscalls.LOG.snapshot()
        if total == self._syscall_seen and not force:
            return
        self._syscall_seen = total
        self.syscall_total.config(text=f"{total:,} system calls")
        self.syscall_counts.delete(*self.syscall_counts.get_children())
        for call, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            self.syscall_counts.insert("", "end", values=(
                call, f"{n:,}", human(nbytes[call]) if nbytes.get(call) else ""))
        tree = self.syscall_tree
        tree.delete(*tree.get_children())
        for ts, thread, call, args, result in reversed(recent[-400:]):
            stamp = time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int(ts * 1000) % 1000:03d}"
            tree.insert("", "end", values=(stamp, thread, call, args, result),
                        tags=("error",) if result.startswith("error") else ())

    def clear_syscalls(self):
        syscalls.LOG.clear()
        self.refresh_syscalls(force=True)

    # ================================================================ evaluation
    def _build_evaluation(self):
        tab = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(tab, text="  Evaluation  ")
        self._eval_queue: "queue.Queue[tuple]" = queue.Queue()
        top = ttk.Frame(tab)
        top.pack(fill="x")
        ttk.Label(top, wraplength=900, justify="left",
                  text=f"Runs one workload of creates, deletes and file growth through "
                       f"ZoneFS, first-fit and best-fit contiguous allocation on a "
                       f"{evaluate.DISK_MB} MB disk ({len(evaluate.SEEDS)} seeds × "
                       f"{evaluate.N_OPS} operations, kept 60–82% full). All three write "
                       f"real data, so times include disk I/O.").pack(side="left")
        self.eval_btn = ttk.Button(top, text="Run comparison", command=self.run_evaluation)
        self.eval_btn.pack(side="right", ipadx=10, ipady=6)
        self.eval_status = ttk.Label(tab, text="Not run yet - takes about a minute.",
                                     foreground="#555", padding=(0, 6))
        self.eval_status.pack(fill="x")

        body = ttk.PanedWindow(tab, orient="horizontal")
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        body.add(left, weight=2)
        cols = ("metric", "ZoneFS", "First-fit", "Best-fit")
        self.eval_tree = ttk.Treeview(left, columns=cols, show="headings", height=9)
        for c, w in zip(cols, (200, 85, 85, 85)):
            self.eval_tree.heading(c, text="Metric (mean of seeds)" if c == "metric" else c)
            self.eval_tree.column(c, width=w, anchor="w" if c == "metric" else "e")
        self.eval_tree.pack(fill="x")
        self.eval_text = tk.Text(left, wrap="word", font=("Segoe UI", 9), relief="flat",
                                 background="#F7F7F7", height=14)
        self.eval_text.pack(fill="both", expand=True, pady=(8, 0))
        right = ttk.Frame(body)
        body.add(right, weight=3)
        self.eval_fig = Figure(figsize=(7, 5), dpi=100)
        self.eval_canvas = FigureCanvasTkAgg(self.eval_fig, right)
        self.eval_canvas.get_tk_widget().pack(fill="both", expand=True)

    def run_evaluation(self):
        self.eval_btn.config(state="disabled")
        self.eval_status.config(text="Running…")
        outdir = self.app.workspace / "evaluation"

        def work():
            try:
                res = evaluate.run_all(outdir, progress=lambda m: self._eval_queue.put(("msg", m)))
                self._eval_queue.put(("done", res))
            except Exception as exc:  # shown in the window, not lost in a thread
                self._eval_queue.put(("error", str(exc)))
        threading.Thread(target=work, name="evaluation", daemon=True).start()

    def show_evaluation(self, results):
        summary = evaluate.summarize(results)
        self.eval_tree.delete(*self.eval_tree.get_children())
        for row in evaluate.table_rows(summary):
            self.eval_tree.insert("", "end", values=row)
        self.eval_text.delete("1.0", "end")
        self.eval_text.insert("1.0", "\n\n".join("• " + s for s in evaluate.findings(summary)))
        evaluate.make_figure(results, self.eval_fig)
        self.eval_canvas.draw_idle()
        self.eval_status.config(text=f"Done. Saved results.csv, results.md and "
                                     f"comparison.png to {self.app.workspace / 'evaluation'}")
        self.eval_btn.config(state="normal")

    # ================================================================ refresh
    def refresh(self):
        fs, app = self.app.fs, self.app
        selected = self._selected_pair()
        self.pair_tree.delete(*self.pair_tree.get_children())
        for i, (inbox, output) in enumerate(app.pairs):
            self.pair_tree.insert("", "end", iid=str(i), values=(i + 1, inbox, output))
        if selected is not None and selected < len(app.pairs):
            self.pair_tree.selection_set(str(selected))
        self.watch_btn.config(text="Stop watching" if app.watching else "Start watching")
        n = len(app.pairs)
        self.watch_state.config(
            text=(f"● Watching {n} folder{'s' if n > 1 else ''} - new files are sorted into "
                  f"their organized folder and stored in ZoneFS"
                  if app.watching else "○ Not watching"),
            foreground="#1B7F3B" if app.watching else "#777")
        u = fs.usage()
        self.stat_labels["files"].config(text=f"{u['files']:,}")
        self.stat_labels["used"].config(text=f"{u['used']:,} / {u['data_blocks']:,}")
        self.stat_labels["unassigned"].config(text=f"{u['unassigned']:,}")
        self.stat_labels["moved"].config(text=f"{u['blocks_moved']:,}")
        self.stat_labels["cache"].config(text=f"{u['cache_hit_rate']:.0%}")
        self.stat_labels["disk"].config(text=human(fs.disk.total_blocks * fs.bs))
        info = fs.zone_info()
        self.zone_tree.delete(*self.zone_tree.get_children())
        for z in info:
            self.zone_tree.insert("", "end", tags=(z["zone"],), values=(
                z["zone"], z["start"], z["end"], z["length"], z["used"], z["free"], z["files"],
                f"{z['used'] / z['length']:.0%}" if z["length"] else "-"))
        self.zone_tree.insert("", "end", tags=("unassigned",), values=(
            "Unassigned", "", "", u["unassigned"], "",
            u["unassigned"], "", ""))
        self._draw_zone_chart(info, u["unassigned"])
        self.refresh_files()
        self.show_selected()
        self.draw_map()
        self.refresh_log()

    def _poll(self):
        changed = False
        try:
            while True:
                self.app.events.get_nowait()
                changed = True
        except Exception:
            pass
        if changed and self.root.state() != "withdrawn":
            self.refresh()
        if self.instance is not None:
            while not self.instance.requests.empty():  # ZoneFS was opened again
                self.instance.requests.get_nowait()
                self.show_window()
        if self.tabs.select() == str(self.syscall_tab):
            self.refresh_syscalls()
        while not self._eval_queue.empty():
            kind, payload = self._eval_queue.get_nowait()
            if kind == "msg":
                self.eval_status.config(text=payload)
            elif kind == "done":
                self.show_evaluation(payload)
            else:
                self.eval_status.config(text=f"Evaluation failed: {payload}")
                self.eval_btn.config(state="normal")
        self.root.after(400, self._poll)

    def _run(self, action, success=None):
        """Run a ZoneFS action and show any error in a dialog."""
        try:
            result = action()
        except ZoneFSError as exc:
            messagebox.showerror("ZoneFS", str(exc))
            return None
        if success:
            self.status.config(text=success(result) if callable(success) else success)
        return result

    # ================================================================ actions
    def _selected_pair(self) -> int | None:
        sel = self.pair_tree.selection()
        return int(sel[0]) if sel else None

    def _pick_pair(self) -> int | None:
        """The selected pair; the only pair if there is just one."""
        index = self._selected_pair()
        if index is None and len(self.app.pairs) == 1:
            index = 0
        if index is None:
            messagebox.showinfo("ZoneFS", "Select a folder pair in the list first.")
        return index

    def add_pair(self):
        inbox = filedialog.askdirectory(title="Choose the folder to watch (inbox)")
        if not inbox:
            return
        output = filedialog.askdirectory(title="Choose where its files are organized",
                                         initialdir=inbox)
        if not output:
            return
        if self._run(lambda: self.app.add_pair(inbox, output) or True,
                     f"Added folder pair: {inbox} -> {output}"):
            self.refresh()

    def change_pair(self, key):
        index = self._pick_pair()
        if index is None:
            return
        current = self.app.pairs[index][0 if key == "inbox" else 1]
        title = ("Choose the folder to watch (inbox)" if key == "inbox"
                 else "Choose where its files are organized")
        folder = filedialog.askdirectory(title=title, initialdir=current)
        if folder and self._run(lambda: self.app.update_pair(index, **{key: folder}) or True,
                                f"Pair {index + 1} updated"):
            self.refresh()

    def remove_pair(self):
        index = self._pick_pair()
        if index is None:
            return
        inbox, output = self.app.pairs[index]
        if not messagebox.askyesno("Remove folder pair",
                                   f"Stop watching {inbox}?\n\nFiles already in {output} "
                                   "and in ZoneFS are kept."):
            return
        if self._run(lambda: self.app.remove_pair(index) or True, f"Removed pair {index + 1}"):
            self.pair_tree.selection_set(())
            self.refresh()

    def _ask_output(self):
        """Which organized folder the Add files button should use."""
        outputs = list(dict.fromkeys(str(o) for _, o in self.app.pairs))
        if len(outputs) == 1:
            return outputs[0]
        dlg = tk.Toplevel(self.root)
        dlg.title("Add files to ZoneFS")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=14)
        frm.pack()
        index = self._selected_pair()
        default = str(self.app.pairs[index][1]) if index is not None else outputs[0]
        var = tk.StringVar(value=default)
        ttk.Label(frm, text="Organize the copies into").grid(row=0, column=0, sticky="w")
        ttk.Combobox(frm, values=outputs, textvariable=var, state="readonly",
                     width=60).grid(row=1, column=0, pady=6)
        result = {}

        def ok():
            result["v"] = var.get()
            dlg.destroy()
        ttk.Button(frm, text="OK", command=ok).grid(row=2, column=0, pady=(6, 0))
        dlg.bind("<Return>", lambda _e: ok())
        self.root.wait_window(dlg)
        return result.get("v")

    def toggle_watch(self):
        if self.app.watching:
            self.app.stop_watching()
            self.app.db.set("watching", "0")
        else:
            self.app.start_watching()
            self.app.db.set("watching", "1")  # resume after a restart or log-in
        self.refresh()

    def add_files(self):
        paths = filedialog.askopenfilenames(title="Add files to ZoneFS")
        if not paths:
            return
        output = self._ask_output()
        if output:
            ok, errors = self.app.import_files(paths, output)
            self.status.config(text=f"Stored {ok} file(s) in ZoneFS and in {output}.")
            if errors:
                messagebox.showerror("Some files were not stored", "\n".join(errors[:15]))

    def _ask_resize(self):
        """Ask for a zone and its new size in blocks. Returns (zone, blocks) or None."""
        dlg = tk.Toplevel(self.root)
        dlg.title("Resize zone")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=14)
        frm.pack()
        zone_var, blocks_var = tk.StringVar(value=CATEGORIES[0]), tk.StringVar()
        info = ttk.Label(frm, justify="left", foreground="#444")
        ttk.Label(frm, text="Zone").grid(row=0, column=0, sticky="w", pady=4)
        combo = ttk.Combobox(frm, values=CATEGORIES, textvariable=zone_var, state="readonly",
                             width=16)
        combo.grid(row=0, column=1, sticky="w", pady=4)
        info.grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 8))
        ttk.Label(frm, text="New size (blocks)").grid(row=2, column=0, sticky="w", pady=4)
        entry = ttk.Entry(frm, textvariable=blocks_var, width=18)
        entry.grid(row=2, column=1, sticky="w", pady=4)
        bs = self.app.fs.bs

        def show_limits(_e=None):
            lim = self.app.zone_limits(zone_var.get())
            info.config(text=f"Now: {lim['length']:,} blocks ({human(lim['length'] * bs)}), "
                             f"{lim['used']:,} in use\n"
                             f"Allowed: {lim['min']:,} to {lim['max']:,} blocks")
            blocks_var.set(str(lim["length"]))
            entry.select_range(0, "end")
            entry.focus_set()
        combo.bind("<<ComboboxSelected>>", show_limits)
        show_limits()
        result = {}

        def ok():
            try:
                result["v"] = (zone_var.get(), int(blocks_var.get().replace(",", "")))
            except ValueError:
                messagebox.showerror("ZoneFS", "Enter the new size as a whole number of blocks",
                                     parent=dlg)
                return
            dlg.destroy()
        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=2, pady=(10, 0))
        ttk.Button(btns, text="Resize", command=ok).pack(side="left", padx=4)
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="left", padx=4)
        dlg.bind("<Return>", lambda _e: ok())
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self.root.wait_window(dlg)
        return result.get("v")

    def resize_zone(self):
        choice = self._ask_resize()
        if not choice:
            return
        zone, blocks = choice

        def done(r):
            if not r["change"]:
                return f"{r['zone']} is already {blocks:,} blocks"
            verb = "grew" if r["change"] > 0 else "shrank"
            shifted = ", ".join(r.get("zones_shifted") or []) or "none"
            return (f"{r['zone']} {verb} from {r['old_length']:,} to {r['length']:,} blocks"
                    + (f"; zones shifted: {shifted}" if r["change"] > 0 else ""))
        self._run(lambda: self.app.resize_zone(zone, blocks), done)

    def delete_all(self):
        n = len(self.app.fs.list_files())
        if not n:
            messagebox.showinfo("Delete all files", "The disk image has no files.")
            return
        if not messagebox.askyesno(
                "Delete all files",
                f"Delete all {n} files from the ZoneFS disk image?\n\n"
                "Only the copies inside the disk image are deleted. The real files on your "
                "PC are not touched, and they will not be stored again automatically.\n\n"
                "This cannot be undone.", icon="warning", default="no"):
            return
        self.selected = None
        self._run(self.app.delete_all, lambda k: f"Deleted all {k} files from the disk image")

    # ================================================================ app controls
    def manual_refresh(self):
        self.refresh()
        self.refresh_syscalls(force=True)
        self.status.config(text=f"Refreshed at {time.strftime('%H:%M:%S')}")

    def restart(self):
        """Close and start ZoneFS again (watching resumes if it was on)."""
        if self.main_py is None:
            messagebox.showinfo("Restart", "Restart works when ZoneFS is started from main.py.")
            return
        cmd = bg.launch_command(self.main_py, self.app.workspace)
        self._quit()
        subprocess.Popen(cmd, close_fds=True)

    def toggle_startup(self):
        if self.main_py is None:
            self.startup_var.set(bg.startup_enabled())
            return
        try:
            path = bg.set_startup(self.startup_var.get(), self.main_py, self.app.workspace)
        except OSError as exc:
            messagebox.showerror("Start with Windows", str(exc))
            self.startup_var.set(bg.startup_enabled())
            return
        self.status.config(text=(f"ZoneFS will start hidden and watching at log-in ({path})"
                                 if self.startup_var.get()
                                 else "ZoneFS will no longer start with Windows"))

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)  # come to the front, then behave normally
        self.root.after(300, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()
        self.refresh()

    def check_disk(self):
        problems = self.app.check()
        if problems:
            messagebox.showwarning("Check disk", "\n".join(problems))
        else:
            messagebox.showinfo("Check disk", "The disk image is consistent:\n"
                                "zones don't overlap, every zone is packed with no gaps, "
                                "and the bitmap matches the file table.")

    def new_disk(self):
        size = simpledialog.askinteger("New disk image", "Size in MB (this erases ZoneFS):",
                                       initialvalue=256, minvalue=4, maxvalue=4096,
                                       parent=self.root)
        if size and messagebox.askyesno("New disk image",
                                        f"Erase the current disk image and create a new "
                                        f"{size} MB one?"):
            self.selected = None
            self.app.new_disk(size)
            self.refresh()

    def _need_selection(self) -> bool:
        if not self.selected or not self.app.fs.exists(self.selected):
            messagebox.showinfo("ZoneFS", "Select a file in the list first.")
            return False
        return True

    def grow_file(self):
        if not self._need_selection():
            return
        kb = simpledialog.askinteger("Grow file", f"Append how many KB to {self.selected}?",
                                     initialvalue=64, minvalue=1, maxvalue=512 * 1024,
                                     parent=self.root)
        if kb:
            self._run(lambda: self.app.grow(self.selected, kb),
                      lambda r: f"{r['name']} grew to {r['count']} blocks "
                                + ("and moved to the end of its zone" if r["moved"]
                                   else "in place"))

    def delete_file(self):
        if not self._need_selection():
            return
        name = self.selected
        real = self.app.real_file(name)
        if real and Path(real).exists():
            answer = messagebox.askyesnocancel(
                "Delete file",
                f"Delete {name} from ZoneFS.\n\nAlso delete the real file?\n{real}\n\n"
                "Yes: delete both (the real file is deleted permanently, not sent to the "
                "Recycle Bin)\nNo: delete only the ZoneFS copy; the real file stays and is "
                "not stored again\nCancel: delete nothing",
                default="no", icon="warning")
            if answer is None:
                return
            delete_real = answer
        elif messagebox.askyesno("Delete file", f"Delete {name} from ZoneFS?"):
            delete_real = False
        else:
            return
        self.selected = None
        self._run(lambda: self.app.delete(name, delete_real=delete_real),
                  lambda r: f"Deleted {name}" + (" and its real file" if delete_real else "")
                            + f": {r['files_moved']} later files slid forward")

    def export_file(self):
        if not self._need_selection():
            return
        dest = filedialog.asksaveasfilename(initialfile=self.selected)
        if dest:
            self._run(lambda: self.app.export(self.selected, dest), f"Saved to {dest}")

    def on_close(self):
        if self.app.watching:
            answer = messagebox.askyesnocancel(
                "Close ZoneFS",
                "Keep watching your folders in the background?\n\n"
                "Yes: the window closes, ZoneFS keeps sorting and storing new files. "
                "Open ZoneFS again to bring the window back.\n"
                "No: quit ZoneFS completely.")
            if answer is None:
                return
            if answer:
                self.root.withdraw()
                return
        self._quit()

    def _quit(self):
        self.app.close()
        if self.instance is not None:
            self.instance.release()
        self.root.destroy()


def run(workspace, background: bool = False, instance=None, main_py=None) -> None:
    try:  # sharp text on high-DPI Windows screens
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    ZoneFSWindow(root, ZoneFSApp(workspace), instance=instance, main_py=main_py,
                 background=background)
    root.mainloop()
