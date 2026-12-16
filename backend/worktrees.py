"""Git worktrees for fix tasks, made and committed by the lab, never by the agent.

A fix runs in ~/.beaver/worktrees/<repo>-<id>, on a new branch beaver/<id>-<slug> made from the repo's HEAD. That
folder sits outside every repo, so the user's files, index and current branch are never touched, and uncommitted work
is not included ('from your last commit'). Repo hooks never run: every git call that could fire one gets
core.hooksPath=/dev/null. The lab commits only after a hold, and nothing is ever pushed.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ROOT = Path("~/.beaver/worktrees").expanduser()
NO_HOOKS = ("-c", "core.hooksPath=/dev/null")
TASK_ID = re.compile(r"[A-Za-z0-9]+")
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class WorktreeError(Exception):
    """Why the lab did not make, commit or remove a worktree, in one plain sentence."""


@dataclass(frozen=True)
class Worktree:
    """One fix task's worktree, as create() made it."""

    repo: Path  # the user's repo, its top folder
    path: Path  # the worktree folder, under the lab's root
    branch: str  # beaver/<id>-<slug>
    base: str  # the HEAD sha it was made from


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    """Runs git in cwd and returns its output. GIT_* variables from the lab's env are dropped, so none can point
    git at the user's index or tree. A failure raises WorktreeError with git's own words."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=False)
    if check and done.returncode != 0:
        raise WorktreeError((done.stderr or done.stdout).strip() or f"git {args[0]} failed.")
    return done.stdout.strip()


class Worktrees:
    """Makes, inspects, commits and removes the lab's worktrees, all under one root folder."""

    def __init__(self, root: Path = DEFAULT_ROOT):
        self.root = Path(root).expanduser().resolve()

    def create(self, repo_path: Path, task_id: str | int, slug: str) -> Worktree:
        """A new worktree on beaver/<id>-<slug> from HEAD. Refuses when that branch or folder already exists."""
        task_id = str(task_id)
        if not TASK_ID.fullmatch(task_id) or not SLUG.fullmatch(slug):
            raise ValueError("The task id must be letters and digits, and the slug lowercase words joined by hyphens")
        repo = Path(_git(Path(repo_path).expanduser(), "rev-parse", "--show-toplevel")).resolve()
        if self.root == repo or repo in self.root.parents:
            raise WorktreeError("The worktree folder would be inside the repo. Nothing started.")
        branch = f"beaver/{task_id}-{slug}"
        if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
            raise WorktreeError(f"Could not make the branch: {branch} already exists. Nothing started.")
        path = self.root / f"{repo.name}-{task_id}"
        if path.exists():
            raise WorktreeError(f"Could not make the worktree: {path} already exists. Nothing started.")
        base = _git(repo, "rev-parse", "--verify", "HEAD^{commit}")
        self.root.mkdir(parents=True, exist_ok=True)
        _git(repo, *NO_HOOKS, "worktree", "add", "--quiet", "-b", branch, str(path), base)
        return Worktree(repo, path, branch, base)

    def diff_stat(self, w: Worktree) -> str:
        """git diff --stat of everything changed since the base, new files included; '' when nothing changed."""
        self._own(w)
        _git(w.path, "add", "--all", "--intent-to-add")
        return _git(w.path, "diff", "--stat", w.base)

    def changed(self, w: Worktree) -> bool:
        """True when the worktree differs from its base: an edit, a new or deleted file, or a lab commit."""
        self._own(w)
        return bool(_git(w.path, "status", "--porcelain")) or _git(w.path, "rev-parse", "HEAD") != w.base

    def commit(self, w: Worktree, message: str) -> str:
        """The lab's commit of everything in the worktree, with repo hooks off. Returns the new sha. Never pushes."""
        self._own(w)
        _git(w.path, "add", "--all")
        _git(w.path, *NO_HOOKS, "commit", "--quiet", "-m", message)
        return _git(w.path, "rev-parse", "HEAD")

    def remove(self, w: Worktree) -> None:
        """Removes the worktree folder, and the branch too when nothing was ever changed on it. git refuses a
        worktree with uncommitted edits, so work is never thrown away; a committed branch stays for the user."""
        self._own(w)
        unchanged = not self.changed(w)
        _git(w.repo, "worktree", "remove", str(w.path))
        if unchanged:  # deletes the branch only while it still points at the base
            _git(w.repo, "update-ref", "-d", f"refs/heads/{w.branch}", w.base)

    def _own(self, w: Worktree) -> None:
        """Refuses any folder outside the lab's root or branch outside beaver/, so no call reaches the user's own."""
        if self.root not in Path(w.path).resolve().parents or not w.branch.startswith("beaver/"):
            raise WorktreeError(f"{w.path} is not a lab worktree. Nothing was done.")
