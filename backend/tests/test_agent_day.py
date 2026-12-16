"""Today's agent time and tokens from the agents' own logs (agent_day.AgentDay)."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from unittest.mock import Mock

import agent_day
from agent_day import AgentDay, midnight


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def claude(ts, kind, text=None, stop=None):
    message = {"role": kind, "content": text if text is not None else [{"type": "tool_result", "content": "ok"}]}
    if stop:
        message["stop_reason"] = stop
    return {"type": kind, "timestamp": iso(ts), "message": message}


def write(path, *entries, mode="a"):
    with open(path, mode) as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def test_turns_from_prompt_to_reply_count_busy_time_agent_time_and_peak(tmp_path):
    now = midnight(time.time()) + 12 * 3600  # noon today
    claude_root, codex_root = tmp_path / "projects", tmp_path / "sessions"
    (claude_root / "p").mkdir(parents=True)
    a = claude_root / "p" / "a.jsonl"
    write(a, claude(now - 86400, "user", "yesterday's prompt"), claude(now - 86000, "assistant", "done", "end_turn"),  # yesterday
          claude(now - 3600, "user", "fix the login redirect"),            # 11:00 prompt
          claude(now - 3500, "user"),                                      # a tool result: same turn
          claude(now - 1800, "assistant", "Fixed.", "end_turn"),           # 11:30 done -> 30 min
          claude(now - 1200, "user", "now add a test"),                    # 11:40
          claude(now - 900, "user", [{"type": "text", "text": "[Request interrupted by user]"}]))  # 11:45 Esc -> 5 min
    b = claude_root / "p" / "b.jsonl"
    write(b, claude(now - 2400, "user", "review the PR"), claude(now - 600, "assistant", "LGTM", "end_turn"))  # 11:20-11:50
    day = time.localtime(now)
    folder = codex_root / f"{day.tm_year:04d}" / f"{day.tm_mon:02d}" / f"{day.tm_mday:02d}"
    folder.mkdir(parents=True)
    write(folder / "rollout-x.jsonl",
          {"timestamp": iso(now - 2000), "type": "event_msg", "payload": {"type": "task_started"}},
          {"timestamp": iso(now - 1000), "type": "event_msg", "payload": {"type": "task_complete"}})  # 11:26:40-11:43:20
    view = AgentDay(claude_root, codex_root, clock=lambda: now).refresh()
    # union: 11:00-11:50 = 3000 s; sum: 1800 + 300 + 1800 + 1000 = 4900 s; at 11:27-11:30 three run at once
    assert view == {"busy": 3000, "agents": 4900, "peak": 3, "tokens": 0}


def test_an_open_turn_counts_up_to_now_only_while_its_log_is_fresh(tmp_path):
    now = time.time()
    (tmp_path / "p").mkdir()
    log = tmp_path / "p" / "s.jsonl"
    write(log, claude(now - 600, "user", "investigate the slow page"))
    assert AgentDay(tmp_path, None, clock=lambda: now).refresh()["busy"] == 600  # still working: up to now
    later = now + agent_day.LIVE_SECONDS + 60
    assert AgentDay(tmp_path, None, clock=lambda: later).refresh()["busy"] == 0  # silent since: up to its last entry


def test_reads_only_appended_lines_and_finds_today_past_lines_longer_than_a_chunk(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_day, "CHUNK", 256)
    now = midnight(time.time()) + 10 * 3600
    (tmp_path / "p").mkdir()
    log = tmp_path / "p" / "s.jsonl"
    old = [claude(now - 86400 - i, "user", "x" * 300) for i in range(20)]  # yesterday, lines longer than a chunk
    write(log, *old, claude(now - 1000, "user", "today " + "y" * 600), claude(now - 400, "assistant", "ok", "end_turn"))
    day = AgentDay(tmp_path, None, clock=lambda: now)
    assert day.refresh()["busy"] == 600
    write(log, claude(now - 300, "user", "and one more"), claude(now - 100, "assistant", "done", "end_turn"))
    assert day.refresh()["busy"] == 800
    assert day.view()["busy"] == 800


def test_hours_split_todays_busy_time_by_local_hour_counting_overlaps_once(tmp_path):
    now = midnight(time.time()) + 12 * 3600  # noon today
    (tmp_path / "p").mkdir()
    a, b = tmp_path / "p" / "a.jsonl", tmp_path / "p" / "b.jsonl"
    at = lambda h, m: midnight(now) + h * 3600 + m * 60  # noqa: E731
    write(a, claude(at(8, 10), "user", "first task"), claude(at(8, 40), "assistant", "done", "end_turn"),  # 8:10-8:40
          claude(at(9, 50), "user", "second"), claude(at(10, 20), "assistant", "done", "end_turn"),       # 9:50-10:20
          claude(at(11, 45), "user", "still going"))                                                       # open: to noon
    write(b, claude(at(10, 0), "user", "in parallel"), claude(at(10, 30), "assistant", "ok", "end_turn"))  # 10:00-10:30
    os.utime(a, (now, now))  # written "just now" at the test's noon, whatever the real time is
    day = AgentDay(tmp_path, None, clock=lambda: now)
    assert day.hours() == [0] * 24  # nothing read yet
    view = day.refresh()
    hours = day.hours()
    assert len(hours) == 24 and hours[8:12] == [30, 10, 30, 15] and sum(hours) == sum(hours[8:12])
    assert sum(hours) * 60 == view["busy"]  # the same union as "busy": 9:50-10:30 counts once
    assert view == {"busy": 85 * 60, "agents": 105 * 60, "peak": 2, "tokens": 0}


def test_hours_follow_the_last_refresh_only(tmp_path):
    now = midnight(time.time()) + 15 * 3600
    (tmp_path / "p").mkdir()
    log = tmp_path / "p" / "s.jsonl"
    write(log, claude(now - 3 * 3600, "user", "go"), claude(now - 3 * 3600 + 1200, "assistant", "ok", "end_turn"))
    day = AgentDay(tmp_path, None, clock=lambda: now)
    day.refresh()
    assert day.hours()[12] == 20
    write(log, claude(now - 1800, "user", "more"), claude(now - 600, "assistant", "ok", "end_turn"))
    assert day.hours()[14] == 0  # not read yet
    day.refresh()
    assert day.hours()[14] == 20 and day.hours()[12] == 20


def reply(ts, mid):
    return {"timestamp": iso(ts), "type": "assistant", "message": {"id": mid, "usage": {
        "input_tokens": 30, "cache_creation_input_tokens": 50, "cache_read_input_tokens": 10**9, "output_tokens": 7}}}


def rollout(root, ts, name):
    folder = root / time.strftime("%Y/%m/%d", time.localtime(ts))
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"rollout-{name}.jsonl"


def meta(ts, sid, source="vscode"):
    return {"timestamp": iso(ts), "type": "session_meta", "payload": {"id": sid, "source": source}}


def total(ts, inputs, cached, outputs):
    usage = {"input_tokens": inputs, "cached_input_tokens": cached, "output_tokens": outputs,
             "total_tokens": inputs + outputs, "reasoning_output_tokens": outputs}
    return {"timestamp": iso(ts), "type": "event_msg", "payload": {"type": "token_count",
            "info": {"total_token_usage": usage}}}


def test_claude_counts_each_id_once_across_blocks_appends_and_forks(tmp_path):
    now = midnight(time.time()) + 3600
    day = AgentDay(tmp_path, None, clock=lambda: now)
    assert day.view()["tokens"] == 0
    path = tmp_path / "chat.jsonl"
    write(path, reply(now - 86400, "old"), reply(now, "a"), reply(now, "a"))
    assert day.refresh()["tokens"] == 87
    write(path, reply(now, "b"), reply(now, "a"))
    write(tmp_path / "fork.jsonl", reply(now, "a"))
    assert day.refresh()["tokens"] == day.view()["tokens"] == 174
    assert day.refresh()["tokens"] == 174
    write(path, reply(now, "c"), mode="w")  # truncated log, discard its old ids
    assert day.refresh()["tokens"] == 174


def test_time_and_tokens_share_the_same_read_including_a_split_last_line(tmp_path, monkeypatch):
    reads = []

    @contextmanager
    def traced(path, mode):
        with open(path, mode) as stream:
            reads.append(Mock(wraps=stream))
            yield reads[-1]

    monkeypatch.setattr(agent_day, "open", traced, raising=False)
    now = midnight(time.time()) + 3600
    path = tmp_path / "chat.jsonl"
    write(path, claude(now - 60, "user", "go"), reply(now, "a"))
    last = reply(now, "b")
    last["message"]["stop_reason"] = "end_turn"
    with path.open("a") as stream:
        stream.write(json.dumps(last))  # the newline hasn't arrived
    size = path.stat().st_size
    day = AgentDay(tmp_path, None, clock=lambda: now)
    assert day.refresh()["tokens"] == 87
    assert day.refresh()["tokens"] == 87
    assert len(reads) == 1
    reads[0].read.assert_called_once_with(size)
    with path.open("a") as stream:
        stream.write("\n")
    assert day.refresh() == {"busy": 60, "agents": 60, "peak": 1, "tokens": 174}
    assert len(reads) == 2
    reads[1].seek.assert_called_once_with(size)
    reads[1].read.assert_called_once_with(1)


def test_claude_skips_headless_and_lab_tokens_without_changing_turn_time(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_day, "CHUNK", 512)
    now = midnight(time.time()) + 3600
    old = now - 86400
    # On long sessions the first entry is outside the backwards search for today's turns.
    write(tmp_path / "script.jsonl", {**claude(old, "user", "start"), "entrypoint": "sdk-cli"},
          *[claude(old, "user", "older") for _ in range(30)],
          claude(now - 60, "user", "continue"), reply(now, "sdk"), claude(now, "assistant", "ok", "end_turn"))
    write(tmp_path / "helper.jsonl", {**claude(now, "user", "do it"), "turnOrigin": "sdk"}, reply(now, "helper"))
    write(tmp_path / "lab.jsonl", reply(now, "task"))
    write(tmp_path / "chat.jsonl", {**claude(old, "user", "start"), "turnOrigin": "human"},
          {**claude(old, "user", "follow up"), "turnOrigin": "sdk"}, reply(now, "chat"))
    day = AgentDay(tmp_path, None, clock=lambda: now)
    assert day.refresh(owns_claude=lambda sid: sid == "lab") == {"busy": 60, "agents": 60, "peak": 1, "tokens": 87}


def test_codex_counts_new_sessions_from_zero_and_resumed_ones_from_first_total_today(tmp_path):
    now = midnight(time.time()) + 3600
    old = now - 7 * 86400
    resumed = rollout(tmp_path, old, "resumed")
    write(resumed, meta(old, "resumed"), total(old, 9000, 5000, 200),
          {"timestamp": iso(now - 90), "type": "event_msg", "payload": {"type": "token_count", "info": None}},
          total(now - 60, 10000, 5500, 250))
    new = rollout(tmp_path, now, "new")
    write(new, meta(now, "new"), total(now, 1000, 800, 40), total(now, 1000, 800, 40))
    day = AgentDay(None, tmp_path, clock=lambda: now)
    assert day.refresh()["tokens"] == 240
    write(resumed, total(now, 11000, 6300, 260))  # 1000 - 800 + 10 new
    write(new, total(now, 1200, 900, 60))
    assert day.refresh()["tokens"] == 210 + 360
    assert day.refresh()["tokens"] == 570
    assert AgentDay(None, tmp_path, clock=lambda: now).refresh()["tokens"] == 570


def test_midnight_resets_both_sources_and_rebases_a_continuing_rollout(tmp_path):
    start = midnight(time.time())
    now = start - 60
    projects = tmp_path / "projects"
    projects.mkdir()
    chat = projects / "chat.jsonl"
    sessions = tmp_path / "sessions"
    path = rollout(sessions, now, "ongoing")
    day = AgentDay(projects, sessions, clock=lambda: now)
    write(chat, reply(now, "yesterday"))
    write(path, meta(now, "ongoing"), total(now, 1000, 500, 20))
    assert day.refresh()["tokens"] == 87 + 520
    now = start + 60
    write(path, total(start, 2000, 800, 40), total(now, 2200, 950, 50))
    assert day.refresh()["tokens"] == 60


def test_codex_skips_exec_subagents_and_lab_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_day, "CHUNK", 512)
    now = midnight(time.time()) + 3600
    old = now - 86400
    write(rollout(tmp_path, old, "exec"), meta(old, "exec", "exec"),
          *[total(old, 200, 0, 20) for _ in range(20)], total(now, 300, 0, 30), total(now, 400, 0, 40))
    for name, source in (("child", {"subagent": {"thread_spawn": {}}}), ("guardian", {"subagent": {"other": "guardian"}})):
        write(rollout(tmp_path, now, name), meta(now, name, source), meta(now, "parent"), total(now, 300, 0, 30))
    write(rollout(tmp_path, now, "lab"), meta(now, "task"), total(now, 300, 0, 30))
    write(rollout(tmp_path, now, "parent"), meta(now, "parent"), total(now, 100, 50, 10))
    day = AgentDay(None, tmp_path, clock=lambda: now)
    assert day.refresh(owns_thread=lambda sid: sid == "task")["tokens"] == 60
