"""Bounded local transcript reads for the Watcher's session sources."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from stat import S_ISREG


def epoch(stamp: object) -> float | None:
    """Parse the ISO timestamp written by the local agents."""
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def recent_logs(root: Path | None, pattern: str, since: float):
    """Find recently written logs regardless of the folder where the session began."""
    if root is None:
        return
    root = root.resolve()
    for path in root.glob(pattern):
        try:
            stat = path.stat()
            if stat.st_mtime >= since and S_ISREG(stat.st_mode) and path.resolve().is_relative_to(root):
                yield path, stat
        except OSError:
            continue


def log_chunk(path: Path, start: int, size: int) -> tuple[int, bytes]:
    """Read up to size bytes on a JSONL boundary, dropping any partial leading record."""
    with path.open("rb") as f:
        if start:
            f.seek(start - 1)
            on_boundary = f.read(1) == b"\n"
        else:
            on_boundary = True
        chunk = f.read(size)
    if not on_boundary:
        newline = chunk.find(b"\n")
        cut = newline + 1 if newline >= 0 else len(chunk)
        return start + cut, chunk[cut:]
    return start, chunk


def records(lines, markers=()):
    for line in lines:
        if markers and not any(marker in line for marker in markers):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield entry
