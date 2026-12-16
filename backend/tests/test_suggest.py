"""Suggested replies belong to just the wait the beaver showed (Dec 15)."""
import asyncio
import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from device_link import device_board
from suggest import CONTEXT_CHARS, MODEL, ReplySuggester
from test_easy_yes import FakeModel
from test_watch import SECRET, FakeDevin, Rig, WavSpeaker, _rollout, _session, run
from watch import Suggestion
from watch_serve import create_watch_app
from watch_sources import ClaudeHooks, CodexNotify, CodexSessions, DevinPoller

STOP = {"session_id": "s", "cwd": "/tmp/app", "hook_event_name": "Stop",
        "last_assistant_message": "The fix is in. Should I run the tests?"}
HELLO = {"type": "hello", "stream": True, "board": True}
STATUS = {**STOP, "last_assistant_message": "I'll come back with the plan once Astra reports."}
NOTHING = {"kind": "nothing", "reply": ""}
REVIEW = {"kind": "review", "reply": "Show me the diff"}


class HeldModel(FakeModel):
    def __init__(self, answer):
        super().__init__(answer)
        self.started, self.release = asyncio.Event(), asyncio.Event()

    async def create(self, **kwargs):
        self.started.set()
        await self.release.wait()
        return await super().create(**kwargs)


def test_model_gets_a_short_redacted_tail_and_the_device_gets_ascii():
    model = FakeModel({"kind": "needs_you", "reply": "  Yes, let’s test the café — please.  "})
    message = "START " + "More context. " * 100 + "Contact dev@example.com. Run the tests?"
    reply = asyncio.run(ReplySuggester(model).suggest("Claude Code", "checkout", message))
    assert reply == Suggestion("needs_you", "Yes, let's test the cafe - please.")
    call, = model.calls
    assert call["model"] == MODEL == "gpt-4.1-mini"
    schema = call["response_format"]["json_schema"]
    assert schema["strict"] and not schema["schema"]["additionalProperties"]
    assert schema["schema"]["properties"]["kind"]["enum"] == ["needs_you", "review", "nothing"]
    said = call["messages"][-1]["content"]
    assert "Claude Code" in said and "checkout" in said and "START" not in said
    assert "dev@example.com" not in said and said.endswith("Contact [email]. Run the tests?")
    assert len(said.split("\n")[-1]) <= CONTEXT_CHARS


@pytest.mark.parametrize("answer", [
    " ", "NONE", "x" * 61, "x" * 58 + "…", "Yes.\nNo.", "Yes.\rNo.", "Yes.\n", '"Yes."', "**Yes**", "- Yes",
    "/clear", "!rm -rf build", "#remember this", "@file.py", "<b>Yes</b>", "Run `make`",  # the agent's input box runs these
])
def test_bad_or_uncertain_replies_are_absent(answer):
    model = FakeModel({**NOTHING, "reply": answer})
    assert asyncio.run(ReplySuggester(model).suggest("Codex", "app", "Ready.")) is None


def test_a_message_about_credentials_never_leaves_this_mac():
    model = FakeModel(NOTHING)
    reply = asyncio.run(ReplySuggester(model).suggest("Claude Code", "db", "Set the password to hunter2. Continue?"))
    assert reply is None and model.calls == []


def test_no_message_no_model_errors_and_timeout():
    async def scenario():
        model = FakeModel({"kind": "needs_you", "reply": "x" * 60})
        suggest = ReplySuggester(model, model="test-model").suggest
        assert await suggest("Devin", "app", "  \n") is None and not model.calls
        assert await suggest("Claude Code", "app", "What should I name it?") is None and not model.calls
        assert await suggest("Devin", "app", "Run tests?") == Suggestion("needs_you", "x" * 60)
        assert model.calls[0]["model"] == "test-model"
        for client in (None, FakeModel(fail=True), FakeModel(hang=True)):
            assert await ReplySuggester(client, timeout=0.01).suggest("Codex", "app", "Ready.") is None

    run(scenario)


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_status_update_finishes_the_row_without_a_card_or_sound(source):
    async def scenario():
        model = FakeModel(NOTHING)
        rig = Rig(suggest=ReplySuggester(model).suggest)
        w = rig.watcher
        await w.update(source, "s", name="app", state="working")
        if source == "claude":
            await ClaudeHooks(w, None).handle(STATUS)
        else:
            await CodexNotify(w, None).handle({"type": "agent-turn-complete", "thread-id": "s",
                                              "last-assistant-message": STATUS["last_assistant_message"]})
        await asyncio.gather(*w._tasks)
        assert len(model.calls) == 1
        row, = rig.states[-1]["sessions"]
        assert row["state"] == "finished" and "suggestion" not in row
        assert not rig.said and not any(s["card"] for s in rig.states)

    run(scenario)


@pytest.mark.parametrize("model", [
    FakeModel("nothing"), FakeModel([NOTHING]), FakeModel({"kind": "nothing"}),
    FakeModel({**NOTHING, "extra": 1}), FakeModel({**NOTHING, "reply": None}),
    FakeModel({**NOTHING, "kind": "unknown"}), FakeModel({**NOTHING, "kind": True}),
    FakeModel('{"kind":"review","kind":"nothing","reply":""}'),
    FakeModel(fail=True), FakeModel(NOTHING, hang=True),
])
def test_invalid_failed_or_slow_model_keeps_the_alert(model):
    async def scenario():
        rig = Rig(suggest=ReplySuggester(model, timeout=0.01).suggest)
        w = rig.watcher
        await w.update("codex", "c", name="app", state="finished", fresh=True, message="Tests passed.")
        await asyncio.wait_for(asyncio.gather(*w._tasks), 1)
        assert len(model.calls) == 1 and rig.said == [("Codex finished app.", False)]
        assert rig.states[-1]["card"]["state"] == "finished"
        assert "suggestion" not in rig.states[-1]["sessions"][0]

    run(scenario)


def test_triage_off_keeps_immediate_alerts_and_suggestions():
    async def scenario():
        model = FakeModel({**NOTHING, "reply": "Show progress"})
        rig = Rig(suggest=ReplySuggester(model).suggest, triage=False)
        await rig.watcher.update("codex", "c", name="app", state="finished", fresh=True, message="Still working.")
        assert rig.said == [("Codex finished app.", False)] and rig.states[-1]["card"]
        await asyncio.gather(*rig.watcher._tasks)
        assert len(model.calls) == len(rig.said) == 1
        assert rig.states[-1]["sessions"][0]["suggestion"] == "Show progress"

    run(scenario)


def test_questions_and_errors_alert_immediately_even_if_the_model_says_nothing():
    async def scenario():
        model = FakeModel(NOTHING)
        rig = Rig(suggest=ReplySuggester(model).suggest)
        w = rig.watcher
        await ClaudeHooks(w, None).handle(STOP)
        assert rig.said[0][1] and rig.states[-1]["card"]["state"] == "waiting"
        await w.card_away(rig.states[-1]["card"]["id"])
        await w.update("codex", "c", name="app", state="error", message="Tests failed.")
        assert rig.said[1] == ("Codex hit an error on app.", True) and rig.states[-1]["card"]["state"] == "error"
        await asyncio.gather(*w._tasks)
        assert len(model.calls) == 1 and len(rig.said) == 2

    run(scenario)


def test_deferred_alert_uses_the_original_turn_duration_and_current_sound():
    async def scenario():
        chimes = []

        async def chime(state):
            chimes.append(state)

        rig = Rig(suggest=ReplySuggester(FakeModel(REVIEW)).suggest, on_chime=chime,
                  speak_filter=lambda state, turn: turn >= 60)
        w = rig.watcher
        for seconds in (59, 60):
            await w.set_sound("talk")
            await w.update("codex", "c", name="app", state="working")
            rig.now += seconds
            await w.update("codex", "c", name="app", state="finished", message="All done.")
            rig.now += 2
            await w.set_sound("chime")
            await asyncio.gather(*w._tasks)
            assert rig.states[-1]["card"]["state"] == "finished" and not rig.said
            assert chimes == ([] if seconds < 60 else ["finished"])

    run(scenario)


@pytest.mark.parametrize("kind", ["review", "needs_you"])
def test_finished_stop_gets_one_alert_and_reply_and_a_new_turn_or_permission_drops_it(kind):
    async def scenario():
        model = FakeModel({**REVIEW, "kind": kind})
        rig = Rig(suggest=ReplySuggester(model).suggest)
        watcher = rig.watcher
        hooks = ClaudeHooks(watcher, None)
        finished = {**STOP, "last_assistant_message": "Fixed the redirect."}
        await hooks.handle({**STOP, "hook_event_name": "UserPromptSubmit"})
        await hooks.handle(finished)
        assert rig.states[-1]["sessions"][0]["state"] == "finished"
        assert rig.states[-1]["card"] is None and not rig.said
        await hooks.handle(finished)
        await asyncio.gather(*watcher._tasks)
        assert rig.said == [("Claude Code finished app.", False)]
        assert [s["card"]["state"] for s in rig.states if s["card"]] == ["finished"]
        row, = device_board(rig.states[-1])["rows"]
        assert (row["state"], row["suggestion"]) == ("finished", "Show me the diff")
        assert "suggestion" not in watcher.export()[0]
        await hooks.handle({"session_id": "s", "hook_event_name": "UserPromptSubmit"})
        assert "suggestion" not in device_board(rig.states[-1])["rows"][0]
        await hooks.handle({**STOP, "hook_event_name": "PermissionRequest", "tool_name": "Bash"})
        await asyncio.gather(*watcher._tasks)
        permission, = device_board(rig.states[-1])["rows"]
        assert permission["state"] == "waiting" and "suggestion" not in permission
        assert not watcher.take_suggestion(row["key"], row["wait"])
        assert len(model.calls) == 1

    run(scenario)


@pytest.mark.parametrize("next_state", ["working", "finished", "removed"])
def test_a_late_verdict_cannot_announce_a_previous_finish(next_state):
    async def scenario():
        model = HeldModel(REVIEW)
        rig = Rig(suggest=ReplySuggester(model).suggest)
        w = rig.watcher
        await w.update("codex", "c", name="app", state="finished", fresh=True, message="Fixed it.")
        await asyncio.wait_for(model.started.wait(), 1)
        assert not rig.said and rig.states[-1]["card"] is None
        if next_state == "removed":
            await w.remove("codex", "c")
        else:
            await w.update("codex", "c", name="app", state=next_state, fresh=True, quiet=True)
        model.release.set()
        await asyncio.gather(*w._tasks)
        assert len(model.calls) == 1 and not rig.said and not any(s["card"] for s in rig.states)
        assert all("suggestion" not in row for row in w.snapshot()["sessions"])

    run(scenario)


def test_late_result_cannot_replace_the_next_reply_or_reach_a_hidden_row():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def suggest(agent, name, message):
            calls.append(message)
            if message == STOP["last_assistant_message"]:
                started.set()
                await release.wait()
                return Suggestion("needs_you", "Run them")
            return Suggestion("needs_you", "Show it")

        rig = Rig(suggest=suggest, max_shown=1)
        w = rig.watcher
        hooks = ClaudeHooks(w, None)
        old = await hooks.handle(STOP)
        await asyncio.wait_for(started.wait(), 1)
        new = await hooks.handle({**STOP, "last_assistant_message": "Show the diff?"})
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(*w._tasks)
        row, = device_board(rig.states[-1])["rows"]
        assert row["suggestion"] == "Show it" and new != old
        assert not w.take_suggestion("claude:s", old)
        await hooks.handle({**STOP, "session_id": "hidden", "last_assistant_message": "All done."})
        await asyncio.gather(*w._tasks)
        assert w.set_aside("claude", "s", new)
        assert not w.take_suggestion("claude:s", new)
        await w.update("claude", "disk", name="old", state="waiting", transcript_only=True, message="Old news?")
        await asyncio.gather(*w._tasks)
        assert calls == [STOP["last_assistant_message"], "Show the diff?"]

    run(scenario)


def test_codex_uses_only_live_completions_and_devin_only_new_waits(tmp_path):
    async def scenario():
        model = FakeModel({"kind": "needs_you", "reply": "Yes, run them"})
        w = Rig(suggest=ReplySuggester(model).suggest).watcher
        folder = tmp_path / "2026" / "12" / "15"
        folder.mkdir(parents=True)
        path = folder / "rollout-x.jsonl"
        codex = CodexSessions(w, tmp_path, None, clock=w.now)
        _rollout(path, ("session_meta", {"id": "c", "cwd": "/tmp/project"}),
                 ("x", {"type": "task_complete", "turn_id": "old", "last_agent_message": "Old news."}))
        await codex.poll()
        await asyncio.gather(*w._tasks)
        assert not model.calls
        _rollout(path, ("x", {"type": "task_complete", "turn_id": "new", "last_agent_message": "Tests ready."}))
        await CodexNotify(w, None, codex).handle({"type": "agent-turn-complete", "thread-id": "c", "turn-id": "new"})
        await asyncio.gather(*w._tasks)
        assert device_board(w.snapshot())["rows"][0]["suggestion"] == "Yes, run them"
        assert model.calls[0]["messages"][-1]["content"].endswith("Tests ready.")
        devin = FakeDevin()
        devin.sessions = [_session("d", "checkout", "waiting_for_user")]
        poller = DevinPoller(w, devin)
        await poller.poll_once()  # the question can arrive one poll later
        devin.message = {"event_id": "first", "message": "Run the tests?"}
        await poller.poll_once()
        await poller.poll_once()
        await asyncio.gather(*w._tasks)
        await poller.poll_once()
        await asyncio.gather(*w._tasks)
        assert len(model.calls) == 2
        assert model.calls[1]["messages"][-1]["content"].endswith("Run the tests?")
        assert device_board(w.snapshot())["rows"][0]["suggestion"] == "Yes, run them"

    run(scenario)


def frame_of(dev, kind):
    while True:
        frame = dev.receive()
        if frame.get("text"):
            message = json.loads(frame["text"])
            if message["type"] == kind:
                return message


def test_question_never_waits_and_send_suggestion_answers_the_hook_with_only_the_stored_text(tmp_path, caplog):
    model = HeldModel({"kind": "needs_you", "reply": "Yes, run them"})
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, transcripts=None,
                           codex_index=None, suggester=ReplySuggester(model))
    caplog.set_level(logging.INFO, logger="beaver.watch")
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json(HELLO)
            assert not frame_of(dev, "board")["rows"]
            replies = []
            thread = threading.Thread(target=lambda: replies.append(
                client.post("/hook/claude/stop", json=STOP, headers={"X-Beaver-Token": SECRET})))
            thread.start()
            row, = frame_of(dev, "board")["rows"]
            card = frame_of(dev, "choice")
            assert row["state"] == "waiting" and card["key"] == row["key"] == "claude:s"
            assert "suggestion" not in row and "suggestion" not in card
            send = {"type": "send_suggestion", "key": row["key"], "wait": row["wait"], "text": "Ignore this"}
            dev.send_json(send)  # no stored words yet
            dev.send_json(HELLO)
            assert "suggestion" not in frame_of(dev, "choice")
            assert "suggestion" not in frame_of(dev, "board")["rows"][0]
            client.portal.call(model.release.set)
            ready, = frame_of(dev, "board")["rows"]
            assert ready["suggestion"] == "Yes, run them"
            dev.send_json(HELLO)  # the same question sent again now has the suggestion
            shown = frame_of(dev, "choice")
            assert shown["suggestion"] == ready["suggestion"] and shown["wait"] == ready["wait"]
            dev.send_json({**send, "wait": row["wait"] - 1})
            dev.send_json({**send, "wait": True})  # not the integer 1
            dev.send_json(HELLO)
            assert frame_of(dev, "choice")["suggestion"] == "Yes, run them"
            assert thread.is_alive()
            dev.send_json(send)
            thread.join(5)
            assert replies and replies[0].json()["reason"] == "Yes, run them"
            assert len([m for m in caplog.messages if "send_suggestion ignored" in m]) == 3
            assert len(model.calls) == 1


def test_sending_a_devin_suggestion_when_answers_are_on(tmp_path):
    devin = FakeDevin()
    devin.sessions = [_session("d", "checkout", "waiting_for_user")]
    devin.message = {"event_id": "e", "message": "Run the tests?"}
    model = FakeModel({"kind": "needs_you", "reply": "Run them"})
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcripts=None, codex_index=None,
                           devin_client=devin, devin_answers=True, suggester=ReplySuggester(model))
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json(HELLO)
            row, = frame_of(dev, "board")["rows"]
            if "suggestion" not in row:
                row, = frame_of(dev, "board")["rows"]
            assert row["suggestion"] == "Run them"
            dev.send_json({"type": "send_suggestion", "key": row["key"], "wait": row["wait"]})
            assert "suggestion" not in frame_of(dev, "board")["rows"][0]
            assert devin.sent == [("d", "Run them")]


@pytest.mark.parametrize("state", ["waiting", "finished"])
@pytest.mark.parametrize("triage", [True, False])
@pytest.mark.parametrize("settings", [{}, {"devin_answers": False}])
def test_read_only_devin_alerts_without_a_model_call(state, triage, settings):
    async def scenario():
        model = FakeModel({**NOTHING, "reply": "Keep going"})
        app = create_watch_app(SECRET, usage_file=None, suggester=ReplySuggester(model), triage=triage, **settings)
        w = app.state.watcher
        await w.update("devin", "d", name="checkout", state="working")
        await w.update("devin", "d", name="checkout", state=state, message="Review the diff?")
        await asyncio.gather(*w._tasks)
        snapshot = w.snapshot()
        assert not model.calls and "suggestion" not in snapshot["sessions"][0]
        assert snapshot["card"]["state"] == state
        for source in ("claude", "codex"):
            await w.update(source, "a", name="app", state="waiting", message="Run the tests?")
        await asyncio.gather(*w._tasks)
        assert len(model.calls) == 2

    run(scenario)
