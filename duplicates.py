
"""
# duplicates.py
hashing & duplicate detection
"""


import hashlib
import logging
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from config import HASH_ALGORITHM
from iopolicy import POLICY, io_order
from models import FileRecord
from progress import Progress, format_bytes

# How much we trust each date source, best first. Used to pick which copy of
# a duplicate set to keep.
# Keep this in step with the fallback chain in metadata.enrich_metadata: a
# source missing from here ranks below every listed one, which would quietly
# make the best-documented copy lose.
DATE_SOURCE_RANK = {
    "exif": 0,
    "video_container": 1,
    "sidecar": 2,
    "filename": 3,       # day and usually time, out of the file's own name
    "folder": 4,         # year or month only, out of an enclosing folder name
    "file_modified": 5,  # often just when a sync tool last touched the file
    "none": 6,           # no plausible date at all
}

# Google Takeout / Windows style copy suffix: "IMG_1234(1).jpg"
COPY_SUFFIX = re.compile(r"\(\d+\)$")


def hash_file(path: Path) -> str:
    """
    Hash a file's content in chunks so a 4 GB video
    never gets loaded into RAM all at once. Raises OSError, which is the
    caller's problem: the organizer wants to know, the hashing phase wants to
    record it on the file's own row.

    The chunk size comes from the I/O policy rather than from a constant:
    the same bytes read in 4 MB pieces instead of 64 KB pieces is a
    sixty-fourth of the commands for a controller to service, which is
    what a drive with no mapping cache is short of. Memory stays bounded
    either way — one chunk at a time, never the file.
    """
    hasher = hashlib.new(HASH_ALGORITHM)
    chunk_size = POLICY.chunk_size
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_hash(record: FileRecord) -> str:
    """Hash one record's file, noting any failure on the record itself."""
    try:
        return hash_file(record.path)
    except OSError as e:
        record.errors.append(f"Hashing failed: {e}")
        return ""


def keeper_rank(record: FileRecord) -> tuple:
    """
    Sort key deciding which copy of an identical set to keep — lower wins.

    Every file in the group is byte-identical, so the pixels are not in
    question; what differs is how much we know *about* each copy. Keep the
    one with the most trustworthy date, a sidecar, and a clean name, so the
    kept file lands in the right month folder instead of under whatever
    date the worst copy happened to carry.
    """
    return (
        DATE_SOURCE_RANK.get(record.data_source, 9),  # best date wins
        not record.has_sidecar,                       # False(0) sorts first
        record.gps_lat is None,                       # geotagged wins
        bool(COPY_SUFFIX.search(record.path.stem)),   # "photo(1).jpg" loses
        len(record.path.parts),                       # shallower path wins
        str(record.path),                             # deterministic tiebreak
    )


def summarize_duplicates(groups: dict[str, list[FileRecord]]) -> dict:
    """Roll duplicate groups up into the numbers worth printing."""
    redundant = [r for group in groups.values() for r in group if r.is_duplicate]
    wasted = sum(r.size_bytes for r in redundant)

    # The groups costing the most space — worth eyeballing before a real run.
    biggest = sorted(
        groups.values(),
        key=lambda g: sum(r.size_bytes for r in g if r.is_duplicate),
        reverse=True,
    )[:5]

    return {
        "groups": len(groups),
        "redundant_files": len(redundant),
        "wasted_bytes": wasted,
        "biggest_groups": biggest,
    }


def log_duplicate_summary(groups: dict[str, list[FileRecord]]) -> dict:
    """Print the duplicate findings as a short, readable block."""
    stats = summarize_duplicates(groups)
    if not stats["groups"]:
        logging.info("Duplicates: none found.")
        return stats

    logging.info(
        f"Duplicates: {stats['groups']} groups, "
        f"{stats['redundant_files']} redundant copies, "
        f"{format_bytes(stats['wasted_bytes'])} not copied"
    )
    for group in stats["biggest_groups"]:
        kept = next((r for r in group if not r.is_duplicate), group[0])
        dup_bytes = sum(r.size_bytes for r in group if r.is_duplicate)
        logging.info(
            f"  {format_bytes(dup_bytes)} saved — {len(group)} copies of "
            f"{kept.path.name} (keeping {kept.path})"
        )
    return stats


def find_duplicates(records: list[FileRecord],
                    cache=None) -> dict[str, list[FileRecord]]:
    """
    Hash all healthy files and group them by hash.
    Returns only the groups that contain 2+ files (actual duplicates).
    Marks all but the first file in each group as duplicates.
    """
    # Optimization: files with different sizes CANNOT be identical.
    # Group by size first, only hash files that share a size with another.
    by_size = defaultdict(list)
    for r in records:
        if r.exists and r.size_bytes > 0 and not r.is_corrupted:
            by_size[r.size_bytes].append(r)

    candidates = [r for group in by_size.values() if len(group) > 1 for r in group]

    # A hash already in hand from a previous run is the whole reason the
    # cache exists: this phase is where the bytes go. On this library it
    # is 152 GB of reading, and the drive it reads from has wedged
    # mid-phase, so a resumed run must not start over.
    to_hash = io_order([r for r in candidates if not r.file_hash])
    cached = len(candidates) - len(to_hash)
    logging.info(
        f"{len(candidates)} files share a size with another — hashing "
        f"{len(to_hash)} of them"
        + (f" ({cached} already hashed in an earlier run)" if cached else "")
    )

    # Hashing reads every byte, so bytes — not file count — are the honest
    # measure of how far along we are.
    progress = Progress("Hashing", len(to_hash),
                        total_bytes=sum(r.size_bytes for r in to_hash))

    def _hash(record: FileRecord) -> None:
        try:
            record.file_hash = compute_hash(record)
            if cache is not None and record.file_hash:
                cache.record_hash(record)
        finally:
            progress.advance(record.size_bytes)
            POLICY.pace()

    if to_hash:
        # One reader is the single most effective pacing change on a
        # cacheless controller: queue depth, not throughput, is what
        # makes it stall. POLICY decides; --gentle sets it to 1.
        with ThreadPoolExecutor(max_workers=POLICY.io_workers) as pool:
            list(pool.map(_hash, to_hash))
    progress.finish()

    by_hash = defaultdict(list)
    for record in candidates:
        if record.file_hash:
            by_hash[record.file_hash].append(record)

    duplicate_groups = {h: group for h, group in by_hash.items() if len(group) > 1}

    for group in duplicate_groups.values():
        # Keep the best-documented copy, mark the rest as duplicates of it.
        group.sort(key=keeper_rank)
        original = group[0]
        for dup in group[1:]:
            dup.is_duplicate = True
            dup.duplicate_of = original.path
            logging.debug(f"Duplicate: {dup.path}  ==  {original.path}")

    logging.info(f"Found {len(duplicate_groups)} duplicate groups")
    return duplicate_groups