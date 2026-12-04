# PhotoOrganizer

Organizes a messy photo/video collection (e.g. a Google Takeout export) into a
clean `Year / Month` folder tree, sorted by the date each photo was actually
taken. Files are **copied, never moved or deleted** — the source stays intact.

```text
TestOut/
├── 2020/
│   └── 07 July/
│       ├── 2020-07-05_22-23-28_IMG_1234.jpg
│       ├── 2020-07-05_22-23-28_IMG_1234.jpg.supplemental-metadata.json
│       └── ...
├── Unknown Date/
└── report_2026-08-04_170819.csv
```

## Usage

```bash
python main.py SOURCE_DIR [SOURCE_DIR ...] -d DESTINATION_DIR [--dry-run] [--log-file PATH] [--deep-verify] [--no-ffprobe] [--resume-verify] [--workers N] [--fix-extensions]
```

- `sources` — one or more directories to scan (recursively).
- `--destination / -d` — root folder for the organized tree (required).
- `--dry-run` — log everything the run *would* do without copying a single file.
  Always do this first; the summary and CSV report are produced either way.
- `--log-file` — log destination (default `photo_organizer.log`).
- `--deep-verify` — fully decode every image's pixels during the integrity
  check. Catches truncation past the header, but takes hours on large
  libraries; the default only validates file structure.
- `--no-ffprobe` — **does not disable ffprobe.** It only removes the startup
  guard, so a missing ffprobe no longer aborts the run; ffprobe is still used
  whenever it is present. The guard exists because losing it is expensive: in
  this library 9,530 files (23% of all dates) get their date from the video
  container, and without ffprobe about 8,600 of them fall all the way to
  mtime, which on a synced or extracted tree is the copy date rather than the
  capture date. Video integrity also goes unchecked. Prefer installing ffmpeg
  over passing this.
- `--resume-verify` — when resuming into a destination that already holds
  files, compare file contents to decide what is already there instead of size
  and modified time. Exact, but reads the whole destination tree. See
  [Resuming an interrupted run](#resuming-an-interrupted-run).
- `--fix-extensions` — copy files whose name contradicts their content under
  the extension their bytes call for (a QuickTime video named `IMG_8013.JPG`
  lands as `IMG_8013.MOV`). Source files are never renamed. See
  [Content, not extension](#content-not-extension-filekindpy).
- `--workers` — thread count for the metadata, integrity, and hashing phases
  (default: CPU count, capped at 8).

Example:

```bash
python main.py --dry-run ~/Desktop/TestInput -d ~/Desktop/TestOut
```

## Setup

Requires **Python 3.10+** and [ffmpeg](https://ffmpeg.org) (`ffprobe` is used
for video metadata and corruption checks). If `ffprobe` is not on PATH the
run aborts at startup with instructions; pass `--no-ffprobe` to proceed
without video checks.

### macOS / Linux

```bash
python3 -m venv .photoOrganize
./.photoOrganize/bin/pip install -r requirements.txt
brew install ffmpeg          # macOS
sudo apt install ffmpeg      # Debian / Ubuntu / Raspberry Pi OS
```

Then run with the venv's interpreter: `./.photoOrganize/bin/python main.py ...`

### Windows

1. **Install Python 3.10+** from [python.org](https://www.python.org/downloads/)
   or the Microsoft Store. On the python.org installer, tick
   *"Add python.exe to PATH"*.

2. **Create the venv and install dependencies** (PowerShell or cmd, from the
   project folder):

   ```powershell
   py -m venv .photoOrganize
   .photoOrganize\Scripts\pip install -r requirements.txt
   ```

3. **Install ffmpeg** so `ffprobe` is on your PATH:

   ```powershell
   winget install Gyan.FFmpeg
   ```

   (or download a build from [ffmpeg.org](https://ffmpeg.org/download.html),
   unzip it, and add its `bin` folder to PATH). Open a **new** terminal
   afterwards and confirm with `ffprobe -version`.

4. **Run** with the venv's interpreter — note `Scripts\` instead of `bin/`,
   and backslashes in paths:

   ```powershell
   .photoOrganize\Scripts\python main.py --dry-run C:\Users\you\Pictures\TestInput -d D:\Organized
   ```

Windows notes:

- **Long paths**: Windows historically limits paths to 260 characters, and the
  date prefix makes names longer. If you see `FileNotFoundError` on deep
  folders, either keep the destination near a drive root (e.g. `D:\Organized`)
  or enable long paths once in an *administrator* PowerShell:

  ```powershell
  Set-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled -Value 1
  ```

- **Case handling**: NTFS is case-insensitive like macOS; collision detection
  is case-insensitive by policy anyway, so the output tree is identical across
  Windows, macOS, and Linux.
- Filenames are safe as-is — the `2020-07-05_22-23-28_` prefix uses no
  characters that are illegal on Windows.

## How it works

The pipeline in `main.py` runs five stages, each filling in more of a shared
`FileRecord` per file ([models.py](models.py)):

1. **Scan** ([scanner.py](scanner.py)) — walk the source trees, keep supported
   extensions (jpg/jpeg/heic/png/tiff/webp, mp4/mov/m4v/avi/mkv), check
   existence, readability, and size.
2. **Metadata** ([metadata.py](metadata.py)) — determine `date_taken` using the
   first source that answers, in order of trustworthiness:
   EXIF (images) / ffprobe creation time (videos) → sidecar JSON
   (`photoTakenTime`) → date parsed from the file's own name
   (`IMG_20230415_143201`, `VID_20161126_100726`, `2023-04-15_14-32-01`) →
   year (and month) parsed from the enclosing folder name → file modified
   time. The winning source is recorded per file.

   The filename outranks both the folder and the modified time because a phone
   stamps the moment of capture into the name, and that survives copying and
   syncing intact where mtime does not: across this library, 555 files that
   were being dated from their sync time — one of them six years out, filed
   under 2025 for a 2019 photo — carry the real date in the name. Checked
   against the 8,912 files that have both an EXIF date and a date in the name,
   the two agree to within a day 8,902 times. Date-shaped digits glued to
   letters or sitting inside a hash-style name are ignored, so a Takeout name
   like `0b99b9a1147dfe8edb5c65027ec00ff1.mp4` cannot invent a date.
   A source only counts as an answer if its date is plausible — 1990 or later,
   and not in the future. A container with no real creation time hands ffprobe
   the epoch (`1970-01-01T00:00:00Z`), which is a sentinel, not a date; taking
   it at face value is what put 31 videos in a `1970/01 January` folder. An
   implausible value is skipped so the next source gets its turn, and a file
   whose every source is junk goes to `Unknown Date` under its original name
   rather than into a folder that only looks like an answer. Camera make/model and GPS are
   captured when available. Sidecar files are located here too (see below).
3. **Integrity** ([integrity.py](integrity.py)) — validate each image's file
   structure (Pillow `verify()`; add `--deep-verify` to also decode every
   pixel) and parse each video's stream structure (ffprobe). Corrupted files
   are excluded from copying and flagged in the report. An ffprobe timeout or
   warning is recorded in the file's `errors` column, not treated as
   corruption.
### Content, not extension ([filekind.py](filekind.py))

Stages 2 and 3 decide whether a file is a photo or a video by reading its
leading bytes, never by trusting its extension. **153 files in this library
are named as one type but hold another**, in both directions:

| Named | Actually is | Count | Was happening |
|---|---|---|---|
| `.jpg` | QuickTime video | 65 | reported corrupt, dropped from the copy |
| `.png` | QuickTime video | 11 | reported corrupt, dropped from the copy |
| `.mov` | JPEG still | 68 | sent to ffprobe, so no EXIF, date fell to mtime |
| `.mov` | PNG still | 9 | sent to ffprobe, so no EXIF, date fell to mtime |

The 76 videos came from a bulk iPhone transfer. Pillow rightly refused to
open them as images, so they were being called corrupt and discarded —
yet ffprobe decodes 72 of them perfectly. Routing on content rescues those
files, and gets the 77 misnamed stills their real EXIF date.

Recognized: JPEG, PNG, GIF, TIFF, BMP, WebP, HEIF/HEIC/AVIF, QuickTime,
MP4/ISO-BMFF, AVI, Matroska. When the bytes are *not* recognizable the
extension is used after all, so a genuinely damaged file is still reported
as damaged rather than silently reclassified.

Any file whose name disagrees with its content is counted in the run log
and marked in the report's `extension_mismatch` column, with the real
format in `detected_format`.

By default such a file is copied under its original (wrong) name, so
`IMG_8013.JPG` lands in the library as a `.JPG` that no image viewer will
open. Pass **`--fix-extensions`** to copy it as `IMG_8013.MOV` instead.
Your source files are never renamed — only the copy in the destination.
Upper-case names stay upper-case, any sidecar follows the corrected name,
and a file is left alone when the extension its content calls for is one
this tool does not itself scan (`.bmp`, `.avif`), since renaming it that
way would hide it from every later run.

One wrinkle this exposed: those transferred videos carry a container
`creation_time` of the *transfer* date, months after the footage was shot,
while the file's mtime still holds the true capture time. A container date
that postdates the file's own mtime by more than `MTIME_GRACE` (30 days) is
therefore rejected as a transfer artifact, and the fallback chain continues.
The threshold is deliberately loose because mtime is itself unreliable —
sync clients and archive extraction rewrite it, so a few days' disagreement
proves nothing and the camera-written container date stays the better
source. Measured across this library's 9,530 container-dated videos, 30 days
rejects 217 files, 215 of them inside the one transfer tree; 206 of those
carry the single container date `2025-09-04` while their mtimes spread over
17 real capture months.

4. **Duplicates** ([duplicates.py](duplicates.py)) — group by file size, then
   SHA-256 the candidates. Every file in a group is byte-identical, so the
   copy that is kept is the *best documented* one: the most trustworthy date
   source wins, then having a sidecar, then GPS, then a name without a
   `(1)` copy-suffix, then the shallowest path. The rest are marked as
   duplicates and not copied.
5. **Organize** ([organizer.py](organizer.py)) — copy the survivors into
   `YEAR/MM Month/` with a `YYYY-MM-DD_HH-MM-SS_` prefix on the original name
   (undated files go to `Unknown Date/` unrenamed). Name collisions get a
   `_1`, `_2`, … counter — nothing is ever overwritten. Collisions are
   detected case-insensitively (and unicode-normalized) regardless of the
   filesystem, so a run produces the same tree on macOS and Linux, and the
   output stays safe to copy onto any drive. `shutil.copy2` preserves file
   timestamps.

Afterwards [reporter.py](reporter.py) writes two CSVs into the destination:

- `report_<timestamp>.csv` — one row per file: status (`copied` /
  `duplicate` / `corrupted` / …), the date and which source provided it,
  camera, GPS, hash, destination, the real `detected_format` and an
  `extension_mismatch` flag, and any errors.
- `duplicates_<timestamp>.csv` — one row per file in each duplicate set,
  grouped and sorted with the biggest space savings first. `role` marks the
  `kept` copy vs the `duplicate`s, and `reclaimed_bytes` is filled in on the
  kept row only, so summing that column gives the true total saved.

### Progress and ETA

The metadata, integrity, and hashing stages run in a thread pool and report
progress through [progress.py](progress.py):

```
Integrity: 8420/32705 (25.7%) | 71.2 GB of 310.4 GB | 44.1 files/s | elapsed 3m 12s | ETA 9m 18s
```

The ETA is computed from **bytes** finished rather than files finished — these
stages are I/O bound, and a 4 GB video is not "one file" worth of work next to
a 2 MB jpg. Lines are throttled to one every 15 seconds, so a multi-hour run
produces a readable trickle instead of 32,705 lines.

## Resuming an interrupted run

A 300 GB job takes hours, and the 2026-08-05 run showed what used to happen
when one died 94% of the way through: because name collisions get a `_1`
counter, a second attempt would have put a duplicate beside every one of the
22,411 files it had already finished. The only way forward was to delete the
whole tree and start over.

So the organizer recognizes its own work now. Point a run at a destination an
earlier one left behind and everything already in place is skipped:

```text
Destination is not empty: anything an earlier run already copied there will be
recognized and skipped (comparing size and timestamp)
...
Organize complete. Copied: 1317, sidecars: 622, skipped duplicates: 8882, ...
Resumed: 22411 files and 11900 sidecars were already in place and were left untouched
```

A resumed tree is byte-for-byte identical to one built in a single pass, and
re-running a finished job copies nothing at all. The filesystem is the record
of what was done, so there is no journal or state file to go stale — which is
the point, because the run that needed resuming never got far enough to write
its report.

- **"Already there" means a matching size *and* modified time.** `shutil.copy2`
  carries both across, so a match means the file sitting there is that copy.
  `--resume-verify` compares contents instead.
- **A part-written file is never trusted.** An interrupted copy leaves a file
  of the wrong size, which fails the check, so the real copy lands beside it
  under a counter and the log names what it stepped over. Nothing is
  overwritten, so the truncated remnant is left for you to delete.
- **A media file and its sidecar are resolved separately**, because a run can
  die between the two. A resumed run will happily copy a sidecar next to a
  media file it skips.
- **A dry run against a populated tree reports what is left to do.** Finished
  files come back as `already_present` in the CSV, so you can see how much of a
  job remains before committing to it.
- **Resume covers the copying, not the reading.** Scanning, metadata, integrity
  and hashing all run again from scratch: on a library this size that is around
  ten minutes before the first file is copied.

One caveat: this resumes *the same job*. A destination written by an older
version of this tool, or from a different set of sources, is not a partial
version of the current job — files whose date has changed since then get copied
again under their new names, and the stale ones stay where they are. Starting
clean is the right move there.

## Sidecar files

Sidecars (Google Takeout `*.supplemental-metadata.json`, Lightroom/darktable
`*.xmp`) often hold data that isn't extracted yet — albums, descriptions,
people tags — so the organizer preserves them all; you can always delete them
later, but you can't un-lose them.

- Every copied file's sidecar is copied next to it, renamed to keep the pair
  matched (`2020-07-05_..._IMG_1234.jpg.supplemental-metadata.json`). Both
  pairing conventions are preserved: appended (`IMG_1234.JPG.xmp`) and
  replaced-extension (`IMG_1234.xmp`).
- A skipped duplicate's sidecar may still be unique (the same Takeout photo in
  two albums has two different JSONs), so it is copied next to the kept copy
  with a `.dupN` marker: `..._IMG_1234.jpg.dup1.supplemental-metadata.json`.
- Truncated Google sidecar names are matched by prefix, and sidecar name
  collisions get the same `_N` counter as media files.
