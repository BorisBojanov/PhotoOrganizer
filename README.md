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
python main.py SOURCE_DIR [SOURCE_DIR ...] -d DESTINATION_DIR [--dry-run] [--log-file PATH] [--deep-verify] [--no-ffprobe] [--resume-verify] [--fix-extensions] [--gentle] [--workers N] [--cache-file PATH] [--no-cache]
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
- `--gentle` — treat the disk as fragile: one reader instead of eight, 4 MB
  reads instead of 64 KB, and a 50 ms pause every 64 files. For DRAM-less
  SSDs, where sustained parallel random reads stall the controller and can
  hang the machine. See [Running on a fragile disk](#running-on-a-fragile-disk).
- `--workers` — thread count for the examine and hashing phases (default: CPU
  count capped at 8, or 1 under `--gentle`). Passing it explicitly overrides
  the `--gentle` default, which is occasionally what you want: the disk is
  happier with one reader, but ffprobe is happier with four.
- `--cache-file` — where per-file results are remembered between runs
  (default `photo_organizer_cache.sqlite3`). See
  [Reading each file once, ever](#reading-each-file-once-ever).
- `--no-cache` — ignore and do not write the cache; read every file again.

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

The pipeline in `main.py` runs four stages, each filling in more of a shared
`FileRecord` per file ([models.py](models.py)):

1. **Scan** ([scanner.py](scanner.py)) — walk the source trees, keep supported
   extensions (jpg/jpeg/heic/png/tiff/webp, mp4/mov/m4v/avi/mkv), check
   existence, readability, and size.
2. **Examine** ([examine.py](examine.py)) — one pass that reads each file's
   date *and* checks its integrity, because both want the same bytes. Metadata
   and integrity used to be separate phases, each opening all 60,000 files in
   directory order; fused, a video is probed by ffprobe once instead of twice,
   an image's two Pillow opens land microseconds apart so the second is served
   from RAM, and files are read in physical (inode) order rather than tree
   order. See [Running on a fragile disk](#running-on-a-fragile-disk).

   **Metadata** ([metadata.py](metadata.py)) determines `date_taken` using the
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
   **Integrity** ([integrity.py](integrity.py)) validates each image's file
   structure (Pillow `verify()`; add `--deep-verify` to also decode every
   pixel) and parses each video's stream structure (ffprobe). Corrupted files
   are excluded from copying and flagged in the report. An ffprobe timeout or
   a missing ffprobe is recorded in the file's `errors` column, never treated
   as corruption — neither says anything about the file. ffprobe warnings on a
   clean exit are likewise recorded, not acted on.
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

3. **Duplicates** ([duplicates.py](duplicates.py)) — group by file size, then
   SHA-256 the candidates. Every file in a group is byte-identical, so the
   copy that is kept is the *best documented* one: the most trustworthy date
   source wins, then having a sidecar, then GPS, then a name without a
   `(1)` copy-suffix, then the shallowest path. The rest are marked as
   duplicates and not copied.
4. **Organize** ([organizer.py](organizer.py)) — copy the survivors into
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

The examine and hashing stages run in a thread pool and report progress
through [progress.py](progress.py):

```
Examine: 8420/32705 (25.7%) | 71.2 GB of 310.4 GB | 44.1 files/s | elapsed 3m 12s | ETA 9m 18s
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
- **The reading is resumed too, via the cache.** Scanning always runs again —
  it is stat() only — but examination and hashing are reused per file from
  `photo_organizer_cache.sqlite3`, so a restarted run does not re-read the
  bytes a previous attempt already read. See
  [Reading each file once, ever](#reading-each-file-once-ever).

One caveat: this resumes *the same job*. A destination written by an older
version of this tool, or from a different set of sources, is not a partial
version of the current job — files whose date has changed since then get copied
again under their new names, and the stale ones stay where they are. Starting
clean is the right move there.

## Reading each file once, ever

The last full dry run hashed 37,547 files — 152.5 GB — end to end, and the
drive holding them hard-wedged four times that day. Each restart re-read all
152.5 GB to learn exactly what the dead attempt had already learned.

So everything that depends only on a file's bytes is now remembered in a
SQLite file ([cache.py](cache.py)): what the header says the file is, the date
read out of it, whether it decodes, and its SHA-256.

```text
Cache photo_organizer_cache.sqlite3: reusing 35702 examined files and 37104 hashes from earlier runs
Examining 67 files — metadata + integrity, fast (structure only), 1 workers, inode order (35702 answered from cache)
37547 files share a size with another — hashing 443 of them (37104 already hashed in an earlier run)
```

- **A row is trusted only while size and modified time still match** what the
  scan just saw. Edit a file and its row is ignored, which is the usual
  contract for a content cache — and the same test the resume logic already
  uses on the destination.
- **The key is (device, inode), not the path**, so a file that was renamed or
  moved within a filesystem is still recognized and not read again.
  Filesystems that report inode 0 fall back to the path.
- **Rows are written as files finish**, with a commit every 200, not at the end
  of a phase. A run killed by a wedged drive has to keep what it paid for;
  that is the entire point. The previous arrangement would have lost a
  complete integrity phase because the process died during hashing.
- **Nothing about the destination is cached.** Where a file should land, and
  whether it is a duplicate, depend on the *other* files in the run, so they
  are decided fresh every time. Only per-file facts are reused.
- **`--deep-verify` will not accept a shallow row.** A row records which check
  it passed, so turning deep verification on re-examines everything rather
  than silently reusing the cheap answer.
- **The cache is an optimization, never a dependency.** If it cannot be opened
  the run says so and continues reading from disk, and `--no-cache` forces
  that. Deleting the file costs a re-read and nothing else.

## Running on a fragile disk

The Raspberry Pi 5 that holds this library runs a Kingston NV2 — a DRAM-less
NVMe that borrows 64 MiB of host RAM to hold its flash-translation-layer
tables. The Pi's firmware injects `nvme.max_host_mem_size_mb=0`, so it gets
none, and the kernel does not negotiate down: Host Memory Buffer is simply
off. With no cache for its mapping tables, the controller fetches them from
NAND on nearly every access. Sustained random reads across a 200+ GB address
range make latency collapse, NVMe commands time out, and the machine wedges —
in the worst case taking down whatever the kernel had paged out to swap.

Scanning a photo library is precisely that workload. `--gentle` is this
tool's share of the fix:

```bash
ionice -c3 -n7 nice -n19 python3 main.py /mnt/photos -d /mnt/organized --gentle
```

In descending order of how much it actually helps:

- **Read order, which is on by default even without `--gentle`.** Every phase
  now reads its files sorted by `(device, inode)` instead of by directory
  walk, which turns scattered access into something close to a sequential
  sweep and collapses the number of mapping lookups. It attacks the cause
  rather than the symptom, and it costs nothing: the scanner already `stat()`s
  every file, so the sort key was being thrown away.
- **Queue depth.** `--gentle` drops to a single reader. Eight workers at
  20 MB/s is much harder on a cacheless controller than one at 160 MB/s; if
  only one thing changes about pacing, this is the one worth changing.
- **Fewer, larger reads.** Hashing switches from 64 KB to 4 MB chunks — the
  same bytes in a sixty-fourth of the commands. Memory stays bounded either
  way: one chunk at a time, never the whole file, and nothing is mmap'd.
- **Pacing.** A 50 ms pause every 64 files gives the controller idle windows
  for its own housekeeping. Real, and the smallest of the four.

Two things this does **not** do, stated plainly because they matter more than
anything above:

- **It does not make the drive reliable.** It reduces the rate at which a
  DRAM-less SSD wedges. Enabling HMB (`nvme.max_host_mem_size_mb=128` in
  `/boot/firmware/cmdline.txt`) addresses the actual defect; a DRAM-equipped
  SSD removes it.
- **It is not a backup.** A library that exists in one place is one wedge away
  from being a story about a library.

A note on what *cannot* be made cheaper here, since it is the obvious thing to
try: the standard dedup funnel adds a partial-hash stage between size
grouping and full hashing, on the theory that camera files have near-unique
sizes and most candidates die cheaply. This library does not behave that way.
Of the 37,547 files that share a size with another, 36,699 turned out to be
genuinely byte-identical — Google Takeout and iPhone copies of the same
photos. Around 850 files would be eliminated by a prefix stage, about 2%, and
every true duplicate still has to be read in full to be proven identical. The
reading is largely irreducible; not doing it twice is where the win is.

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
