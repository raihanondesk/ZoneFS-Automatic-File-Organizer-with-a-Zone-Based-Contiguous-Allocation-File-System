# ZoneFS

An automatic file organizer with a zone-based contiguous allocation file system.

ZoneFS watches one or more folders. Each new file is sorted by type into
`<organized folder>/<Category>/`, and its data is stored in **ZoneFS**: a disk image that gives
each file type its own zone and keeps every file in one unbroken run of blocks. The organized
folders and the disk image stay in step: delete, rename or add a file in an organized folder and
ZoneFS follows.

## Features

- **Folder pairs.** Watch folder A → organized folder a, B → b, and so on. All pairs share one
  disk image, so allocation covers the files of every pair together.
- **Automatic sorting** into Images, Documents, Videos, Audio and Others. Partial downloads and
  lock files are skipped, a file is moved only once it stops changing, and nothing is overwritten
  (`name (1).ext`).
- **Mirroring.** Deleting a real file from an organized folder deletes its copy from the disk image.
  Renames and moves are followed. Files copied into an organized folder by hand are stored. Changes
  made while ZoneFS was closed are caught up when watching starts.
- **Add files to ZoneFS…** copies the chosen files into the organized folder and stores them. The
  original files stay where they are.
- **Zones.** A full zone grows into unassigned space and shifts its neighbours. **Resize zone…** sets
  a zone to a new size in blocks, within the allowed range shown in the dialog.
- **Disk map.** Each zone, the unassigned space, and where every file sits. Search, zoom, grow,
  export or delete a file. Deleting asks whether to delete the real file too.
- **Delete all files…** empties the disk image after a confirmation. The real files on the PC are
  not touched.
- **Check disk** verifies that zones don't overlap, every zone is packed, and the bitmap matches
  the file table.
- **System calls tab.** Every low-level call ZoneFS makes (`open`, `read`, `write`, `lseek`,
  `fsync`, `rename`, `unlink`, …) with counts, bytes and the latest calls.
- **Background watching.** Closing the window while watching can keep ZoneFS running hidden.
  **Start with Windows** starts it hidden at every log-in. Only one ZoneFS runs at a time: opening
  it again brings the running window back.
- **Refresh** and **Restart** buttons at the bottom right.
- **Activity log** of every change, kept in SQLite.
- **Evaluation** of ZoneFS against first-fit and best-fit allocation.

## Requirements

- Windows 10 or 11
- Python 3.11 or newer, with Tkinter (included in the python.org installer)
- `watchdog` and `matplotlib` (listed in `requirements.txt`)

## Run it

```
pip install -r requirements.txt
python main.py                  # open the app (or double-click ZoneFS.bat)
python main.py --background     # start hidden and keep watching
python main.py evaluate         # ZoneFS vs first-fit vs best-fit
python make_demo_files.py       # drop 40 sample files into workspace/Inbox
python -m unittest discover -s tests -v    # 55 tests
```

In the app, set up the folder pairs on the Dashboard and press **Start watching**. Then copy files
into a watch folder, or run `make_demo_files.py`.

The app keeps its own data in `workspace/`:

| Item | What it is |
|---|---|
| `Inbox/`, `Organized/` | The first folder pair (more pairs can point anywhere) |
| `zonefs.img` | The disk image, 256 MB (65,536 blocks of 4 KB) |
| `zonefs.db` | SQLite: activity log, settings, folder pairs, links between ZoneFS files and real files |
| `evaluation/` | Results of the last evaluation (`results.md`, `results.csv`, `comparison.png`) |

`--workspace DIR` uses another folder instead.

## Code

| Module | What it does |
|---|---|
| `main.py` | Launcher: window, `--background`, `evaluate`; single-instance check |
| `zonefs/config.py` | Block size, categories, extension map, temporary-file rules |
| `zonefs/syscalls.py` | Level 1 system calls (`os.open`, `os.read`, `os.write`, `os.lseek`, `os.fsync`, …) with a call log |
| `zonefs/organizer.py` | Watchdog observer thread + worker thread per folder pair; waits until a file is stable, then moves it |
| `zonefs/disk.py` | Block device, superblock, zone table, inode table, bitmap, LRU buffer cache |
| `zonefs/fs.py` | Contiguous allocation, compaction on delete, zone growth and shifting, file growth, disk check |
| `zonefs/journal.py` | Write-ahead journal for block moves; crash recovery |
| `zonefs/mirror.py` | Watches the organized folders and triggers a compare with ZoneFS |
| `zonefs/service.py` | Connects organizers, mirror, ZoneFS and history; folder pairs, resize, delete all |
| `zonefs/db.py` | SQLite history: log, settings, links, files left out of ZoneFS |
| `zonefs/background.py` | Single instance (local socket), Start with Windows |
| `zonefs/gui.py` | Tkinter window: Dashboard, Disk map & files, Activity log, System calls, Evaluation |
| `zonefs/evaluate.py` | Same workload through ZoneFS, first-fit and best-fit |
| `tests/` | 55 unit tests, one file per step |

## OS concepts used

| Concept | Where |
|---|---|
| System calls | All file and disk-image I/O goes through `zonefs/syscalls.py` (`O_BINARY`, `O_EXCL`, `fsync`, `ftruncate`, …) |
| Threads | Main (window) thread; per folder pair a Watchdog observer + organizer worker; mirror observer + worker; catch-up, single-instance listener and evaluation threads |
| Synchronization | Re-entrant lock on the zone table; mirror lock (always taken before the zone-table lock); history and log locks; thread-safe event queue to the window |
| Processes | Single instance over a local socket (IPC: a second launch asks the first to show itself); Restart starts a new process; Start with Windows runs it at log-in |
| File system | Superblock, inodes, free-block bitmap, contiguous allocation, compaction |
| Reliability | Write-ahead journal, crash recovery, buffer cache, disk check |

## Disk image format (4 KB blocks)

| Blocks | Region | Contents |
|---|---|---|
| 0 | Superblock | Magic `ZONEFS01`, version, block size, block count, start of every region |
| 1 | Zone table | 5 × (name, start, length, fill) |
| 2–33 | Inode table | 1,024 × 128-byte records: in use, zone, start block, block count, size, time, name |
| 34–35 | Bitmap | 1 bit per block, 1 = in use |
| 36–51 | Journal | Header (operation, progress, target zone layout) + move list |
| 52– | Data | Images, Documents, Videos, Audio, Others; each zone starts with 60% of its share, and the rest is unassigned space any zone can grow into |

(Block numbers are for the default 256 MB image.)

## Allocation rules

- **Zones by type.** A file is stored only in its own zone.
- **Contiguous.** A file of n blocks gets n consecutive blocks, right after the last file in its zone.
- **No gaps.** Deleting a file slides the later files in that zone forward at once.
- **Zone full.** The zone grows into unassigned space (by the shortfall plus 25% of its length when
  that much is free). If a neighbouring zone is in the way, it shifts; ZoneFS builds a "grow right"
  and a "grow left" plan and runs the one that moves fewer blocks. If unassigned space runs out,
  free space at the end of other zones is taken back. "Disk full" appears only when the whole disk
  is full.
- **Resize.** The new size must be at least the blocks the zone uses and at most its size plus the
  unassigned space. Anything else is refused, and nothing changes.
- **File growth.** A file grows in place if the next block is free. Otherwise it moves to the end
  of its zone and the hole is closed.
- **Crash safety.** Every plan of block moves is journaled first, with progress recorded after each
  chunk. On start-up, a plan that copied nothing is undone; otherwise it is finished. The bitmap and
  fill levels are then rebuilt from the inode table. Chunks are never larger than the distance a
  file moves, so a chunk can always be copied again.

## Results (3 seeds × 1,500 operations, 64 MB disk, 60–82% full)

| Metric | ZoneFS | First-fit | Best-fit |
|---|---|---|---|
| Failed allocations caused by fragmentation | 0 | 11.7 | 7.7 |
| Free holes on the disk (mean) | 4.7 | 25.3 | 23.9 |
| Type spread (1.0 = files of a type side by side) | 1.00 | 3.82 | 7.34 |
| Blocks of data moved | 1,585,420 | 28,822 | 34,548 |
| Time (s) | 4.69 | 0.65 | 0.64 |

ZoneFS removes fragmentation failures and keeps related files together. The price is data
movement: compaction after every delete, plus zone shifts, copies about 55× more blocks than
first-fit, and the run takes about 7× longer. In one run (seed 11), 46% of ZoneFS's moves came from
zone shifts, 37% from compaction after deletes and 16% from relocating files that grew. Changing the
growth margin from 0% to 100% did not change the total in any meaningful way. Times depend on the
computer; the other numbers are the same on every run. Full numbers are in `workspace/evaluation/`.

The textbook figure *1 − largest free run ÷ free space* stays around 50–60% for ZoneFS, because
each zone keeps its own free tail on purpose. Those tails can still be used, because a full zone
takes them back.

## Limits

- Windows decides where real files physically sit on the hard disk, so all allocation is shown
  inside the ZoneFS disk image. The organizer moves the real files; ZoneFS stores copies of their data.
- Files are read into memory whole, so a file must fit in RAM and on the disk image.
- `fsync` runs when a disk image is created and closed, not after every journal step. The journal
  protects against the program crashing, not against a power cut in the middle of a move.
- Windows only: Start with Windows uses the Windows Startup folder.
- Not done: the optional extension of mounting ZoneFS as a drive with FUSE or WinFsp.
