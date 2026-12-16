import json
import shutil
import time
from dataclasses import asdict

import pytest

from task_store import ENDED, NEXT, STATES, TaskStore

NOON = time.mktime((2026, 12, 1, 12, 0, 0, 0, 0, -1))  # local noon, so day edges follow the machine's time zone
MIDNIGHT = time.mktime((2026, 12, 2, 0, 0, 0, 0, 0, -1))


class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now


def make(tmp_path, clock):
    return TaskStore(tmp_path / "run" / "tasks", clock=clock)


def propose(store, agent="claude", mode="investigate", alias="webapp"):
    return store.new(agent, mode, alias, "/repo", "why the invites bounced", "find out why the invites bounced",
                     f"new task, {agent}, {mode} {alias}, why the invites bounced")


def start(store, agent="claude", mode="investigate", alias="webapp"):
    task = propose(store, agent, mode, alias)
    store.set_state(task, "confirmed")
    store.set_state(task, "starting")
    return store.set_state(task, "running")


def ledger(tmp_path):
    return [json.loads(line) for line in (tmp_path / "run" / "tasks.jsonl").read_text().splitlines()]


def test_every_state_is_either_open_or_ended():
    assert set(NEXT) | set(ENDED) == set(STATES) and not set(NEXT) & set(ENDED)


def test_ids_go_up_and_are_never_reused_across_restarts(tmp_path):
    clock = Clock()
    store = make(tmp_path, clock)
    assert [propose(store).id, propose(store).id] == [1, 2]
    again = make(tmp_path, clock)
    assert again.get(2).title == "why the invites bounced" and [t.id for t in again.all()] == [1, 2]
    assert propose(again).id == 3
    shutil.rmtree(tmp_path / "run" / "tasks" / "3")  # a cleaned-up folder: the ledger still remembers the id
    assert propose(make(tmp_path, clock)).id == 4


def test_save_writes_the_whole_file_and_one_ledger_line(tmp_path):
    clock = Clock()
    store = make(tmp_path, clock)
    task = propose(store, agent="codex", mode="fix", alias="crawler")
    clock.now += 5
    store.set_state(task, "confirmed")
    folder = tmp_path / "run" / "tasks" / "1"
    assert json.loads((folder / "task.json").read_text()) == asdict(task)
    assert [p.name for p in folder.iterdir()] == ["task.json"]  # the temp file is gone
    lines = ledger(tmp_path)
    assert [line["state"] for line in lines] == ["proposed", "confirmed"]
    assert lines[-1] == {"at": NOON + 5, "id": 1, "agent": "codex", "mode": "fix", "alias": "crawler",
                         "state": "confirmed", "started": None, "finished": None}


def test_the_lifecycle_stamps_times_from_the_clock_and_keeps_the_fields(tmp_path):
    clock = Clock()
    store = make(tmp_path, clock)
    task = propose(store)
    assert (task.state, task.created, task.started, task.finished) == ("proposed", NOON, None, None)
    clock.now += 10
    store.set_state(task, "confirmed")
    clock.now += 1
    store.set_state(task, "starting", session_id="5f0c", worktree={"path": "/w/7", "branch": "beaver/7", "base": "abc"})
    store.set_state(task, "running", step="reading builder.py")
    clock.now += 60
    store.set_state(task, "waiting", question="Should I run the tests again?")
    store.set_state(task, "running", question="")  # the question was answered
    clock.now += 30
    store.set_state(task, "finished", result="Six routes have no auth check.")
    saved = make(tmp_path, clock).get(task.id)
    assert (saved.started, saved.finished) == (NOON + 11, NOON + 101)
    assert (saved.session_id, saved.step, saved.result, saved.question) == (
        "5f0c", "reading builder.py", "Six routes have no auth check.", "")
    assert saved.worktree == {"path": "/w/7", "branch": "beaver/7", "base": "abc"}


def test_a_move_the_lifecycle_does_not_allow_changes_nothing(tmp_path):
    store = make(tmp_path, Clock())
    task = propose(store)
    with pytest.raises(ValueError):
        store.set_state(task, "running")  # never without a hold
    with pytest.raises(TypeError):
        store.set_state(task, "confirmed", pid=4242)
    with pytest.raises(TypeError):
        store.set_state(task, "confirmed", id=9)
    assert (task.state, task.id, len(ledger(tmp_path))) == ("proposed", 1, 1)
    store.set_state(task, "expired")
    for state in STATES:
        with pytest.raises(ValueError):
            store.set_state(task, state)  # an ended task never moves again
    assert task.state == "expired" and task.finished == NOON


def test_active_is_starting_running_and_waiting(tmp_path):
    store = make(tmp_path, Clock())
    propose(store)
    confirmed, starting, running, waiting, finished = (propose(store) for _ in range(5))
    store.set_state(confirmed, "confirmed")
    for task in (starting, running, waiting, finished):
        store.set_state(task, "confirmed")
        store.set_state(task, "starting")
    for task in (running, waiting, finished):
        store.set_state(task, "running")
    store.set_state(waiting, "waiting")
    store.set_state(finished, "finished")
    assert [t.id for t in store.active()] == [starting.id, running.id, waiting.id]


def test_one_task_per_agent_and_two_overall(tmp_path):
    store = make(tmp_path, Clock())
    claude = start(store, "claude")
    busy = (False, "Claude Code is busy with task 1. Nothing started.")
    assert store.can_start("claude", "investigate", "crawler") == busy
    assert store.can_start("codex", "investigate", "crawler") == (True, "")
    start(store, "codex")
    assert store.can_start("devin", "report", "crawler") == (False, "2 tasks are running already. Nothing started.")
    store.set_state(claude, "waiting", question="Should I commit these changes?")
    assert store.can_start("devin", "report", "crawler")[0] is False  # a waiting task still holds its place
    store.set_state(claude, "finished")
    assert store.can_start("devin", "report", "crawler") == (True, "")
    assert store.can_start("claude", "investigate", "crawler") == (True, "")


def test_one_fix_per_repo(tmp_path):
    store = make(tmp_path, Clock())
    start(store, "claude", "fix", "webapp")
    assert store.can_start("codex", "fix", "webapp") == (False, "Task 1 is already fixing webapp. Nothing started.")
    assert store.can_start("codex", "fix", "crawler") == (True, "")
    assert store.can_start("codex", "investigate", "webapp") == (True, "")


def test_ten_local_tasks_a_day_counted_from_the_ledger(tmp_path):
    clock = Clock(MIDNIGHT - 13 * 3600)
    store = make(tmp_path, clock)
    for _ in range(3):  # cards that expired never started, so they do not count
        store.set_state(propose(store), "expired")
    for n in range(10):
        clock.now += 60
        store.set_state(start(store, "claude" if n % 2 else "codex"), "finished")
    refused = (False, "Today's 10 local tasks are used up. Nothing started.")
    assert store.can_start("claude", "investigate", "webapp") == refused
    assert store.can_start("codex", "report", "crawler") == refused
    assert store.can_start("devin", "investigate", "mail service") == (True, "")
    shutil.rmtree(tmp_path / "run" / "tasks")  # the folders are gone; the ledger still counts them
    assert make(tmp_path, clock).can_start("claude", "investigate", "webapp") == refused
    clock.now = MIDNIGHT + 60
    assert make(tmp_path, clock).can_start("claude", "investigate", "webapp") == (True, "")


def test_a_task_counts_for_the_day_it_started(tmp_path):
    clock = Clock(MIDNIGHT - 120)
    store = make(tmp_path, clock)
    late, *others = (start(store, "devin") for _ in range(3))
    for task in others:
        store.set_state(task, "finished")
    clock.now = MIDNIGHT + 60
    store.set_state(late, "finished")  # it ends after midnight, but it started the day before
    assert store.can_start("devin", "investigate", "crawler") == (True, "")


def test_three_devin_tasks_a_day(tmp_path):
    store = make(tmp_path, Clock())
    for _ in range(3):
        store.set_state(start(store, "devin", "investigate", "mail service"), "finished")
    for _ in range(4):
        store.set_state(start(store, "claude"), "finished")
    used_up = (False, "Devin already ran 3 tasks today. Nothing started.")
    assert store.can_start("devin", "investigate", "crawler") == used_up
    assert store.can_start("codex", "investigate", "crawler") == (True, "")


def test_restart_closes_what_the_last_run_left_open(tmp_path):
    clock = Clock()
    store = make(tmp_path, clock)
    proposed, confirmed, starting, running, waiting, done = (propose(store) for _ in range(6))
    for task in (confirmed, starting, running, waiting, done):
        store.set_state(task, "confirmed")
    for task in (starting, running, waiting, done):
        store.set_state(task, "starting")
    for task in (running, waiting, done):
        store.set_state(task, "running")
    store.set_state(waiting, "waiting", question="Should I commit these changes?")
    store.set_state(done, "finished", result="All good.")
    clock.now += 300
    restarted = make(tmp_path, clock)
    assert [t.id for t in restarted.mark_interrupted()] == [confirmed.id, starting.id, running.id, waiting.id]
    after = make(tmp_path, clock)
    states = {t.id: (t.state, t.finished, t.failure) for t in after.all()}
    assert states[proposed.id] == ("expired", NOON + 300, "")
    assert states[running.id] == ("interrupted", NOON + 300, "Task 4 was interrupted when the lab restarted.")
    assert states[done.id] == ("finished", NOON, "")
    assert after.active() == [] and after.get(waiting.id).question == "Should I commit these changes?"
    assert after.mark_interrupted() == []


def test_a_line_cut_short_by_a_crash_is_skipped_and_the_next_line_stays_whole(tmp_path):
    clock = Clock()
    store = make(tmp_path, clock)
    store.set_state(start(store), "finished")
    with (tmp_path / "run" / "tasks.jsonl").open("a") as file:
        file.write('{"id": 1, "sta')
    (tmp_path / "run" / "tasks" / "7").mkdir()
    (tmp_path / "run" / "tasks" / "7" / "task.json").write_text("{not json")
    again = make(tmp_path, clock)
    assert [t.id for t in again.all()] == [1] and again.get(1).state == "finished"
    assert propose(again).id == 8  # the broken folder still keeps id 7
    assert make(tmp_path, clock).get(8).state == "proposed"
    lines = (tmp_path / "run" / "tasks.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["id"] == 8
