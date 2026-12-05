"""
EXIF + video metadata reading

Take a Filerecord object that the scanner created and fill in:
    date_taken, 
    date_source, 
    camera_make, 
    camera_model
    and any other metadata we can get from the file.

It only builds connections to the objects, It never touches the filesystem beyond reading.

EXIF
Not every file has EXIF. Only iPhone photos.
1. EXIF DateTimeOriginal   ← most accurate, when present
2. Video container date    ← for MP4/MOV via ffprobe
3. File's "filename.jpeg.supplemental-met.json" sidecar file    ← if it exists, it may have a "date_taken" field
4. Parse date from filename ← Like "IMG_20230415_..." or "2023-04-15..."
5. File's "Content created" date    ← last resort, least accurate but always present.

First to succeed is set as date_taken, and the source is recorded in date_source.

Video
This part needs the following libraries: Pillow pillow-heif exifread

For videos, ffprobe must be installed at the system level (it's part of ffmpeg):
macOS: brew install ffmpeg
Linux (Raspberry Pi): sudo apt install ffmpeg
Windows: download from ffmpeg.org and add to PATH

"""

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import exifread
from PIL import Image
from PIL import Image, ExifTags
from pillow_heif import register_heif_opener

import ffprobe as ffprobe_runner
from filekind import detect
from models import FileRecord

register_heif_opener() # Register the HEIF opener for Pillow to handle HEIC files

# -- Date plausibility ---------------------------------------------------------

# A container with no real creation time often carries the epoch
# (1970-01-01T00:00:00Z) rather than carrying nothing, and ffprobe reports that
# as a perfectly well-formed date: it is what put 31 videos in "1970/01 January"
# on the 2026-08-05 run. Treat sentinel and nonsense values as "no answer" so
# the rest of the chain (sidecar -> filename -> mtime) still gets its turn.
EARLIEST_PLAUSIBLE_DATE = datetime(1990, 1, 1)

# Slack on the upper bound: a video's creation_time is UTC while datetime.now()
# is local, so a clip shot minutes ago can read as slightly in the future.
FUTURE_TOLERANCE = timedelta(days=2)


def is_plausible_date(value: datetime | None) -> bool:
    """True if value could be a real capture date rather than a sentinel."""
    if value is None:
        return False
    return EARLIEST_PLAUSIBLE_DATE <= value <= datetime.now() + FUTURE_TOLERANCE


def parse_exif_date(date_str: str)-> datetime | None:
    """Parse EXIF date format: 'YYYY:MM:DD HH:MM:SS' """
    try:
        date = datetime.strptime(date_str, "%Y:%m:%d %H:%M:%S")
        return date
    except (ValueError, AttributeError) as e:
        logging.warning(f"Failed to parese EXIF date: {date_str}")
        return None
    

# Date patterns found in filenames, most specific first. Phones and cameras are
# remarkably consistent about this: IMG_20230415_143201, VID_20161126_100726,
# 20200705_222324_037, PXL_20210612_183045123, 2023-04-15_14-32-01.
#
# Every pattern is anchored behind a non-alphanumeric boundary so that a digit
# run inside a hash-style name can never be read as a date. Google Takeout is
# full of names like 0b99b9a1147dfe8edb5c65027ec00ff1.mp4, and a stray "20221211"
# in the middle of one of those would otherwise invent a date out of nothing.
_BOUNDARY = r"(?<![0-9A-Za-z])"
_MS = r"(?:[.,]?\d{1,3})?"   # trailing milliseconds, as Pixel writes them

FILENAME_DATE_PATTERNS = [
    # 2023-04-15_14-32-01 / 2023.04.15 14:32:01 / 2023_04_15-14_32_01
    _BOUNDARY + r"(\d{4})[-_.](\d{2})[-_.](\d{2})[-_.T ](\d{2})[-_.:](\d{2})[-_.:](\d{2})"
    + _MS + r"(?!\d)",
    # 20230415_143201 / 20230415-143201 / 20230415T143201
    _BOUNDARY + r"(\d{4})(\d{2})(\d{2})[-_T](\d{2})(\d{2})(\d{2})" + _MS + r"(?!\d)",
    # 2023-04-15 / 2023_04_15
    _BOUNDARY + r"(\d{4})[-_.](\d{2})[-_.](\d{2})(?!\d)",
    # 20230415
    _BOUNDARY + r"(\d{4})(\d{2})(\d{2})(?!\d)",
]


def parse_date_from_filename(path: Path) -> datetime | None:
    """
    Pull a capture date out of the file's own name.

    A phone stamps the moment of capture into the filename, and that survives
    copying, syncing and re-uploading intact — which is more than can be said
    for mtime. So this outranks both the folder year and the modified time.

    Returns None rather than a guess: a name with no date in it has to fall
    through to the next source. A match that isn't a real date (month 13) or
    isn't plausible (year 1234) is skipped too, and the search continues.
    """
    name = path.stem
    for pattern in FILENAME_DATE_PATTERNS:
        for match in re.finditer(pattern, name):
            try:
                candidate = datetime(*(int(g) for g in match.groups()))
            except ValueError:
                continue  # 2023-13-45 and friends
            if is_plausible_date(candidate):
                return candidate
    return None


def parse_date_from_folder(path: Path) -> datetime | None:
    """
    Look for a year (optionally with month) in parent folder names.
    Handles: 'Photos from 2016', '2021_01', '2016', 'camping 2024'.
    Checks nearest parent first. Returns Jan 1 of that year (or the 1st
    of the month if found) — coarse, but far better than the copy date.

    This is the fallback behind parse_date_from_filename: the file's own name
    gives a day and usually a time, where a folder can only ever narrow things
    down to a year or a month.

    /All_Photos/2021_01/IMG....
    /Google_Photos/Photos from 2026/IMG.....
    /Boris's iPhone/camping 2024/01a08ac12f0ea1b2e6cd51f0762ce467a9931b71c1.jpg

    A year glued to letters, as in 'AlbertaCup2022', is deliberately not
    matched here — too easy to hit a model or event number. That file's own
    name carries V_20220604_144001, which parse_date_from_filename reads
    first anyway.
    """
    for parent in path.parents:
        name = parent.name

        # 'YYYY_MM' or 'YYYY-MM' → year + month
        match = re.fullmatch(r"(\d{4})[_\-](\d{2})", name)
        if match:
            year, month = int(match.group(1)), int(match.group(2))
            if 1 <= month <= 12:
                candidate = datetime(year, month, 1)
                if is_plausible_date(candidate):
                    return candidate

        # any standalone 4-digit year in the folder name
        match = re.search(r"\b(19[9]\d|20[0-4]\d)\b", name)
        if match:
            candidate = datetime(int(match.group(1)), 1, 1)
            if is_plausible_date(candidate):
                return candidate

    return None


# ── Image metadata ────────────────────────────────────────────────────────────

def read_image_metadata(record: FileRecord) -> None:
    """Read EXIF via Pillow — works for JPEG, HEIC, PNG, TIFF alike."""
    try:
        with Image.open(record.path) as img:
            exif = img.getexif()
            if not exif:
                return  # no EXIF at all — fallback chain will handle it

            # Date lives in the Exif sub-IFD, camera info in the main IFD
            exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)

            #Check the date taken tags
            """ Example tag key values for 20200705_222324_037.jpg

            "EXIF DateTimeOriginal": 2020:07:05 22:23:28
            "EXIF DateTimeDigitized": 2020:07:05 22:23:28
            "Image DateTime": 2020:07:05 22:23:28

            EXIF DateTimeOriginal: When the actual physical scene was shot.
            EXIF DateTimeDigitized: When the image data was digitized (often same as DateTimeOriginal).

            Image DateTime: When the image data or metadata was last saved/edited. (Not reliable for original capture date, can change if file is edited or copied.)
            """
            date_str = (
                exif_ifd.get(ExifTags.Base.DateTimeOriginal)
                or exif_ifd.get(ExifTags.Base.DateTimeDigitized)
                or exif.get(ExifTags.Base.DateTime)
            )
            if date_str:
                parsed = parse_exif_date(str(date_str))
                if is_plausible_date(parsed):
                    record.date_taken = parsed
                    record.data_source = "exif"
                elif parsed:
                    logging.debug(
                        f"Ignoring implausible EXIF date {parsed} "
                        f"for {record.path.name}"
                    )

            make = exif.get(ExifTags.Base.Make)
            model = exif.get(ExifTags.Base.Model)
            if make:
                record.camera_make = str(make).strip()
            if model:
                record.camera_model = str(model).strip()

            # GPS data
            """
            GPS GPSVersionID: [2, 2, 0, 0]
            GPS GPSLatitudeRef: N
            GPS GPSLatitude: [51, 6, 9636/625]
            GPS GPSLongitudeRef: W
            GPS GPSLongitude: [114, 5, 209519/5000]
            GPS GPSAltitudeRef: 0
            GPS GPSAltitude: 1136697/1000
            GPS GPSTimeStamp: [4, 23, 1]
            GPS GPSDate: 2020:07:06
            Image GPSInfo: 5964
            """
            gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
            if gps:
                try:
                    lat = pillow_gps_to_decimal(gps.get(2), str(gps.get(1, "N")))
                    lon = pillow_gps_to_decimal(gps.get(4), str(gps.get(3, "E")))
                    if lat is not None and lon is not None:
                        record.gps_lat = lat
                        record.gps_lon = lon
                except Exception:
                    pass

    except Exception as e:
        record.errors.append(f"Image metadata read failed: {e}")


def pillow_gps_to_decimal(values, ref: str) -> float:
    """Convert GPS: [51, 6, 9636/625] to decimal degrees, and apply N/S/E/W reference."""
    d = values[0].num / values[0].den
    m = values[1].num / values[1].den
    s = values[2].num / values[2].den
    decimal = d + (m / 60) + (s / 3600)
    if ref in ["S", "W"]:
        decimal = -decimal
    round(decimal, 6)
    return decimal


# ── Video metadata ────────────────────────────────────────────────────────────

# How far a container's creation_time may exceed the file's mtime before we
# stop believing it. This is not clock skew — both sides are compared as real
# UTC instants. It absorbs the fact that mtime is itself unreliable: sync
# clients and archive extraction rewrite it freely, so a few days either way
# proves nothing and the camera-written container date stays the better
# source. What it does catch is a bulk transfer restamping the container
# months after the fact: in this library 206 clips carry the single container
# date 2025-09-04 while their mtimes spread across 17 real capture months.
MTIME_GRACE = timedelta(days=30)


def _postdates_file(container_utc: datetime, record: FileRecord) -> bool:
    """True when the container's creation_time is later than the file's mtime."""
    epoch = record_mtime_epoch(record)
    if epoch is None:
        return False        # can't tell; trust the container
    # Both sides as real instants. Treating a local wall-clock reading as
    # UTC would skew this by the machine's offset, which the 30-day grace
    # would absorb — but a comparison that only survives because it is
    # fuzzy is the kind that breaks when the grace is tightened.
    mtime_utc = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return container_utc > mtime_utc + MTIME_GRACE


def record_mtime_epoch(record: FileRecord) -> float | None:
    """
    The file's mtime as a POSIX timestamp, from the scanner's stat where
    possible.

    The scanner already stat()ed every file; reaching for the disk again
    here would be a second metadata read per file, and on a drive whose
    mapping tables are uncached that is not free.
    """
    if record.mtime_ns:
        return record.mtime_ns / 1_000_000_000
    try:
        return record.path.stat().st_mtime
    except OSError:
        return None


def record_mtime(record: FileRecord) -> datetime | None:
    """The file's mtime as a naive local datetime, for the date fallback."""
    epoch = record_mtime_epoch(record)
    return None if epoch is None else datetime.fromtimestamp(epoch)


def read_video_metadata(record: FileRecord,
                        probe: "ffprobe_runner.ProbeResult | None" = None) -> None:
    """
    Read creation_time out of the video container.

    `probe` is an ffprobe result the caller has already paid for — the
    examine phase runs ffprobe once per video and hands the same result
    to this function and to the integrity check. Passing None runs it
    here, which keeps this usable on its own for a single file.

    A probe that could not run records nothing: the integrity check owns
    reporting "ffprobe is missing" or "ffprobe timed out", and both
    functions complaining about one cause would put the same sentence on
    the record twice.
    """
    if probe is None:
        probe = ffprobe_runner.probe(record.path)
    if not probe.ran:
        return

    creation_time = probe.creation_time
    if not creation_time:
        return

    try:
        # ffprobe returns ISO 8601: "2023-04-15T14:32:01.000000Z"
        aware = datetime.fromisoformat(creation_time.replace("Z", "+00:00"))
    except ValueError as e:
        record.errors.append(f"Unreadable container date {creation_time!r}: {e}")
        return
    if aware.tzinfo is None:
        # No offset given: treat it as UTC, which is what ffprobe emits
        # for every container that does carry one.
        aware = aware.replace(tzinfo=timezone.utc)
    # Keep the wall-clock reading rather than converting: a clip stamped
    # 14:32+02:00 was shot at 14:32 where the camera stood, and that is
    # the time the month folder should reflect. `aware` keeps the real
    # instant for the mtime comparison below.
    parsed = aware.replace(tzinfo=None)

    if not is_plausible_date(parsed):
        logging.debug(
            f"Ignoring sentinel container date {parsed} "
            f"for {record.path.name}"
        )
    elif _postdates_file(aware, record):
        # A capture cannot happen after the file was last written.
        # Bulk phone transfers rewrite the container and stamp it
        # with the transfer time, which would file the clip months
        # after it was shot; the mtime still holds the real date,
        # so leave this to the fallback chain.
        record.errors.append(
            f"Container date {parsed:%Y-%m-%d} postdates the file's "
            f"own mtime — treated as a transfer date, not a capture date"
        )
    else:
        record.date_taken = parsed
        record.data_source = "video_container"


# -- Sidecar metadata (JSON) ---
SIDECAR_SUFFIXES = [
    ".supplemental-metadata.json",
    ".supplemental-meta.json",
    ".json",
]

def find_sidecar(path: Path) -> Path | None:
    """
    Locate a Google Takeout / XMP sidecar for this media file.
    Tries exact conventions first, then a prefix glob for Google's
    truncated filenames (it caps metadata names around 51 chars).
    """
    # IMG_1234.JPG.supplemental-metadata.json  /  IMG_1234.JPG.json
    for suffix in SIDECAR_SUFFIXES:
        candidate = path.with_name(path.name + suffix)
        if candidate.exists():
            return candidate

    # IMG_1234.json  (extension replaced rather than appended)
    candidate = path.with_suffix(".json")
    if candidate.exists():
        return candidate

    # XMP sidecars from Lightroom / darktable
    for candidate in (path.with_name(path.name + ".xmp"), path.with_suffix(".xmp")):
        if candidate.exists():
            return candidate

    # Truncated Google names: match anything starting with the media filename
    matches = sorted(path.parent.glob(f"{path.name}*.json"))
    if matches:
        return matches[0]

    return None

def read_sidecar_metadata(record: FileRecord) -> None:
    """Read photoTakenTime from a Google Takeout JSON sidecar."""
    if not record.sidecar_path or record.sidecar_path.suffix.lower() != ".json":
        return
    try:
        with open(record.sidecar_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        taken = data.get("photoTakenTime") or data.get("creationTime")
        if taken and "timestamp" in taken:
            parsed = datetime.fromtimestamp(int(taken["timestamp"]))
            if is_plausible_date(parsed):
                record.date_taken = parsed
                record.data_source = "sidecar"
            else:
                logging.debug(
                    f"Ignoring sentinel sidecar date {parsed} "
                    f"for {record.path.name}"
                )

        geo = data.get("geoData") or {}
        if geo.get("latitude") and geo.get("longitude"):
            record.gps_lat = round(float(geo["latitude"]), 6)
            record.gps_lon = round(float(geo["longitude"]), 6)

    except Exception as e:
        record.errors.append(f"Sidecar read failed: {e}")

# ── Public API ────────────────────────────────────────────────────────────────
def read_primary_metadata(record: FileRecord,
                          probe: "ffprobe_runner.ProbeResult | None" = None) -> None:
    """
    Read the date out of the file itself: EXIF for images, container for
    videos. Everything cheaper comes later, in apply_date_fallbacks.

    Split out from enrich_metadata so the examine phase can interleave it
    with the integrity check and share one ffprobe run between them.
    """
    # Route on the file's actual content. A QuickTime video named .JPG
    # read as an image yields nothing and falls through to the mtime
    # fallback; read as video it gives up its real creation time.
    if detect(record) == "video":
        read_video_metadata(record, probe=probe)
    else:
        read_image_metadata(record)


def apply_date_fallbacks(record: FileRecord) -> FileRecord:
    """
    Fill in a date from everything outside the file's own payload:
    sidecar, then filename, then folder, then mtime.

    Reads at most one small JSON file, so it is safe to run after the
    expensive phases and costs nothing on the common path.
    """
    record.sidecar_path = find_sidecar(record.path)
    record.has_sidecar = record.sidecar_path is not None

    if record.date_taken is None and record.has_sidecar:
        read_sidecar_metadata(record)

    # then filename → folder → mtime fallbacks
    if record.date_taken is None:
        parsed = parse_date_from_filename(record.path)
        if parsed:
            record.date_taken = parsed
            record.data_source = "filename"

    if record.date_taken is None:
        parsed = parse_date_from_folder(record.path)
        if parsed:
            record.date_taken = parsed
            record.data_source = "folder"

    if record.date_taken is None:
        mtime = record_mtime(record)
        if mtime is not None and is_plausible_date(mtime):
            record.date_taken = mtime
            record.data_source = "file_modified"
            logging.debug(f"Using file modified date for: {record.path.name}")
        else:
            # Even the last resort can be junk. An undated file goes to
            # "Unknown Date" under its original name, which is honest; a
            # "1970/01 January" folder only looks like a real answer.
            record.data_source = "none"
            logging.debug(f"No plausible date found for: {record.path.name}")

    return record


def enrich_metadata(record: FileRecord) -> FileRecord:
    """
    Everything known about one file's date, in one call.

    The organizer's phases do not use this — they run the two halves
    separately so the integrity check can share the video probe — but it
    remains the honest way to enrich a single record, and the two halves
    must stay composable into exactly this.
    """
    if not record.exists or record.size_bytes == 0:
        return record
    read_primary_metadata(record)
    return apply_date_fallbacks(record)


def test():
    mypath="20200705_222324_037.jpg"
    with open(mypath, 'rb') as f:
        tags = exifread.process_file(f, stop_tag="GPS GPSLongitude", details=False)
    
    # 1. Print all available tags
    # for tag_key, tag_value in tags.items():
    #     print(f"{tag_key}: {tag_value}")
    """
    Image ImageWidth: 4032
    Image ImageLength: 1960
    Image Make: samsung
    Image Model: SM-G950W
    Image Orientation: Horizontal (normal)
    Image XResolution: 72
    Image YResolution: 72
    Image ResolutionUnit: Pixels/Inch
    Image Software: G950WVLS7CTC1
    Image DateTime: 2020:07:05 22:23:28
    Image YCbCrPositioning: Centered
    Image ExifOffset: 238
    GPS GPSVersionID: [2, 2, 0, 0]
    GPS GPSLatitudeRef: N
    GPS GPSLatitude: [51, 6, 9636/625]
    GPS GPSLongitudeRef: W
    GPS GPSLongitude: [114, 5, 209519/5000]
    GPS GPSAltitudeRef: 0
    GPS GPSAltitude: 1136697/1000
    GPS GPSTimeStamp: [4, 23, 1]
    GPS GPSDate: 2020:07:06
    Image GPSInfo: 5964
    Thumbnail ImageWidth: 496
    Thumbnail ImageLength: 240
    Thumbnail Compression: JPEG (old-style)
    Thumbnail Orientation: Horizontal (normal)
    Thumbnail XResolution: 72
    Thumbnail YResolution: 72
    Thumbnail ResolutionUnit: Pixels/Inch
    Thumbnail JPEGInterchangeFormat: 6300
    Thumbnail JPEGInterchangeFormatLength: 6876
    EXIF ExposureTime: 1/10
    EXIF FNumber: 17/10
    EXIF ExposureProgram: Program Normal
    EXIF ISOSpeedRatings: 200
    EXIF ExifVersion: 0220
    EXIF DateTimeOriginal: 2020:07:05 22:23:28
    EXIF DateTimeDigitized: 2020:07:05 22:23:28
    EXIF ComponentsConfiguration: YCbCr
    EXIF ShutterSpeedValue: 3321/1000
    EXIF ApertureValue: 153/100
    EXIF BrightnessValue: -32/25
    EXIF ExposureBiasValue: 0
    EXIF MaxApertureValue: 153/100
    EXIF MeteringMode: CenterWeightedAverage
    EXIF LightSource: Unknown
    EXIF Flash: Flash did not fire
    EXIF FocalLength: 17/4
    EXIF FlashPixVersion: 0100
    EXIF ColorSpace: sRGB
    EXIF ExifImageWidth: 4032
    EXIF ExifImageLength: 1960
    Interoperability InteroperabilityIndex: R98
    Interoperability InteroperabilityVersion: [48, 49, 48, 48]
    EXIF InteroperabilityOffset: 5934
    EXIF SensingMethod: One-chip color area
    EXIF SceneType: Directly Photographed
    EXIF ExposureMode: Auto Exposure
    EXIF WhiteBalance: Auto
    EXIF FocalLengthIn35mmFilm: 26
    EXIF SceneCaptureType: Standard
    EXIF ImageUniqueID: F12QSJA00SM F12QSKB01SB
    JPEGThumbnail: b'LOTS OF BINARY DATA'
    """
    # # 2. Safely get a specific tag
    date_taken = tags.get('EXIF DateTimeOriginal')
    lat = tags.get("GPS GPSLatitude")
    if date_taken:
        print(f"Lat: {lat}") #>>> Date: 2020:07:05 22:23:28


# if __name__ == "__main__":
#     test()