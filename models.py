from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime
from typing import Optional


@dataclass
class FileRecord:
    path: Path
    exists: bool = False
    size_bytes: int = 0

    # Identity on disk, filled in by the scanner out of the stat() it
    # already does. Two uses: ordering reads by physical layout, and
    # keying the on-disk cache so a file is recognized after a move and
    # not trusted after an edit.
    st_dev: int = 0
    st_ino: int = 0
    mtime_ns: int = 0

    # Medadata
    date_taken: Optional[datetime] = None
    data_source: str = ""
    camera_make: str = ""
    camera_model: str = ""
    gps_lat: Optional[float] = None
    gps_lon: Optional[float] = None
    # gps_alt: Optional[float] = None # Not all have this
    has_sidecar: bool = False           # 20200705_222324_033.jpg.supplemental-met.json
    sidecar_path: Optional[Path] = None # If there is a sidecar file, this is its path. We can use it to read metadata if needed.

    # What the file's leading bytes say it is, regardless of its name
    detected_kind: str = ""      # "image" | "video" | "unknown" | "unreadable"
    detected_format: str = ""    # e.g. "JPEG", "ISO-BMFF/qt", "HEIF/heic"
    extension_mismatch: bool = False

    # Integrity
    is_corrupted: bool = False
    corrupted_reason: str = ""

    # Douplicate detection
    file_hash: str = ""
    is_duplicate: bool = False
    duplicate_of: Optional[Path] = None # Path of the file that we are keeping

    # Output
    destination: Optional[Path] = None
    was_copied: bool = False
    already_present: bool = False  # an earlier run had already copied it there

    # Reused from the cache rather than read off the disk this run.
    # Reported at the end so a short run is never mistaken for a fast one.
    examined_from_cache: bool = False
    hash_from_cache: bool = False

    # Errors encountered during processing
    errors: list = field(default_factory=list)
    