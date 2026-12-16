"""The worktree manager, on throwaway git repos in temp folders. The worktree root is a temp folder too."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from worktrees import DEFAULT_ROOT, Worktree, WorktreeError, Worktrees


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    """A user's repo with one commit, then their own unfinished work: an edit, a staged edit, a new file, and repo
    hooks that would leave a mark if anything ran them."""
    folder = tmp_path / "user-repo"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "config", "user.name", "Test User")
    git(folder, "config", "user.email", "test@example.com")
    (folder / "app.py").write_text("print('hello')\n")
    (folder / "docs").mkdir()
    (folder / "docs" / "notes.txt").write_text("first notes\n")
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "first")
    (folder / "app.py").write_text("print('work in progress')\n")
    (folder / "docs" / "notes.txt").write_text("staged notes\n")
    git(folder, "add", "docs/notes.txt")
    (folder / "scratch.txt").write_text("not tracked yet\n")
    for hook in ("post-checkout", "pre-commit", "commit-msg", "post-commit"):
        script = folder / ".git" / "hooks" / hook
        script.write_text(f"#!/bin/sh\necho {hook} >> {tmp_path / 'hooks-ran.txt'}\n")
        script.chmod(0o755)
    return folder


@pytest.fixture
def worktrees(tmp_path):
    return Worktrees(tmp_path / "worktrees")


def snapshot(repo):
    """Everything about the user's tree that a task must never change."""
    files = {str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(repo.rglob("*")) if p.is_file() and ".git" not in p.relative_to(repo).parts}
    return {"files": files, "status": git(repo, "status", "--porcelain=v1", "--untracked-files=all"),
            "staged": git(repo, "diff", "--cached"), "head": git(repo, "rev-parse", "HEAD"),
            "branch": git(repo, "symbolic-ref", "HEAD"), "remotes": git(repo, "remote")}


def beaver_branches(repo):
    return git(repo, "branch", "--list", "beaver/*", "--format=%(refname:short)").split()


def test_the_default_root_is_outside_every_repo():
    assert DEFAULT_ROOT == Path.home() / ".beaver" / "worktrees"


def test_create_branches_from_head_outside_the_repo_and_leaves_the_user_tree_alone(tmp_path, repo, worktrees):
    before = snapshot(repo)
    w = worktrees.create(repo, 7, "fix-footer")
    assert w.branch == "beaver/7-fix-footer" and w.base == before["head"].strip()
    assert w.path == (tmp_path / "worktrees").resolve() / "user-repo-7" and w.repo == repo.resolve()
    assert (w.path / "app.py").read_text() == "print('hello')\n"  # from the last commit, not the work in progress
    assert (w.path / "docs" / "notes.txt").read_text() == "first notes\n" and not (w.path / "scratch.txt").exists()
    assert not worktrees.changed(w) and worktrees.diff_stat(w) == ""
    assert snapshot(repo) == before
    assert not (tmp_path / "hooks-ran.txt").exists()


def test_an_unchanged_worktree_is_removed_with_its_branch(repo, worktrees):
    before = snapshot(repo)
    w = worktrees.create(repo, 7, "fix-footer")
    worktrees.remove(w)
    assert not w.path.exists() and beaver_branches(repo) == []
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert snapshot(repo) == before


def test_the_lab_commits_with_hooks_off_and_the_branch_stays(tmp_path, repo, worktrees):
    before = snapshot(repo)
    w = worktrees.create(repo, 8, "footer-test")
    (w.path / "app.py").write_text("print('fixed')\n")
    (w.path / "test_app.py").write_text("def test_app():\n    pass\n")
    assert worktrees.changed(w)
    stat = worktrees.diff_stat(w)
    assert "app.py" in stat and "test_app.py" in stat and "2 files changed" in stat
    sha = worktrees.commit(w, "beaver task 8: the footer test")
    assert git(repo, "rev-parse", "beaver/8-footer-test").strip() == sha
    assert git(repo, "rev-parse", f"{sha}^").strip() == w.base
    assert git(repo, "log", "-1", "--format=%s", sha).strip() == "beaver task 8: the footer test"
    assert worktrees.changed(w) and "2 files changed" in worktrees.diff_stat(w)
    worktrees.remove(w)
    assert not w.path.exists() and beaver_branches(repo) == ["beaver/8-footer-test"]
    assert snapshot(repo) == before  # same files, status, index, HEAD and branch, and still no remote
    assert not (tmp_path / "hooks-ran.txt").exists()


def test_an_existing_branch_is_refused_before_anything_is_made(tmp_path, repo, worktrees):
    git(repo, "branch", "beaver/7-fix-footer")
    before = snapshot(repo)
    with pytest.raises(WorktreeError, match="Could not make the branch: beaver/7-fix-footer already exists"):
        worktrees.create(repo, 7, "fix-footer")
    assert not (tmp_path / "worktrees" / "user-repo-7").exists()
    assert snapshot(repo) == before


def test_uncommitted_work_in_a_worktree_is_never_thrown_away(repo, worktrees):
    w = worktrees.create(repo, 9, "notes")
    (w.path / "new.txt").write_text("agent output\n")
    with pytest.raises(WorktreeError):
        worktrees.remove(w)
    assert (w.path / "new.txt").exists() and beaver_branches(repo) == ["beaver/9-notes"]


def test_nothing_reaches_the_users_own_tree_or_branches(tmp_path, repo, worktrees):
    before = snapshot(repo)
    head = before["head"].strip()
    for w in (Worktree(repo, repo, "beaver/1-x", head),
              Worktree(repo, (tmp_path / "worktrees" / "user-repo-1").resolve(), "main", head)):
        with pytest.raises(WorktreeError):
            worktrees.commit(w, "should not happen")
        with pytest.raises(WorktreeError):
            worktrees.remove(w)
    with pytest.raises(WorktreeError):
        Worktrees(repo / "worktrees").create(repo, 1, "x")
    for task_id, slug in ((1, "../x"), (1, "Fix Footer"), ("1;rm", "x")):
        with pytest.raises(ValueError):
            worktrees.create(repo, task_id, slug)
    assert snapshot(repo) == before
