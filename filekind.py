"""
filekind.py
Decide what a file actually IS from its leading bytes, not its extension.

Routing on the extension loses real data. A bulk iPhone transfer in this
library wrote 76 QuickTime videos with .JPG and .PNG names; Pillow
correctly refused to open them as images, so the organizer marked healthy
video as "corrupted" and dropped it from the copy. ffprobe reads 72 of
those 76 perfectly. The extension lied; the bytes did not.

Sniffing also fixes those files' dates: routed as video they get the real
container creation time instead of falling back to the file's mtime.
"""

from pathlib import Path

from config import ALL_SUPPORTED_EXTENSIONS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS

HEADER_BYTES = 32

# ISO base media files all begin ....ftyp<brand>. The brand decides whether
# it is a still-image container (HEIC/AVIF) or a movie (QuickTime/MP4).
_IMAGE_BRANDS = {
    "heic", "heix", "heim", "heis", "hevc", "hevx", "hevm", "hevs",
    "mif1", "msf1", "avif", "avis",
}

# Top-level atoms a QuickTime file may lead with when it has no ftyp box
_QT_ATOMS = (b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot")


def sniff_bytes(head: bytes) -> tuple[str, str]:
    """Map a file's leading bytes to (kind, format_label)."""
    if head[:3] == b"\xff\xd8\xff":
        return "image", "JPEG"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", "PNG"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image", "GIF"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "image", "TIFF"
    if head[:2] == b"BM":
        return "image", "BMP"
    if head[:4] == b"RIFF":
        if head[8:12] == b"WEBP":
            return "image", "WebP"
        if head[8:12] == b"AVI ":
            return "video", "AVI"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "video", "Matroska/WebM"
    if head[4:8] == b"ftyp":
        brand = head[8:12].decode("ascii", "replace").strip().lower()
        if brand in _IMAGE_BRANDS:
            return "image", f"HEIF/{brand}"
        return "video", f"ISO-BMFF/{brand or '?'}"
    if head[4:8] in _QT_ATOMS:
        return "video", "QuickTime"
    return "unknown", "unrecognized"


def sniff(path: Path) -> tuple[str, str]:
    """Read the header and classify it. Never raises."""
    try:
        with open(path, "rb") as f:
            head = f.read(HEADER_BYTES)
    except OSError as e:
        return "unreadable", e.__class__.__name__
    if not head:
        return "unreadable", "empty"
    return sniff_bytes(head)


def kind_from_extension(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    return "unknown"


def detect(record) -> str:
    """
    Classify a record once and return the kind to route on: "image" or
    "video".

    Trust the bytes when they are recognizable. When they are not —
    damaged header, format we don't know — fall back to the extension so
    behaviour is unchanged from before sniffing existed, and let the
    integrity check report the file as corrupt on its own merits.

    Safe to call from several phases; the work happens on the first call.
    Each record is only ever handled by one thread at a time.
    """
    if not record.detected_kind:
        kind, label = sniff(record.path)
        record.detected_kind = kind
        record.detected_format = label

        expected = kind_from_extension(record.path)
        if kind in ("image", "video") and expected in ("image", "video") \
                and kind != expected:
            record.extension_mismatch = True
            record.errors.append(
                f"Named like a{'n' if expected == 'image' else ''} {expected} "
                f"({record.path.suffix}) but the content is {label} — "
                f"handled as {kind}"
            )

    if record.detected_kind in ("image", "video"):
        return record.detected_kind
    return kind_from_extension(record.path)


# ── Correcting a name that contradicts its content ───────────────────────────

# The extension each detected format should wear. Keys match the labels
# sniff_bytes() produces; ISO-BMFF and HEIF are matched by brand prefix.
_CANONICAL = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "GIF": ".gif",
    "TIFF": ".tif",
    "BMP": ".bmp",
    "WebP": ".webp",
    "AVI": ".avi",
    "Matroska/WebM": ".mkv",
    "QuickTime": ".mov",
}
_BRAND_EXT = {"qt": ".mov", "avif": ".avif", "avis": ".avif"}


def canonical_extension(detected_format: str) -> str | None:
    """The extension a file of this format should have, or None if unknown."""
    if detected_format in _CANONICAL:
        return _CANONICAL[detected_format]
    if detected_format.startswith("HEIF/"):
        brand = detected_format.split("/", 1)[1]
        return _BRAND_EXT.get(brand, ".heic")
    if detected_format.startswith("ISO-BMFF/"):
        brand = detected_format.split("/", 1)[1]
        return _BRAND_EXT.get(brand, ".mp4")
    return None


def corrected_name(record) -> str | None:
    """
    The filename a mismatched record should be copied under, or None to
    leave the name alone.

    Returns None when the right extension is one the scanner does not
    accept: renaming a file to .bmp or .avif would make it invisible to
    every later run, which is a worse outcome than a wrong extension.
    """
    if not record.extension_mismatch:
        return None
    ext = canonical_extension(record.detected_format)
    if ext is None or ext not in ALL_SUPPORTED_EXTENSIONS:
        return None

    current = record.path.suffix
    if current.lower() == ext:
        return None
    if current.isupper():          # IMG_8013.JPG -> IMG_8013.MOV
        ext = ext.upper()
    return record.path.stem + ext
