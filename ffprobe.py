"""
ffprobe.py
One ffprobe call per video, shared by the date read and the integrity check.

Those two used to be separate runs in separate phases: one asking for
format_tags=creation_time, one asking for stream=codec_type. Both spawn a
process, both open the file, both read the container header — for a
library with tens of thousands of videos that is twice the process
spawns and twice the header reads for information a single invocation
returns.

ffprobe takes several -show_entries sections at once, so it is one call
either way. The exit code and stderr that the integrity check needs come
back on the same result as the creation_time the date read needs.
"""

import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# A stalling drive is the reason this timeout is generous: a slow read is
# not proof of damage, and 30s of patience is cheaper than wrongly
# marking a healthy video corrupt.
FFPROBE_TIMEOUT_S = 30


@dataclass
class ProbeResult:
    """
    What one ffprobe run said.

    `ran` separates "ffprobe spoke" from "ffprobe could not be asked".
    Those need opposite treatment: a non-zero exit code is evidence about
    the file, while a missing binary or a timeout is evidence about this
    machine and must never be recorded as corruption.
    """

    ran: bool = False
    returncode: int = 0
    stderr: str = ""
    data: dict = field(default_factory=dict)
    failure: str = ""        # "missing" | "timeout" | free text, when ran is False

    @property
    def creation_time(self) -> str:
        return self.data.get("format", {}).get("tags", {}).get("creation_time", "")

    @property
    def has_streams(self) -> bool:
        return bool(self.data.get("streams"))


def probe(path: Path, timeout: float = FFPROBE_TIMEOUT_S) -> ProbeResult:
    """Run ffprobe once for both the container date and the stream list."""
    cmd = [
        "ffprobe",
        # -v error, not -v quiet: the integrity check reads stderr, and
        # quiet would throw away the only description of the damage.
        "-v", "error",
        "-print_format", "json",
        "-show_entries", "format_tags=creation_time:stream=codec_type",
        str(path),
    ]
    try:
        completed = subprocess.run(cmd, capture_output=True, text=True,
                                   timeout=timeout)
    except FileNotFoundError:
        return ProbeResult(failure="missing")
    except subprocess.TimeoutExpired:
        return ProbeResult(failure="timeout")
    except Exception as e:                      # noqa: BLE001 - reported, not raised
        return ProbeResult(failure=str(e))

    try:
        data = json.loads(completed.stdout) if completed.stdout.strip() else {}
    except json.JSONDecodeError:
        # Malformed output is not corruption either; the exit code decides.
        logging.debug(f"ffprobe returned unparseable JSON for {path}")
        data = {}

    return ProbeResult(ran=True, returncode=completed.returncode,
                       stderr=completed.stderr.strip(), data=data)
