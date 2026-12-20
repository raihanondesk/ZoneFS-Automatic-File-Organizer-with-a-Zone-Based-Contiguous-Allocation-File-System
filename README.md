# ZoneFS

**VIDEO LINK:** https://drive.google.com/file/d/17_ZJQ7muUrJXSpnpilLDQYt61MQf82mE/view?usp=drivesdk

**Automatic file organizer with a zone-based, contiguous-allocation file system.**
A Windows desktop app written in Python. Version: Alpha.

ZoneFS does two jobs in one program:

1. **Organizes files.** It watches folders and sorts every new file into a category folder (`Images`, `Documents`, `Videos`, `Audio`, `Others`).
2. **Stores a copy in its own file system.** Each file is placed in one unbroken run of blocks inside a zone of a 256 MB disk image (`zonefs.img`).

It is also an operating-systems teaching project: system calls, processes, threads, locks, journaling, crash recovery and a buffer cache are all used in real code and shown live in the app.

---

## Features

| Feature | Description |
|---|---|
| Folder pairs | Each watch folder has its own organized folder. All pairs share one disk image. |
| Automatic sorting | Files are classified by extension. A taken name becomes `name (1).ext`, so nothing is overwritten. Partial downloads are left alone until they finish. |
| Mirroring | Deleting a real file deletes its ZoneFS copy; renaming keeps it; restoring from the Recycle Bin stores it again. |
| Add files | Pick files from anywhere; they are copied into an organized folder and stored. |
| Dashboard | Zone table, per-zone bars, disk statistics, Resize zone, Check disk, New disk image, Delete all files. |
| Disk map | Every block on screen; click a file to see its zone, start block, end block and block list. |
| Activity log | Every organize, store, delete, zone change and recovery, saved in SQLite. |
| System calls tab | Every system call the program makes, with arguments and result. |
| Evaluation tab | Compares ZoneFS with first-fit and best-fit allocation. |
| Background running | Closing the window can keep watching; an option starts ZoneFS hidden at Windows log-in. |

## How the file system works

- **Disk image:** 256 MB, 65,536 blocks of 4 KB.
- **Layout:** superblock (block 0), zone table (1), inode table (2–33, 1,024 inodes), free-block bitmap (34–35), journal (36–51), data region (52–65,535).
- **Zones:** 5 zones, one per file type. Each starts with 7,857 blocks; the rest is unassigned space any zone can grow into.
- **Allocation rules:** zone by type · contiguous blocks · compaction after every delete · full zones grow (shifting neighbours if needed) · exact-size resize · files that grow stay in place or move to the end of the zone · a file never crosses zones.
- **Crash safety:** every block move is written to a write-ahead journal first; an unfinished journal is rolled back or forward at the next start.

## Requirements

- Windows 10 or later
- Python 3 (with Tkinter, included in the standard Windows installer)
- The libraries in `requirements.txt` (installed in step 1 below)

## Installation and running

```bash
# 1. Install the libraries once
pip install -r requirements.txt

# 2. Start the app (either way)
python main.py
# or double-click ZoneFS.bat
```

Then:

1. Add one or more folder pairs on the **Dashboard**.
2. Press **Start watching**.
3. Drop files into a watch folder. They are sorted and stored automatically.
4. *(Optional)* Tick **Start with Windows** to keep watching after every log-in.

## Tests and evaluation

```bash
# Run all 55 automated tests
python -m unittest discover -s tests

# Run the ZoneFS vs first-fit vs best-fit comparison
python main.py evaluate
```

## Results at a glance

Same workload (1,500 operations, 64 MB disk kept 60–82% full, mean of 3 runs):

| Metric | ZoneFS | First-fit | Best-fit |
|---|---|---|---|
| Failed allocations caused by fragmentation | **0** | 11.7 | 7.7 |
| Free holes on the disk | **4.7** | 25.3 | 23.9 |
| Blocks of data moved | 1,585,420 | **28,822** | 34,548 |
| Time (s) | 9.96 | **1.32** | 1.81 |

ZoneFS never fails because of fragmentation, at the cost of copying much more data.

## Operating-system concepts demonstrated

Kernel · system calls · file descriptors · processes · inter-process communication · threads · locks · race conditions · deadlock avoidance · producer–consumer queues · file-system structure · contiguous allocation · free-space management · fragmentation and compaction · dynamic partitioning · journaling and crash recovery · buffer cache (LRU) · event-driven I/O.

## Known limits

- User-mode program on top of Windows; it is not its own kernel.
- The organized folders hold the real files; ZoneFS stores copies.
- `fsync` runs only when a disk image is created or closed, so a sudden power cut is not fully covered.
- A file edited in place keeps its old ZoneFS copy until it is deleted and stored again.
- Files are read into memory whole, so a file must fit in RAM and in the disk image.
- Not done: mounting ZoneFS as a drive letter (WinFsp).

## Notes

- Only one ZoneFS process can run at a time (it holds local port `47391`). Launching it again just brings the existing window back.
- Full details, diagrams and the list of challenges we solved are in `ZoneFS_Project_Report.docx`.


## Authors

- Muhammad Raihanul Alam
- ID:2413950642

Course: CSE323-Operating System
