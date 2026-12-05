"""
main entrypoint, CLI commands

Test command:
python3 main.py --dry-run "/Users/boris/Desktop/TestInput" -d "/Users/boris/Desktop/TestOut"


"""

import argparse
import logging
import os
import shutil
import sys
from pathlib import Path

from config import DEFAULT_CACHE_FILE


def setup_logging(log_file: Path) -> None: # type hint Path, and -> None is A return type hint
    """"Create logs to both the consol and a file"""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Organize photos and videos by date taken."
    )
    parser.add_argument(
        "sources",
        nargs="+",                  # one or more source dirs
        type=Path,
        help="One or more source directories to scan.",
    )
    parser.add_argument(
        "--destination", "-d",
        type=Path,
        required=True,
        help="Destination directory for organized files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate the run without copying any files.",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=Path("photo_organizer.log"),
        help="Path to the log file (default: photo_organizer.log).",
    )
    parser.add_argument(
        "--deep-verify",
        action="store_true",
        help="Fully decode every image's pixel data during the integrity "
             "check. Catches truncation past the header, but is much slower; "
             "the default only validates file structure.",
    )
    parser.add_argument(
        "--no-ffprobe",
        action="store_true",
        help="Do not abort at startup when ffprobe is missing. This only "
             "removes the guard: ffprobe is still used whenever it is "
             "present. If it genuinely is absent, video dates fall back to "
             "sidecar/filename/mtime and video integrity is not checked.",
    )
    parser.add_argument(
        "--resume-verify",
        action="store_true",
        help="When the destination already holds files from an interrupted "
             "run, compare file contents to decide what is already there, "
             "instead of size and timestamp. Exact, but reads the whole "
             "destination tree.",
    )
    parser.add_argument(
        "--fix-extensions",
        action="store_true",
        help="Copy files whose name contradicts their content under the "
             "correct extension (a QuickTime video named IMG_1234.JPG lands "
             "as IMG_1234.MOV). Source files are never renamed. Only applied "
             "when the right extension is one this tool also scans.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Thread count for the examine and hashing phases. Default: "
             f"{min(8, os.cpu_count() or 4)} normally, 1 under --gentle.",
    )
    parser.add_argument(
        "--gentle",
        action="store_true",
        help="Treat the disk as fragile: one reader instead of eight, 4 MB "
             "reads instead of 64 KB, and a short pause every 64 files. For "
             "DRAM-less SSDs (and the Pi 5's NVMe with Host Memory Buffer "
             "disabled), where sustained parallel random reads stall the "
             "controller and hang the machine. Slower, and much less likely "
             "to wedge. Reads are ordered by physical layout either way.",
    )
    parser.add_argument(
        "--cache-file",
        type=Path,
        default=DEFAULT_CACHE_FILE,
        help="Where to remember per-file results (dates, detected type, "
             "integrity, hashes) so an interrupted run does not read the "
             "library again (default: %(default)s).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Do not read or write the cache; read every file from disk.",
    )
    return parser.parse_args()

def validate_args(args: argparse.Namespace) -> bool:
    """Check that sourse directory exists before doing any work."""
    valid:bool = True
    for source in args.sources:
        if (not source.exists()): 
            logging.error(f"Sourse directory does not exist: {source}")
            valid = False
        elif (not source.is_dir()):
            logging.error(f"Sourse is not a directory: {source}")
            valid = False
    return valid
    
def main():
    args = parse_args()
    setup_logging(args.log_file)

    from cache import open_cache
    from iopolicy import configure as configure_io

    logging.info("=== Starting photo organizer ===")
    if args.dry_run:
        logging.info("DRY RUN mode - no files will be copied or modified.")

    if not validate_args(args):
        sys.exit(1)

    else:
        logging.info(f"Sources: {[str(s) for s in args.sources]}")
        logging.info(f"Destination: {args.destination}")

    # Fail fast on a broken setup: without ffprobe every video would silently
    # lose its container date and skip its integrity check.
    if shutil.which("ffprobe") is None and not args.no_ffprobe:
        logging.error(
            "ffprobe not found on PATH. It is required for video dates and "
            "video integrity checks — install ffmpeg (Windows: winget install "
            "Gyan.FFmpeg, then open a NEW terminal). To run without video "
            "checks anyway, pass --no-ffprobe."
        )
        sys.exit(1)

    # How hard this run is allowed to lean on the disk. Set before any
    # phase runs: every phase reads its worker count, chunk size and
    # pacing from here.
    policy = configure_io(args.gentle, args.workers)
    logging.info(
        f"I/O policy: {'gentle' if args.gentle else 'default'} — {policy.describe()}"
    )

    from scanner import scan_sources

    records = scan_sources(args.sources)

    # The cache turns a wedged, restarted run from "read all 152 GB
    # again" into "read what the last attempt did not reach".
    cache = open_cache(None if args.no_cache else args.cache_file)
    if cache.enabled:
        reused_examine, reused_hash = cache.hydrate(records, deep_verify=args.deep_verify)
        if reused_examine or reused_hash:
            logging.info(
                f"Cache {args.cache_file}: reusing {reused_examine} examined "
                f"files and {reused_hash} hashes from earlier runs"
            )
        else:
            logging.info(f"Cache {args.cache_file}: nothing reusable yet")

    try:
        # Metadata and integrity in a single pass: one traversal, one
        # ffprobe per video, reads in physical order.
        from examine import examine

        examine(records, deep_verify=args.deep_verify, cache=cache)

        # Duplicate detection
        from duplicates import find_duplicates, log_duplicate_summary

        duplicate_groups = find_duplicates(records, cache=cache)
        dup_stats = log_duplicate_summary(duplicate_groups)
    finally:
        # Whatever happened, keep what was learned.
        cache.close()

    sources = {}
    for r in records:
        sources[r.data_source] = sources.get(r.data_source, 0) + 1
    logging.debug(f"Data sources: {sources}")

    # organize files based on their date taken
    # organize() has its own Progress: it decides which records are copyable
    # and the copy order, so it is the only place that knows the denominator.
    from organizer import organize

    organize(records, args.destination, args.dry_run,
             verify_resume=args.resume_verify,
             fix_extensions=args.fix_extensions)

    from reporter import write_report, write_duplicates_report

    write_report(records, args.destination, args.dry_run)
    write_duplicates_report(duplicate_groups, args.destination, args.dry_run)

    from progress import format_bytes

    logging.info(
        f"=== Done. {len(records)} files seen, "
        f"{sum(1 for r in records if r.is_corrupted)} corrupted, "
        f"{dup_stats['redundant_files']} duplicates skipped "
        f"({format_bytes(dup_stats['wasted_bytes'])} saved) ==="
    )
    # A run that reused a lot of cache is fast because it read little,
    # not because the disk got quicker. Say so, or the next run's timing
    # looks like a mystery.
    reused = sum(1 for r in records if r.examined_from_cache)
    reused_hashes = sum(1 for r in records if r.hash_from_cache)
    if reused or reused_hashes:
        logging.info(
            f"Reused from cache: {reused} examinations, {reused_hashes} hashes"
        )



if __name__ == "__main__":
    main()