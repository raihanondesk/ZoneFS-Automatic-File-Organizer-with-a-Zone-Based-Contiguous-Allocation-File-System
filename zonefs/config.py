"""Shared settings: block size, file categories and the extension map."""
from pathlib import Path

BLOCK_SIZE = 4096  # bytes per block on the ZoneFS disk image

# Zone order on disk is the same as this tuple.
CATEGORIES = ("Images", "Documents", "Videos", "Audio", "Others")

EXTENSIONS = {
    "Images": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp",
               ".svg", ".heic", ".ico", ".raw"},
    "Documents": {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".xls", ".xlsx",
                  ".csv", ".ppt", ".pptx", ".md", ".epub", ".json", ".xml",
                  ".html", ".htm"},
    "Videos": {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
               ".mpeg", ".mpg", ".3gp"},
    "Audio": {".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a", ".wma", ".opus",
              ".aiff"},
}

# Files that are still being downloaded or are editor lock files.
TEMP_SUFFIXES = {".tmp", ".temp", ".part", ".partial", ".crdownload", ".download"}
SYSTEM_FILES = {"desktop.ini", "thumbs.db", ".ds_store"}


def classify(name: str) -> str:
    """Return the category (zone name) for a file name, by extension."""
    ext = Path(name).suffix.lower()
    for category, extensions in EXTENSIONS.items():
        if ext in extensions:
            return category
    return "Others"


def is_temporary(name: str) -> bool:
    """True for partial downloads, lock files and OS system files."""
    base = Path(name).name
    return (base.startswith(("~", ".~"))
            or Path(base).suffix.lower() in TEMP_SUFFIXES
            or base.lower() in SYSTEM_FILES)
