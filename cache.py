"""
cache.py
Remember what reading a file told us, so a second run doesn't read it again.

This is the answer to a specific and expensive fact: the last full dry
run hashed 37,547 files — 152.5 GB — end to end, and the drive holding
them wedged four times that day. Every restart re-read all 152.5 GB to
learn exactly what the previous attempt had already learned. On a
DRAM-less NVMe with no host memory buffer, that re-read is also the
workload most likely to wedge it again.

What is cached is everything that depends only on a file's bytes: what
the header says it is, the date read out of it, whether it decodes, and
its hash. What is not cached is anything about this run's destination —
where a file should land and whether it is a duplicate are decided fresh
each time, because they depend on the other files in the run.

A row is trusted only while size and mtime match what the scanner just
saw, which is the usual contract for a content cache: edit a file and
its row is ignored. The key is (device, inode) where the filesystem
gives one, so a file that was merely moved or renamed is still
recognized and not re-read.

Rows are written as the phases finish files, with a commit every few
hundred, rather than at the end — a run that dies to a wedged drive must
keep what it had already paid for. That is the whole point.
"""

import logging
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from config import HASH_ALGORITHM
from models import FileRecord

SCHEMA_VERSION = 1

# Commit every COMMIT_EVERY rows, and in any case every COMMIT_SECONDS.
# The count keeps a fast phase from fsyncing once per file. The interval
# matters because the count alone is not enough: a phase grinding
# through 4 GB videos writes a row a minute, so a handful of finished
# files could sit in an uncommitted transaction for an hour and be
# erased by exactly the crash this cache exists to survive. The interval
# is enforced by a background thread rather than checked on the next
# write, because "the next write" may be the thing that never comes.
COMMIT_EVERY = 200
COMMIT_SECONDS = 5.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    key              TEXT PRIMARY KEY,
    path             TEXT,
    size             INTEGER NOT NULL,
    mtime_ns         INTEGER NOT NULL,
    examined         INTEGER NOT NULL DEFAULT 0,
    deep             INTEGER NOT NULL DEFAULT 0,
    detected_kind    TEXT,
    detected_format  TEXT,
    extension_mismatch INTEGER,
    date_taken       TEXT,
    data_source      TEXT,
    camera_make      TEXT,
    camera_model     TEXT,
    gps_lat          REAL,
    gps_lon          REAL,
    is_corrupted     INTEGER,
    corrupted_reason TEXT,
    file_hash        TEXT,
    hash_algorithm   TEXT,
    updated          TEXT
);
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT);
"""


def cache_key(record: FileRecord) -> str:
    """
    Identity of the bytes, not of the name.

    (device, inode) survives a rename or a move within a filesystem, so
    reorganizing a source tree does not throw the cache away. Some
    filesystems report inode 0 — FAT through some Windows APIs, a few
    network mounts — and there the path is the only handle we have.
    """
    if record.st_ino:
        return f"i:{record.st_dev}:{record.st_ino}"
    return f"p:{record.path}"


class NullCache:
    """The no-cache case, so callers never branch on whether there is one."""

    enabled = False

    def hydrate(self, records: list[FileRecord], deep_verify: bool = False) -> tuple[int, int]:
        return (0, 0)

    def record_examination(self, record: FileRecord, deep: bool = False) -> None:
        pass

    def record_hash(self, record: FileRecord) -> None:
        pass

    def close(self) -> None:
        pass


class Cache:
    """
    One SQLite file, one connection, one lock.

    Worker threads all write through the same connection: SQLite is
    happy with that as long as the calls are serialized, and the writes
    are microseconds of work next to the reads they are recording. A
    connection per thread would mean a lock-contention problem on the
    database file instead, which is worse.
    """

    enabled = True

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        # WAL keeps a reader from blocking the writers, and NORMAL means
        # we are not fsyncing once per file — losing the last few rows to
        # a crash costs a re-read of a few files, not of the library.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            "INSERT OR REPLACE INTO meta (name, value) VALUES ('schema', ?)",
            (str(SCHEMA_VERSION),))
        self._conn.commit()
        self._pending = 0

        self._stopped = threading.Event()
        self._flusher = threading.Thread(target=self._flush_loop,
                                         name="cache-flush", daemon=True)
        self._flusher.start()

    # ── reading ──────────────────────────────────────────────────────────

    def hydrate(self, records: list[FileRecord],
                deep_verify: bool = False) -> tuple[int, int]:
        """
        Fill in from the cache everything that is still valid, and
        return (files that need no examination, hashes reused).

        One query for the whole table rather than a lookup per file: at
        library scale this is a few MB of rows and one disk touch, where
        36,000 point queries would be 36,000.
        """
        with self._lock:
            rows = self._conn.execute("SELECT * FROM files").fetchall()
            columns = [c[0] for c in self._conn.execute(
                "SELECT * FROM files LIMIT 0").description]
        by_key = {row[0]: dict(zip(columns, row)) for row in rows}
        if not by_key:
            return (0, 0)

        examined = hashes = 0
        for record in records:
            if not record.exists or record.size_bytes == 0:
                continue
            row = by_key.get(cache_key(record))
            if row is None:
                continue
            # The file must be the one the row describes. Size and mtime
            # are what every content cache uses, and what shutil.copy2
            # preserves, so a copied-in file is recognized too.
            if row["size"] != record.size_bytes or row["mtime_ns"] != record.mtime_ns:
                continue

            if row["examined"] and (row["deep"] or not deep_verify):
                _apply_examination(record, row)
                record.examined_from_cache = True
                examined += 1

            if row["file_hash"] and row["hash_algorithm"] == HASH_ALGORITHM:
                record.file_hash = row["file_hash"]
                record.hash_from_cache = True
                hashes += 1

        return (examined, hashes)

    # ── writing ──────────────────────────────────────────────────────────

    def record_examination(self, record: FileRecord, deep: bool = False) -> None:
        """Store what opening this file taught us. Called per finished file."""
        self._write(record, examined=1, deep=1 if deep else 0)

    def record_hash(self, record: FileRecord) -> None:
        """Store this file's hash, keeping any examination already stored."""
        if not record.file_hash:
            return
        # 0, not NULL: on a first insert these columns are NOT NULL, and
        # on an update MAX() keeps whatever the examine phase already
        # stored, so 0 means "this call has nothing to say about it".
        self._write(record, examined=0, deep=0)

    def _write(self, record: FileRecord, examined: int,
               deep: int) -> None:
        key = cache_key(record)
        date = record.date_taken.isoformat() if record.date_taken else None
        with self._lock:
            # COALESCE on the excluded row keeps the other phase's
            # columns: hashing must not blank out the examination, and
            # examining must not blank out a hash.
            self._conn.execute(
                """
                INSERT INTO files (
                    key, path, size, mtime_ns, examined, deep,
                    detected_kind, detected_format, extension_mismatch,
                    date_taken, data_source, camera_make, camera_model,
                    gps_lat, gps_lon, is_corrupted, corrupted_reason,
                    file_hash, hash_algorithm, updated
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET
                    path = excluded.path,
                    size = excluded.size,
                    mtime_ns = excluded.mtime_ns,
                    examined = MAX(files.examined, excluded.examined),
                    deep = MAX(files.deep, excluded.deep),
                    detected_kind = COALESCE(excluded.detected_kind, files.detected_kind),
                    detected_format = COALESCE(excluded.detected_format, files.detected_format),
                    extension_mismatch = COALESCE(excluded.extension_mismatch, files.extension_mismatch),
                    date_taken = COALESCE(excluded.date_taken, files.date_taken),
                    data_source = COALESCE(excluded.data_source, files.data_source),
                    camera_make = COALESCE(excluded.camera_make, files.camera_make),
                    camera_model = COALESCE(excluded.camera_model, files.camera_model),
                    gps_lat = COALESCE(excluded.gps_lat, files.gps_lat),
                    gps_lon = COALESCE(excluded.gps_lon, files.gps_lon),
                    is_corrupted = COALESCE(excluded.is_corrupted, files.is_corrupted),
                    corrupted_reason = COALESCE(excluded.corrupted_reason, files.corrupted_reason),
                    file_hash = COALESCE(excluded.file_hash, files.file_hash),
                    hash_algorithm = COALESCE(excluded.hash_algorithm, files.hash_algorithm),
                    updated = excluded.updated
                """,
                (
                    key, str(record.path), record.size_bytes, record.mtime_ns,
                    examined, deep,
                    record.detected_kind or None,
                    record.detected_format or None,
                    1 if record.extension_mismatch else 0,
                    date,
                    record.data_source or None,
                    record.camera_make or None,
                    record.camera_model or None,
                    record.gps_lat, record.gps_lon,
                    1 if record.is_corrupted else 0,
                    record.corrupted_reason or None,
                    record.file_hash or None,
                    HASH_ALGORITHM if record.file_hash else None,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            self._pending += 1
            if self._pending >= COMMIT_EVERY:
                self._conn.commit()
                self._pending = 0

    def _flush_loop(self) -> None:
        """Commit whatever is pending, every COMMIT_SECONDS, forever."""
        while not self._stopped.wait(COMMIT_SECONDS):
            with self._lock:
                if not self._pending:
                    continue
                try:
                    self._conn.commit()
                    self._pending = 0
                except sqlite3.Error as e:
                    # Keep the run going: a cache that cannot be written
                    # costs re-reads, not results.
                    logging.warning(f"Cache commit failed: {e}")

    def close(self) -> None:
        self._stopped.set()
        self._flusher.join(timeout=COMMIT_SECONDS + 1)
        with self._lock:
            try:
                self._conn.commit()
                self._conn.close()
            except sqlite3.Error as e:
                logging.warning(f"Cache did not close cleanly: {e}")


def _apply_examination(record: FileRecord, row: dict) -> None:
    """Put a cached row's examination results back onto a record."""
    record.detected_kind = row["detected_kind"] or ""
    record.detected_format = row["detected_format"] or ""
    record.extension_mismatch = bool(row["extension_mismatch"])
    if row["date_taken"]:
        try:
            record.date_taken = datetime.fromisoformat(row["date_taken"])
        except ValueError:
            record.date_taken = None
    record.data_source = row["data_source"] or ""
    record.camera_make = row["camera_make"] or ""
    record.camera_model = row["camera_model"] or ""
    record.gps_lat = row["gps_lat"]
    record.gps_lon = row["gps_lon"]
    record.is_corrupted = bool(row["is_corrupted"])
    record.corrupted_reason = row["corrupted_reason"] or ""


def open_cache(path: Path | None) -> Cache | NullCache:
    """A cache at `path`, or a working no-op if it cannot be opened."""
    if path is None:
        return NullCache()
    try:
        return Cache(path)
    except (sqlite3.Error, OSError) as e:
        # A cache is an optimization. Losing it should cost speed, not
        # the run.
        logging.warning(f"Could not open cache {path} ({e}) — continuing without it")
        return NullCache()
