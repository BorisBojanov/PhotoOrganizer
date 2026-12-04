"""
organizer.py
copy files into year/month folders
"""

# TODO: copied and woud_copy are currenly empty, need to fix that

import os
from pathlib import Path
from pillow_heif import register_heif_opener

import logging
import shutil
import unicodedata
from pathlib import Path
from config import MONTH_NAMES, UNKNOWN_DATE_FOLDER
from duplicates import hash_file
from filekind import corrected_name
from models import FileRecord
from progress import Progress
from datetime import datetime

def build_destination(record: FileRecord, destination_root: Path,
                     fix_extensions: bool = False) -> Path:
    """
    Build the destination path based on the record's date and the destination root.

    With fix_extensions, a file whose name contradicts its content is copied
    under the extension its bytes call for -- a QuickTime video named
    IMG_8013.JPG lands as IMG_8013.MOV, so it opens in a player instead of
    failing in an image viewer. The source file is never touched.
    """
    base_name = record.path.name
    if fix_extensions:
        base_name = corrected_name(record) or base_name

    if record.date_taken is None:
        folder = destination_root / UNKNOWN_DATE_FOLDER
        new_name = base_name
    else:
        dateTaken = record.date_taken
        folder = destination_root / str(dateTaken.year) / MONTH_NAMES[dateTaken.month]
        prefex = dateTaken.strftime("%Y-%m-%d_%H-%M-%S")
        new_name = f"{prefex}_{base_name}"
    return folder / new_name

def collision_key(name: str) -> str:
    """
    Normalize a filename for collision checks: case-folded and unicode-
    normalized, so Photo.JPG / photo.jpg (and café.jpg in NFC vs NFD) count
    as the same name on every filesystem — macOS and Linux runs behave
    identically, and the output tree stays safe to move anywhere.
    """
    return unicodedata.normalize("NFC", name).casefold()


# Two seconds of slack on the timestamp comparison: FAT and exFAT only store
# mtime to the nearest two seconds, so an exact match cannot be required of a
# destination drive that might be formatted either way.
RESUME_MTIME_SLACK = 2


def same_file(source: Path, target: Path, verify_hash: bool = False) -> bool:
    """
    True if `target` already holds a copy of `source`.

    shutil.copy2 carries size and mtime across, so a match on both means the
    file sitting there is this very copy, put there by an earlier run. A copy
    that was interrupted part-written has a different size, so it fails the
    test and gets recopied under a counter instead of being trusted.

    `verify_hash` reads both files in full instead. Exact, and the price is
    reading the whole destination tree.
    """
    try:
        s = source.stat()
        t = target.stat()
    except OSError:
        return False

    if s.st_size != t.st_size:
        return False

    if verify_hash:
        try:
            return hash_file(source) == hash_file(target)
        except OSError:
            return False

    return abs(s.st_mtime - t.st_mtime) <= RESUME_MTIME_SLACK


class TargetRegistry:
    """
    Picks the destination name for every file a run copies, and recognizes the
    files an interrupted run already copied.

    Two different things can be holding a name, and they need opposite
    answers:

    - A name *this run* has already used is a real collision — two different
      source files both want it — so the newcomer gets a _1, _2, ... counter
      and nothing is ever overwritten.
    - A name that was *already on disk* when the run started may well be this
      very file, copied before the interruption. Treating that as a collision
      is what made the aborted 2026-08-05 run unresumable: a second attempt
      would have put a _1 copy beside all 22,411 files it had finished. So the
      file on disk is compared against the source, and a match means this one
      is done.

    Works the same in dry-run mode: nothing has to be written for the registry
    to keep two sources from claiming one name.
    """

    def __init__(self, verify_hash: bool = False):
        self.verify_hash = verify_hash
        self._on_disk: dict[Path, set[str]] = {}
        self._claimed: dict[Path, set[str]] = {}

    def _sets(self, folder: Path) -> tuple[set[str], set[str]]:
        """Names on disk in `folder` before this run, and names it has taken."""
        if folder not in self._on_disk:
            self._on_disk[folder] = (
                {collision_key(p.name) for p in folder.iterdir()}
                if folder.exists() else set()
            )
            self._claimed[folder] = set()
        return self._on_disk[folder], self._claimed[folder]

    def resolve(self, target: Path, source: Path) -> tuple[Path, bool]:
        """Return (final_target, already_present) for copying `source`."""
        on_disk, claimed = self._sets(target.parent)

        stepped_over = []
        candidate = target
        counter = 1
        while True:
            key = collision_key(candidate.name)
            if key not in claimed:
                if key not in on_disk:
                    if stepped_over:
                        # Something was already sitting where this file wanted
                        # to go, and it is not this file. Usually a new source
                        # file colliding with an older run's output -- but it
                        # is also what a part-written file from an interrupted
                        # copy looks like, so say so rather than leaving a
                        # possibly truncated file in the tree unmentioned.
                        logging.info(
                            f"{', '.join(stepped_over)} already taken by a "
                            f"different file; copying {source.name} as "
                            f"{candidate.name}"
                        )
                    claimed.add(key)
                    return candidate, False
                if same_file(source, candidate, self.verify_hash):
                    claimed.add(key)
                    return candidate, True
                stepped_over.append(candidate.name)
            candidate = target.with_name(f"{target.stem}_{counter}{target.suffix}")
            counter += 1

def is_copyable(r: FileRecord) -> bool:
    """A file gets copied if it exists, is healthy, and isn't a duplicate."""
    return (
        r.exists
        and not r.is_duplicate
        and not r.is_corrupted
        and r.size_bytes > 0
    )


def date_sort_key(r: FileRecord):
    """Sort dated files chronologically; undated files go last."""
    return (r.date_taken is None, r.date_taken or datetime.min)


def sidecar_destination(sidecar_path: Path, media_source: Path, media_target: Path,
                        marker: str = "") -> Path:
    """
    Name a sidecar's destination so it re-pairs with the media file, keeping
    the convention the sidecar used at the source: appended names
    (IMG_1234.JPG.xmp → IMG_1234.JPG.xmp tail kept) vs replaced-extension
    names (IMG_1234.xmp → media extension swapped for the sidecar's).
    """
    if sidecar_path.name.startswith(media_source.name):
        tail = sidecar_path.name[len(media_source.name):]
        target_name = media_target.name + marker + tail
    else:
        target_name = media_target.stem + marker + sidecar_path.suffix
    return media_target.with_name(target_name)


def copy_sidecar(sidecar_path: Path, media_source: Path, media_target: Path,
                 registry: "TargetRegistry", marker: str = "",
                 dry_run: bool = False) -> tuple[Path, bool]:
    """
    Copy a sidecar next to its media file's destination.

    Returns (target, already_present). A run can be interrupted between a
    media file and its sidecar, so the two are resolved independently: a
    resumed run may well copy a sidecar next to a media file it skips.
    """
    sidecar_target, already_present = registry.resolve(
        sidecar_destination(sidecar_path, media_source, media_target, marker),
        sidecar_path,
    )
    if not already_present and not dry_run:
        shutil.copy2(sidecar_path, sidecar_target)
    return sidecar_target, already_present


def organize(records: list[FileRecord], destination_root: Path,
             dry_run: bool = False, verify_resume: bool = False,
             fix_extensions: bool = False):
    """
    Organize files based on their date taken.

    Safe to point at a destination an interrupted run left behind: files that
    are already in place are recognized and skipped, so a run that dies 94% of
    the way through costs the remaining 6% instead of the whole tree.
    """
    copied = 0
    already = 0
    would_copy = 0
    sidecars = 0
    sidecars_present = 0
    renamed = 0

    to_copy = sorted(filter(is_copyable, records), key=date_sort_key)

    skipped_dup = sum(1 for r in records if r.is_duplicate)
    skipped_bad = sum(1 for r in records
        if not r.exists or r.is_corrupted or r.size_bytes == 0
    )

    registry = TargetRegistry(verify_hash=verify_resume)

    if destination_root.exists() and any(destination_root.iterdir()):
        how = ("comparing file contents" if verify_resume
               else "comparing size and timestamp")
        logging.info(
            f"Destination is not empty: anything an earlier run already "
            f"copied there will be recognized and skipped ({how})"
        )

    # This phase's own denominator: only the files that actually get copied.
    # `records` includes duplicates and corrupted files that are skipped here,
    # so counting them would park the ETA short of 100%.
    logging.info(f"Organizing {len(to_copy)} files...")
    progress = Progress("Organizing", len(to_copy),
                        total_bytes=sum(r.size_bytes for r in to_copy))

    for record in to_copy:
        try:
            target_path = build_destination(record, destination_root,
                                            fix_extensions)
            if target_path.suffix.lower() != record.path.suffix.lower():
                renamed += 1
                logging.info(
                    f"Correcting extension: {record.path.name} holds "
                    f"{record.detected_format}, copying as {target_path.name}"
                )
            final_target, already_present = registry.resolve(target_path,
                                                             record.path)
            record.destination = final_target      # where it is, or will be
            record.already_present = already_present

            if already_present:
                already += 1
                logging.debug(f"Already in place, skipping {final_target}")
            elif dry_run:
                would_copy += 1
                logging.info(f"DRY RUN: Would copy {record.path} to {final_target}")
            else:
                final_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(record.path, final_target) # copy2 preserves timestamps
                record.was_copied = True  # Mark the record as copied
                copied += 1
                logging.info(f"Copied {record.path} to {final_target}")

            # Deliberately outside the branch above: a run can be interrupted
            # between a media file and its sidecar, so a file that is already
            # in place can still be missing the sidecar that belongs beside it.
            if record.sidecar_path:
                sidecar_target, sidecar_present = copy_sidecar(
                    record.sidecar_path, record.path, final_target,
                    registry, dry_run=dry_run,
                )
                if sidecar_present:
                    sidecars_present += 1
                    logging.debug(f"Sidecar already in place: {sidecar_target}")
                else:
                    sidecars += 1
                    verb = ("DRY RUN: Would copy sidecar" if dry_run
                            else "Copied sidecar")
                    logging.info(
                        f"{verb} {record.sidecar_path} to {sidecar_target}")
        finally:
            # finally: a failure on one file must not freeze the ETA
            progress.advance(record.size_bytes)

    progress.finish()

    # Duplicates aren't copied, but their sidecars may hold context the kept
    # copy's sidecar doesn't (e.g. a different Takeout album), so park them
    # next to the kept copy with a .dupN marker. The N follows scan order,
    # which is stable for an unchanged source tree, so a resumed run lands on
    # the same names; if it ever does not, same_file() sees a different file
    # under the name and the newcomer takes a counter rather than clobbering.
    dest_by_source = {r.path: r.destination for r in to_copy if r.destination}
    dup_sidecar_counts = {}
    dup_sidecars = 0
    dup_sidecars_present = 0
    for record in records:
        if not (record.is_duplicate and record.sidecar_path and record.duplicate_of):
            continue
        kept_destination = dest_by_source.get(record.duplicate_of)
        if kept_destination is None:
            continue
        n = dup_sidecar_counts.get(record.duplicate_of, 0) + 1
        dup_sidecar_counts[record.duplicate_of] = n

        sidecar_target, sidecar_present = copy_sidecar(
            record.sidecar_path, record.path, kept_destination,
            registry, marker=f".dup{n}", dry_run=dry_run,
        )
        if sidecar_present:
            dup_sidecars_present += 1
            logging.debug(f"Duplicate's sidecar already in place: {sidecar_target}")
            continue

        dup_sidecars += 1
        if dry_run:
            logging.info(
                f"DRY RUN: Would copy duplicate's sidecar {record.sidecar_path} "
                f"to {sidecar_target}"
            )
        else:
            logging.info(
                f"Copied duplicate's sidecar {record.sidecar_path} to {sidecar_target}"
            )

    if dry_run:
        logging.info(
            f"Organize complete (DRY RUN). Would copy: {would_copy}, "
            f"sidecars: {sidecars}, "
            f"skipped duplicates: {skipped_dup}, skipped problematic: {skipped_bad}, "
            f"duplicate sidecars preserved: {dup_sidecars}"
        )
    else:
        logging.info(
            f"Organize complete. Copied: {copied}, "
            f"sidecars: {sidecars}, "
            f"skipped duplicates: {skipped_dup}, skipped problematic: {skipped_bad}, "
            f"duplicate sidecars preserved: {dup_sidecars}"
        )

    if renamed:
        verb = "would be copied" if dry_run else "were copied"
        logging.info(
            f"Extensions corrected: {renamed} files {verb} under the "
            f"extension their content calls for (sources untouched)"
        )

    # Only worth a line when there was something to resume.
    resumed_sidecars = sidecars_present + dup_sidecars_present
    if already or resumed_sidecars:
        logging.info(
            f"Resumed: {already} files and {resumed_sidecars} sidecars were "
            f"already in place and were left untouched"
        )
