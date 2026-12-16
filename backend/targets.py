"""The repos a spoken task may target, read from targets.json.

Each target has an alias (what the beaver says back), the spoken variants speech to text may produce, the repo root, the
folder inside it where the agent starts, and whether a fix may run there. A repo that is not in the file can never be a
target, and an entry whose folder is missing on this Mac is skipped.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("beaver.tasks")


@dataclass(frozen=True)
class Target:
    alias: str
    path: Path  # the repo root, with ~ expanded
    subdir: str  # where the agent starts inside the repo; "" for the root
    spoken: tuple[str, ...]  # how the name may come back from speech to text
    fix_allowed: bool  # false: investigate and report only, never a fix from the beaver
    github: str | None
    deploys_on_merge: bool

    @property
    def cwd(self) -> Path:
        return self.path / self.subdir


def load_targets(path: str | Path) -> tuple[list[Target], str]:
    """The targets whose folder exists, and the alias used when no repo is said ("" if that one was skipped)."""
    data = json.loads(Path(path).read_text())
    targets = []
    for entry in data["targets"]:
        target = Target(
            alias=entry["alias"], path=Path(entry["path"]).expanduser(), subdir=entry.get("subdir", ""),
            spoken=tuple(entry.get("spoken", ())), fix_allowed=bool(entry.get("fix_allowed", False)),
            github=entry.get("github"), deploys_on_merge=bool(entry.get("deploys_on_merge", False)),
        )
        if not target.cwd.is_dir():
            log.warning("Target %r skipped: %s is not a folder", target.alias, target.cwd)
            continue
        targets.append(target)
    default = data.get("default", "")
    if default not in {t.alias for t in targets}:
        log.warning("Default target %r is not available: a task must name its repo", default)
        default = ""
    return targets, default
