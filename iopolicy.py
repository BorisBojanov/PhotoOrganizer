"""
iopolicy.py
How hard this run is allowed to lean on the disk.

Written for one specific failure: the Pi 5's DRAM-less NVMe (Kingston NV2)
runs with Host Memory Buffer disabled, so its flash-translation-layer
tables are not cached anywhere. Random reads scattered across a 200+ GB
address range make it fetch mapping metadata from NAND on nearly every
access; under sustained load the controller stalls, NVMe commands time
out, and the box wedges. It wedged four times in one day during a scan.

Three knobs, in descending order of how much they help:

  * Read order. Sorting the files a phase will read by physical location
    (device, inode) turns a directory walk into something close to a
    sequential sweep, which collapses the number of mapping lookups. This
    attacks the cause and costs nothing — the scanner already stat()s
    every file, so the ordering key is free.
  * Queue depth. Eight concurrent readers at 20 MB/s is far harder on a
    cacheless controller than one reader at 160 MB/s. One reader is the
    single most useful pacing change.
  * Pacing. A short sleep every N files gives the controller idle windows
    to do its own housekeeping. Real, but the smallest of the three.

Nothing here makes the drive reliable. It reduces the wedge rate.
"""

import os
import time
from dataclasses import dataclass

from config import HASH_CHUNK_SIZE

# Bigger reads mean fewer commands for the same bytes, which is what a
# cacheless controller cares about. 64 KB was fine on a healthy SSD.
GENTLE_CHUNK_SIZE = 4 * 1024 * 1024
GENTLE_PACE_EVERY = 64        # files
GENTLE_PACE_SECONDS = 0.05

# Eight readers was the old default and is fine on a healthy SSD.
DEFAULT_WORKERS = min(8, os.cpu_count() or 4)


@dataclass
class IOPolicy:
    """
    Mutable singleton, configured once from the CLI and read by every
    phase. Phases import the instance, not a copy, so configure() taking
    effect everywhere does not depend on import order.
    """

    workers: int = DEFAULT_WORKERS   # phases that mix reading with decode/ffprobe
    io_workers: int = DEFAULT_WORKERS  # phases that only read bytes (hashing)
    chunk_size: int = HASH_CHUNK_SIZE
    pace_every: int = 0       # 0 disables pacing
    pace_seconds: float = 0.0

    _seen: int = 0

    def pace(self) -> None:
        """
        Call once per finished file. Sleeps briefly every pace_every
        files, which with several workers means roughly that often in
        total rather than per worker — the point is idle windows for the
        device, not a precise duty cycle.
        """
        if not self.pace_every:
            return
        self._seen += 1
        if self._seen % self.pace_every == 0:
            time.sleep(self.pace_seconds)

    def describe(self) -> str:
        parts = [f"{self.workers} workers",
                 f"{self.io_workers} reader(s) for hashing",
                 f"{self.chunk_size // 1024} KB reads"]
        if self.pace_every:
            parts.append(f"{self.pace_seconds * 1000:.0f}ms pause every "
                         f"{self.pace_every} files")
        else:
            parts.append("no pacing")
        return ", ".join(parts)


POLICY = IOPolicy()


def configure(gentle: bool, workers: int | None) -> IOPolicy:
    """
    Set the global policy. `workers` is whatever the user asked for
    explicitly, or None to let the profile decide — so --gentle alone
    means one reader, and --gentle --workers 4 means the user overrode it
    on purpose.
    """
    if gentle:
        POLICY.workers = workers if workers is not None else 1
        POLICY.io_workers = workers if workers is not None else 1
        POLICY.chunk_size = GENTLE_CHUNK_SIZE
        POLICY.pace_every = GENTLE_PACE_EVERY
        POLICY.pace_seconds = GENTLE_PACE_SECONDS
    else:
        POLICY.workers = workers if workers is not None else DEFAULT_WORKERS
        POLICY.io_workers = POLICY.workers
        POLICY.chunk_size = HASH_CHUNK_SIZE
        POLICY.pace_every = 0
        POLICY.pace_seconds = 0.0
    return POLICY


def io_sort_key(record) -> tuple:
    """
    Order reads by where the bytes physically are, not by where the file
    sits in the directory tree.

    Inode order is a good proxy for extent order on ext4 and on NTFS:
    files written together get neighbouring inodes and neighbouring
    blocks. FIEMAP would be exact, but it is Linux-only, needs a syscall
    per file, and the approximation already removes most of the seeking.

    Records whose inode the scanner could not read (0 on some
    filesystems) fall back to path order, which at least keeps a
    directory's files together.
    """
    if record.st_ino:
        return (0, record.st_dev, record.st_ino, "")
    return (1, 0, 0, str(record.path))


def io_order(records: list) -> list:
    """The same records, in the order they should be read."""
    return sorted(records, key=io_sort_key)
