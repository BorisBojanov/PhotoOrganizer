"""
examine.py
One pass over the library that both reads dates and checks integrity.

These used to be two phases, each walking every file in directory order:
metadata opened all 60,000 files, then integrity opened all 60,000
again. Two full traversals of a 200+ GB tree, with the second one far
enough behind the first that nothing was still in the page cache.

Fusing them is worth more than it looks:

  * A video is probed once instead of twice. The date read and the
    integrity check wanted different ffprobe fields off the same header;
    now one process spawn and one header read answers both.
  * An image's two Pillow opens happen microseconds apart instead of
    hours apart, so the second one is served from RAM. Pillow needs a
    fresh handle after verify(), which is why the opens can't be merged
    outright — but they can be made adjacent.
  * Files are read in physical order rather than tree order, which is
    the change that actually addresses the drive stalling.
  * One file equals one cache row written. A run killed by a wedge
    leaves behind complete knowledge of every file it finished, instead
    of a complete metadata phase and no integrity results.
"""

import logging
from concurrent.futures import ThreadPoolExecutor

import ffprobe as ffprobe_runner
from filekind import detect
from integrity import check_image, check_video, log_integrity_summary
from iopolicy import POLICY, io_order
from metadata import apply_date_fallbacks, read_primary_metadata
from models import FileRecord
from progress import Progress


def examine_one(record: FileRecord, deep_verify: bool = False) -> None:
    """Read one file's date and check its integrity, opening it once per need."""
    if detect(record) == "video":
        # The one call both halves need. Sharing it is the point of this
        # function existing.
        probe = ffprobe_runner.probe(record.path)
        read_primary_metadata(record, probe=probe)
        check_video(record, probe=probe)
    else:
        read_primary_metadata(record)
        check_image(record, deep=deep_verify)


def examine(records: list[FileRecord], deep_verify: bool = False,
            cache=None) -> int:
    """
    Fill in metadata and integrity for every file that needs it, then
    report. Returns the number of corrupted files.

    Records the cache already answered for are skipped entirely — no
    open, no probe, no decode. They still go through the date fallbacks,
    which cost no reads of the media and are what locates each file's
    sidecar for the organizer.
    """
    present = [r for r in records if r.exists and r.size_bytes > 0]
    todo = io_order([r for r in present if not r.examined_from_cache])

    mode = "deep (full pixel decode)" if deep_verify else "fast (structure only)"
    skipped = len(present) - len(todo)
    logging.info(
        f"Examining {len(todo)} files — metadata + integrity, {mode}, "
        f"{POLICY.workers} workers, inode order"
        + (f" ({skipped} answered from cache)" if skipped else "")
    )

    progress = Progress("Examine", len(todo),
                        total_bytes=sum(r.size_bytes for r in todo))

    def _one(record: FileRecord) -> None:
        try:
            examine_one(record, deep_verify=deep_verify)
            if record.is_corrupted:
                logging.warning(
                    f"Corrupted: {record.path} — {record.corrupted_reason}")
            if cache is not None:
                # Written now, not at the end of the phase: the drive
                # this runs on has wedged mid-pass before.
                cache.record_examination(record, deep=deep_verify)
        finally:
            # finally: a crash in one file must not freeze the ETA
            progress.advance(record.size_bytes)
            POLICY.pace()

    if todo:
        with ThreadPoolExecutor(max_workers=POLICY.workers) as pool:
            list(pool.map(_one, todo))
    progress.finish()

    # The cheap sources run for every file, cached or not: a sidecar that
    # appeared since the last run has to be found, and the organizer
    # needs sidecar_path to carry the JSON across.
    for record in present:
        apply_date_fallbacks(record)

    return log_integrity_summary(records)
