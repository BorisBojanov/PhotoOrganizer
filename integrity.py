"""
detect corrupted files

A file can exist, be readable, have a plausible size, even have EXIF —
and still be un-decodable garbage past the header (classic partial-copy
damage). The only true test is decoding the actual pixel data.

This module holds the per-file checks. The loop that runs them over a
library lives in examine.py, interleaved with the metadata read so each
file is touched once per pass instead of once per phase.
"""

import collections
import logging

from PIL import Image
from pillow_heif import register_heif_opener

import ffprobe as ffprobe_runner
from models import FileRecord

# Content routing can send a HEIF-content file that is named .jpg to the
# image check, so the HEIF opener has to be registered here too rather
# than relying on metadata.py having been imported first.
register_heif_opener()


def check_image(record: FileRecord, deep: bool = False) -> None:
    try:
        with Image.open(record.path) as img:
            img.verify()          # cheap structural check
        if deep:
            # verify() invalidates the object — must reopen to decode pixels
            with Image.open(record.path) as img:
                img.load()        # full decode; catches truncated files
    except Exception as e:
        record.is_corrupted = True
        record.corrupted_reason = str(e)


def check_video(record: FileRecord,
                probe: "ffprobe_runner.ProbeResult | None" = None) -> None:
    """
    If ffprobe can't parse the stream structure, the file is damaged.

    `probe` is a result the caller already has — the examine phase reads
    the date and checks integrity off one ffprobe run. None runs it here.
    """
    if probe is None:
        probe = ffprobe_runner.probe(record.path)

    if not probe.ran:
        # Nothing here is evidence about the file, so none of it sets
        # is_corrupted: a missing binary or a stalling disk would
        # otherwise condemn healthy video.
        if probe.failure == "missing":
            record.errors.append("ffprobe not found — video integrity not checked")
        elif probe.failure == "timeout":
            record.errors.append(
                f"ffprobe timed out after {ffprobe_runner.FFPROBE_TIMEOUT_S}s "
                f"— integrity not checked")
        else:
            record.errors.append(f"ffprobe failed to run: {probe.failure}")
        return

    if probe.returncode != 0:
        record.is_corrupted = True
        record.corrupted_reason = probe.stderr[:200] or "ffprobe failed"
    elif probe.stderr:
        # warnings on stderr with exit code 0 are not corruption
        record.errors.append(f"ffprobe warning: {probe.stderr[:200]}")


def log_integrity_summary(records: list[FileRecord]) -> int:
    """Report the corruption and extension findings over a whole library."""
    corrupted = sum(1 for r in records if r.is_corrupted)
    logging.info(f"Integrity check complete. {corrupted} corrupted files.")

    mismatched = [r for r in records if r.extension_mismatch]
    if mismatched:
        kinds = collections.Counter(
            f"{r.path.suffix.lower()} holding {r.detected_format}"
            for r in mismatched)
        logging.warning(
            f"{len(mismatched)} files are named as one type but hold another "
            f"— routed by content, not by name:")
        for label, count in kinds.most_common(10):
            logging.warning(f"  {count:>5}x  {label}")
    return corrupted
