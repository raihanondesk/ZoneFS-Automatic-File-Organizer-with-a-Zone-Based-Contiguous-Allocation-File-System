"""Drop a batch of sample files into the inbox, to watch the organizer work.

    python make_demo_files.py            # 40 files into workspace/Inbox
    python make_demo_files.py 100 D:/x   # 100 files into another folder
"""
import random
import sys
from pathlib import Path

SAMPLES = {
    ".jpg": (30, 900), ".png": (10, 400),          # sizes in KB (min, max)
    ".pdf": (20, 600), ".docx": (10, 200), ".txt": (1, 20),
    ".mp4": (800, 6000), ".mkv": (1000, 5000),
    ".mp3": (300, 2500), ".wav": (500, 3000),
    ".zip": (50, 1500), ".exe": (100, 2000),
}
WORDS = ["holiday", "report", "invoice", "lecture", "song", "trailer", "scan", "notes",
         "budget", "podcast", "photo", "draft", "backup", "setup", "family", "project"]


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    inbox = Path(sys.argv[2]) if len(sys.argv) > 2 else \
        Path(__file__).resolve().parent / "workspace" / "Inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    rng = random.Random()
    for i in range(count):
        ext = rng.choice(list(SAMPLES))
        lo, hi = SAMPLES[ext]
        name = f"{rng.choice(WORDS)}_{rng.randint(1, 999)}{ext}"
        (inbox / name).write_bytes(rng.randbytes(rng.randint(lo, hi) * 1024))
    print(f"Wrote {count} sample files to {inbox}")


if __name__ == "__main__":
    main()
