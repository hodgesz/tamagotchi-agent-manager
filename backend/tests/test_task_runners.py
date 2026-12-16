"""The task runners, against fake CLIs that replay sanitized fixtures. No real claude or codex is ever started."""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import shlex
import sys
import time
from pathlib import Path

import pytest

from task_runners import (BUSY, PREAMBLES, SAFETY, STEP_LIMIT, STOPPED, WALL_CLOCK, ClaudeRun, CodexRun, claude_argv,
                          claude_resume_argv, claude_step, clean_env, codex_argv, codex_resume_argv, codex_step,
                          timed_out)

FAKES = Path(__file__).resolve().parent / "fakes"
SID = "00000000-0000-4000-8000-000000000001"
THREAD = "00000000-0000-7000-8000-000000000001"  # from the run1 fixture
RESUMED = "00000000-0000-7000-8000-000000000002"  # from the run3 fixture
MODEL = "gpt-6.1-terra"
SECRETS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_ENTRYPOINT", "OPENAI_API_KEY", "DEVIN_API_KEY", "BEAVER_SECRET")
NO_HOOKS = '{"disableAllHooks":true}'


def fake_cli(tmp_path, name, variant):
    """A pinned 'binary' in a folder of its own that runs tests/fakes/fake_<name>.py with this Python."""
    folder = tmp_path / "bin"
    folder.mkdir(exist_ok=True)
    log = tmp_path / f"{name}-{variant}.log"
    exe = folder / name
    script = FAKES / f"fake_{name}.py"
    exe.write_text(f"#!/bin/sh\nFAKE_VARIANT={variant} FAKE_LOG={shlex.quote(str(log))} "
                   f"exec {shlex.quote(sys.executable)} -B {shlex.quote(str(script))} \"$@\"\n")
    exe.chmod(0o755)
    return exe, log


def entries(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def gone(pid, within=3.0):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), 20))


class Seen:
    """What a run told the lab through its callbacks."""

    def __init__(self):
        self.sessions, self.steps, self.results = [], [], []
        self.done = asyncio.Event()

    async def on_session(self, session_id):
        self.sessions.append(session_id)

    async def on_step(self, line):
        self.steps.append(line)

    async def on_done(self, ok, text, failure):
        self.results.append((ok, text, failure))
        self.done.set()

    def callbacks(self):
        return {"on_session": self.on_session, "on_step": self.on_step, "on_done": self.on_done}


async def finish(task_run, seen):
    await task_run.start()
    await seen.done.wait()
    await asyncio.sleep(0.05)  # on_done must come exactly once
    return seen.results


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    return folder


def assert_clean_start(started, args, cwd, exe):
    assert started["argv"] == args and started["stdin_devnull"] and started["pgid_is_pid"]
    assert os.path.realpath(started["cwd"]) == os.path.realpath(cwd)
    env = started["env"]
    assert env["APP_ENV"] == "local" and env["DATABASE_URL"] == "postgresql://localhost:1/none"
    assert env["PATH"] == f"{exe.parent}:/usr/bin:/bin"
    assert not [key for key in env if key.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_", "DEVIN_", "BEAVER_"))]


# Command lines and env


def test_clean_env_is_built_from_scratch(monkeypatch):
    for key in SECRETS:
        monkeypatch.setenv(key, "sk-test-not-real")
    for key, value in {"HOME": "/Users/test", "USER": "test", "LANG": "en_US.UTF-8", "TMPDIR": "/tmp/test/",
                       "APP_ENV": "production", "DATABASE_URL": "postgresql://prod.example/db", "OTHER": "x"}.items():
        monkeypatch.setenv(key, value)
    assert clean_env(Path("/opt/cli/bin/claude")) == {
        "HOME": "/Users/test", "USER": "test", "LANG": "en_US.UTF-8", "TMPDIR": "/tmp/test/",
        "PATH": "/opt/cli/bin:/usr/bin:/bin", "APP_ENV": "local", "DATABASE_URL": "postgresql://localhost:1/none"}
    assert clean_env(Path("/opt/cli/bin/claude"), {"TERM": "dumb"})["TERM"] == "dumb"
    for key in (*SECRETS, "ANTHROPIC_AUTH_TOKEN", "APP_ENV", "DATABASE_URL", "PATH"):
        with pytest.raises(ValueError):
            clean_env(Path("/opt/cli/bin/claude"), {key: "x"})
    with pytest.raises(ValueError):
        clean_env(Path("claude"))


def test_claude_command_lines_are_exactly_the_plans():
    task = "why is the weekly billing page slow"
    assert claude_argv("investigate", task, SID, "beaver-7 Billing page slow") == [
        "-p", "--output-format", "stream-json", "--verbose", "--session-id", SID, "-n", "beaver-7 Billing page slow",
        "--model", "sonnet", "--permission-mode", "dontAsk", "--tools", "Read,Grep,Glob",
        "--setting-sources", "project", "--settings", NO_HOOKS, "--strict-mcp-config",
        "--max-turns", "25", "--max-budget-usd", "5", f"{PREAMBLES['investigate']} {task}"]
    report = claude_argv("report", task, SID, "beaver-8 Report")
    fix = claude_argv("fix", "the footer test", SID, "beaver-9 Footer test")
    assert report[report.index("--permission-mode") + 1] == "dontAsk" and report[-1].startswith(PREAMBLES["report"])
    assert fix[fix.index("--permission-mode") + 1] == "acceptEdits"
    assert fix[fix.index("--tools") + 1] == "Read,Grep,Glob,Edit,Write" and fix[fix.index("--max-turns") + 1] == "40"
    resume = claude_resume_argv(SID, "Yes.", "fix")
    assert resume == [
        "-p", "--output-format", "stream-json", "--verbose", "--resume", SID,
        "--model", "sonnet", "--permission-mode", "acceptEdits", "--tools", "Read,Grep,Glob,Edit,Write",
        "--setting-sources", "project", "--settings", NO_HOOKS, "--strict-mcp-config",
        "--max-turns", "40", "--max-budget-usd", "5", "Yes."]
    for argv in (report, fix, resume, claude_argv("investigate", task, SID, "n", model="sonnet")):
        assert "Bash" not in argv[argv.index("--tools") + 1]
        assert not {"-w", "--worktree", "plan", "bypassPermissions", "--dangerously-skip-permissions",
                    "--mcp-config", "--fork-session"} & set(argv)
    with pytest.raises(KeyError):
        claude_argv("plan", task, SID, "n")


def test_codex_command_lines_are_exactly_the_plans():
    last = Path("/lab/run/tasks/7/last.txt")
    task = "which scrapers failed this week"
    assert codex_argv("investigate", task, Path("/repos/crawler"), last, MODEL) == [
        "exec", "--ignore-user-config", "--ignore-rules", "-c", 'model="gpt-6.1-terra"',
        "-c", 'model_reasoning_effort="medium"', "-s", "read-only", "--json", "-o", "/lab/run/tasks/7/last.txt",
        "-C", "/repos/crawler", f"{PREAMBLES['investigate']} {task}"]
    fix = codex_argv("fix", "the footer test", Path("/wt/webapp-9"), last, MODEL)
    assert fix[fix.index("-s") + 1] == "workspace-write" and fix[fix.index("-C") + 1] == "/wt/webapp-9"
    resume = codex_resume_argv(THREAD, "Yes.", "investigate", Path("/lab/run/tasks/7/last-2.txt"), MODEL)
    assert resume == [
        "exec", "resume", "--ignore-user-config", "--ignore-rules", "-c", 'sandbox_mode="read-only"',
        "-c", 'model="gpt-6.1-terra"', "--json", "-o", "/lab/run/tasks/7/last-2.txt", THREAD, "Yes."]
    assert 'sandbox_mode="workspace-write"' in codex_resume_argv(THREAD, "Yes.", "fix", last, MODEL)
    for argv in (fix, resume):
        assert not {"--last", "--worktree", "danger-full-access", "--dangerously-bypass-approvals-and-sandbox",
                    "--full-auto"} & set(argv)


def test_preambles_say_what_each_mode_may_do():
    assert PREAMBLES["investigate"].startswith("Read only") and "at most 5 sentences" in PREAMBLES["investigate"]
    assert PREAMBLES["report"].startswith("Read only") and "Markdown" in PREAMBLES["report"]
    assert "Do not commit" in PREAMBLES["fix"] and "this folder only" in PREAMBLES["fix"]


def test_step_lines_and_the_time_limit_phrase():
    assert claude_step("Read", {"file_path": "/x/app/newsletter_builder/builder.py"}) == "reading builder.py"
    assert claude_step("Grep", {"pattern": "newsletter"}) == "searching newsletter"
    assert claude_step("Edit", {"file_path": "/x/footer.py"}) == "editing footer.py"
    assert claude_step("Glob", {"pattern": "**/*.py"}) == "looking for **/*.py"
    assert claude_step("TodoWrite", None) == "using TodoWrite"
    assert len(claude_step("Grep", {"pattern": "x" * 200})) == 40
    assert codex_step("/bin/zsh -lc 'git log --oneline -5'") == "running git log"
    assert codex_step("/bin/zsh -lc 'wc -w < note.txt'") == "running wc -w"
    assert timed_out(WALL_CLOCK["investigate"]) == "ran over 15 minutes and was stopped"
    assert timed_out(WALL_CLOCK["fix"]) == "ran over 25 minutes and was stopped"


# Claude runs


def test_claude_run_replays_a_fixture_with_a_clean_start(tmp_path, repo, monkeypatch):
    for key in SECRETS:
        monkeypatch.setenv(key, "sk-test-not-real")
    exe, log = fake_cli(tmp_path, "claude", "ok")
    args = claude_argv("investigate", "why is the builder slow", SID, "beaver-7 Builder slow")

    async def scenario():
        seen = Seen()
        task_run = ClaudeRun(exe, repo, "investigate", args, **seen.callbacks())
        assert task_run.wall_clock == WALL_CLOCK["investigate"]
        assert await finish(task_run, seen) == [(True, "pong", "")]
        assert seen.sessions == [SID]
        assert seen.steps == ["reading builder.py"]  # the next two tool calls came within 5 s
        assert task_run.rate_limits == {"five_hour": 0.25, "seven_day": 0.50}
        assert task_run.result["num_turns"] == 1

    run(scenario)
    (started,) = entries(log)
    assert_clean_start(started, args, repo, exe)


def test_the_step_line_changes_at_most_once_per_5_seconds(tmp_path, repo):
    exe, _ = fake_cli(tmp_path, "claude", "ok")
    ticks = itertools.count(0, 6)

    async def scenario():
        seen = Seen()
        args = claude_argv("investigate", "why is the builder slow", SID, "n")
        await finish(ClaudeRun(exe, repo, "investigate", args, clock=lambda: next(ticks), **seen.callbacks()), seen)
        assert seen.steps == ["reading builder.py", "searching newsletter", "looking for **/*.py"]

    run(scenario)


def test_a_fix_run_passes_with_its_own_tools_and_mode(tmp_path, repo):
    exe, _ = fake_cli(tmp_path, "claude", "ok")

    async def scenario():
        seen = Seen()
        task_run = ClaudeRun(exe, repo, "fix", claude_argv("fix", "the footer test", SID, "n"), **seen.callbacks())
        assert task_run.wall_clock == WALL_CLOCK["fix"]
        assert await finish(task_run, seen) == [(True, "pong", "")]

    run(scenario)


@pytest.mark.parametrize("variant", ["bash", "mcp", "wrong_cwd", "haiku", "plan", "fix_flags"])
def test_the_launch_check_kills_the_run_before_any_work(tmp_path, repo, variant):
    exe, log = fake_cli(tmp_path, "claude", "ok" if variant == "fix_flags" else variant)
    # fix_flags: an investigation whose command line asks for the fix tools and mode
    args = claude_argv("fix" if variant == "fix_flags" else "investigate", "why is the builder slow", SID, "n")

    async def scenario():
        seen = Seen()
        assert await finish(ClaudeRun(exe, repo, "investigate", args, **seen.callbacks()), seen) == [
            (False, "", SAFETY)]
        assert seen.sessions == [] and seen.steps == []

    run(scenario)
    assert not [entry for entry in entries(log) if "worked" in entry]


def test_a_run_that_hits_its_step_limit_says_so(tmp_path, repo):
    exe, _ = fake_cli(tmp_path, "claude", "max_turns")

    async def scenario():
        seen = Seen()
        args = claude_argv("investigate", "why is the builder slow", SID, "n")
        assert await finish(ClaudeRun(exe, repo, "investigate", args, **seen.callbacks()), seen) == [
            (False, "", STEP_LIMIT)]

    run(scenario)


def test_a_hung_run_is_stopped_at_the_wall_clock_with_its_whole_group(tmp_path, repo):
    exe, log = fake_cli(tmp_path, "claude", "hang")  # it ignores SIGINT, so SIGTERM has to end it

    async def scenario():
        seen = Seen()
        args = claude_argv("investigate", "why is the builder slow", SID, "n")
        # long enough for the fake's Python to start and print init on a busy Mac
        task_run = ClaudeRun(exe, repo, "investigate", args, wall_clock=2.0, grace=0.3, **seen.callbacks())
        assert await finish(task_run, seen) == [(False, "", timed_out(2.0))]
        assert seen.sessions == [SID]

    run(scenario)
    child = next(entry["child"] for entry in entries(log) if "child" in entry)
    assert gone(child)


def test_stop_ends_a_running_task(tmp_path, repo):
    exe, log = fake_cli(tmp_path, "claude", "hang")

    async def scenario():
        seen = Seen()
        args = claude_argv("investigate", "why is the builder slow", SID, "n")
        task_run = ClaudeRun(exe, repo, "investigate", args, grace=0.3, **seen.callbacks())
        await task_run.start()
        while not seen.sessions:
            await asyncio.sleep(0.02)
        await task_run.stop()
        assert seen.results == [(False, "", STOPPED)]

    run(scenario)
    assert gone(next(entry["child"] for entry in entries(log) if "child" in entry))


def test_children_a_finished_run_leaves_behind_are_ended(tmp_path, repo):
    exe, log = fake_cli(tmp_path, "claude", "leaves_child")

    async def scenario():
        seen = Seen()
        args = claude_argv("investigate", "why is the builder slow", SID, "n")
        assert await finish(ClaudeRun(exe, repo, "investigate", args, **seen.callbacks()), seen) == [
            (True, "pong", "")]

    run(scenario)
    assert gone(next(entry["child"] for entry in entries(log) if "child" in entry))


def test_an_unknown_mode_is_refused(tmp_path, repo):
    exe, _ = fake_cli(tmp_path, "claude", "ok")
    seen = Seen()
    with pytest.raises(ValueError):
        ClaudeRun(exe, repo, "plan", [], **seen.callbacks())


# Codex runs


def test_codex_run_replays_a_fixture_with_a_clean_start(tmp_path, repo, monkeypatch):
    for key in SECRETS:
        monkeypatch.setenv(key, "sk-test-not-real")
    exe, log = fake_cli(tmp_path, "codex", "run1")
    args = codex_argv("investigate", "how many words are in note.txt", repo, tmp_path / "last.txt", MODEL)

    async def scenario():
        seen = Seen()
        task_run = CodexRun(exe, repo, "investigate", args, **seen.callbacks())
        assert await finish(task_run, seen) == [(True, "5", "")]
        assert seen.sessions == [THREAD] and task_run.thread_id == THREAD
        assert seen.steps == ["running wc -w"]
        assert task_run.usage["output_tokens"] == 91

    run(scenario)
    (started,) = entries(log)
    assert_clean_start(started, args, repo, exe)


def test_codex_answers_with_its_last_message(tmp_path, repo):
    exe, _ = fake_cli(tmp_path, "codex", "run3")
    args = codex_argv("investigate", "show note.txt", repo, tmp_path / "last.txt", MODEL)

    async def scenario():
        seen = Seen()
        assert await finish(CodexRun(exe, repo, "investigate", args, **seen.callbacks()), seen) == [
            (True, "```text\nhello from the beaver test\n```", "")]
        assert seen.steps == ["running cat note.txt"]  # 'sleep 12' came within 5 s

    run(scenario)


def test_codex_resume_sends_yes_and_a_busy_thread_sends_nothing(tmp_path, repo):
    args = codex_resume_argv(RESUMED, "Yes.", "investigate", tmp_path / "last-2.txt", MODEL)

    async def scenario(variant, expected, sessions):
        exe, _ = fake_cli(tmp_path, "codex", variant)
        seen = Seen()
        assert await finish(CodexRun(exe, repo, "investigate", args, **seen.callbacks()), seen) == expected
        assert seen.sessions == sessions

    run(lambda: scenario("run1", [(True, "5", "")], [RESUMED]))
    run(lambda: scenario("writer", [(False, "", BUSY)], []))
