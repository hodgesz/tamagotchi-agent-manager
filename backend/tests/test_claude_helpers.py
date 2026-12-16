"""Helpers inside a Claude Code chat (Agent tool, workflows, background agents) send hook events with the chat's
session id plus an agent_id. They must not keep a chat that already answered spinning."""
from __future__ import annotations

import json

from test_watch import Rig, run
from watch_sources import ClaudeHooks

BASE = {"session_id": "s1", "cwd": "/Users/me/code/webapp"}


def event(name, agent=None, **extra):
    payload = {**BASE, "hook_event_name": name, **extra}
    if agent:
        payload["agent_id"] = agent
    return payload


def test_background_helpers_do_not_restart_a_chat_that_answered():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("PostToolUse", agent="a1", tool_name="Read"))  # a helper inside the running turn
        assert rig.watcher.state_of("claude", "s1") == "working"
        await hooks.handle(event("Stop", last_assistant_message="Started the build in the background."))
        assert rig.watcher.state_of("claude", "s1") == "finished"
        said = len(rig.said)
        for _ in range(3):  # the background build keeps working after the reply
            await hooks.handle(event("PostToolUse", agent="a2", tool_name="Edit"))
        await hooks.handle(event("Stop", agent="a2", last_assistant_message="Should I go on?"))  # a helper's own end
        assert rig.watcher.state_of("claude", "s1") == "finished" and len(rig.said) == said
        await hooks.handle(event("PostToolUse", tool_name="Bash"))  # the chat itself picks up again
        assert rig.watcher.state_of("claude", "s1") == "working"

    run(scenario)


def test_a_helper_does_not_hide_that_the_chat_needs_you_and_vice_versa():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("PermissionRequest", tool_name="Bash"))  # the chat asks
        await hooks.handle(event("PostToolUse", agent="a1", tool_name="Read"))  # a helper keeps reading
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        await hooks.handle(event("PostToolUse", tool_name="Bash"))  # you said yes
        assert rig.watcher.state_of("claude", "s1") == "working"
        await hooks.handle(event("PermissionRequest", agent="a1", tool_name="Write"))  # now a helper asks
        await hooks.handle(event("PostToolUse", tool_name="Grep"))  # the chat goes on meanwhile
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        await hooks.handle(event("Stop", last_assistant_message="Done here."))  # the chat answered; the helper still asks
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        said = len(rig.said)
        await hooks.handle(event("PostToolUse", agent="a1", tool_name="Write"))  # you answered the helper
        assert rig.watcher.state_of("claude", "s1") == "finished" and len(rig.said) == said  # no second "finished"

    run(scenario)


def test_a_permission_prompt_dismissed_with_esc_stops_asking(tmp_path):
    async def scenario():
        rig = Rig()
        root = tmp_path / "projects"
        (root / "p").mkdir(parents=True)
        log = root / "p" / "s1.jsonl"
        log.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "deploy it"}}) + "\n")
        hooks = ClaudeHooks(rig.watcher, root)
        await hooks.handle(event("UserPromptSubmit", transcript_path=str(log)))
        await hooks.handle(event("PermissionRequest", tool_name="Bash", transcript_path=str(log)))
        rig.now += 30
        await hooks.reconcile(quiet_for=20)
        assert rig.watcher.state_of("claude", "s1") == "waiting"  # still a live prompt
        with open(log, "a") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": [
                {"type": "text", "text": "[Request interrupted by user for tool use]"}]}}) + "\n")
        said = len(rig.said)
        await hooks.reconcile(quiet_for=20)
        assert rig.watcher.state_of("claude", "s1") == "finished" and len(rig.said) == said
        await hooks.handle(event("PostToolUse", agent="a1", tool_name="Read"))  # a straggler from a helper
        assert rig.watcher.state_of("claude", "s1") == "finished"

    run(scenario)


def test_a_question_at_the_end_still_waits_for_your_next_prompt(tmp_path):
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("Stop", last_assistant_message="Fixed it. Should I commit?"))
        await hooks.handle(event("PostToolUse", agent="a1", tool_name="Read"))
        rig.now += 60
        await hooks.reconcile(quiet_for=20)
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        await hooks.handle(event("UserPromptSubmit"))
        assert rig.watcher.state_of("claude", "s1") == "working"

    run(scenario)


def test_a_helper_whose_approved_command_failed_no_longer_keeps_the_chat_waiting():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("PermissionRequest", agent="a1", tool_name="Bash"))
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        await hooks.handle(event("PostToolUseFailure", agent="a1", tool_name="Bash", error="Exit code 1"))
        assert rig.watcher.state_of("claude", "s1") == "working"

    run(scenario)


def test_a_helper_that_ends_while_it_asks_lets_the_chat_go_without_a_word():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("PermissionRequest", agent="a1", tool_name="Write"))
        await hooks.handle(event("Stop", last_assistant_message="Done here."))  # the chat answered; the helper asks
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        said = len(rig.said)
        await hooks.handle(event("SubagentStop", agent="a2"))  # a helper that asked nothing: no change
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        await hooks.handle(event("SubagentStop", agent="a1"))
        assert rig.watcher.state_of("claude", "s1") == "finished" and len(rig.said) == said
        await hooks.handle(event("UserPromptSubmit"))
        assert rig.watcher.state_of("claude", "s1") == "working"

    run(scenario)


def test_a_new_prompt_while_a_helper_asks_keeps_the_wait_and_its_end_shows_the_turn_working():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("PermissionRequest", agent="a1", tool_name="Write"))
        await hooks.handle(event("Stop", last_assistant_message="Done here."))
        await hooks.handle(event("UserPromptSubmit"))  # you typed again; the helper's question is still open
        assert rig.watcher.state_of("claude", "s1") == "waiting"
        await hooks.handle(event("SubagentStop", agent="a1"))
        assert rig.watcher.state_of("claude", "s1") == "working"  # the turn you started is running

    run(scenario)


def test_hiding_a_stuck_wait_lets_the_chat_show_working_on_its_next_prompt():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("PermissionRequest", agent="a1", tool_name="Write"))  # never resolved by any hook
        await hooks.handle(event("Stop", last_assistant_message="Done here."))
        assert rig.watcher.set_aside("claude", "s1", rig.watcher.session("claude", "s1").wait)
        hooks.forget_waits("s1")
        assert rig.watcher.snapshot()["sessions"] == []
        await hooks.handle(event("UserPromptSubmit"))
        assert rig.watcher.state_of("claude", "s1") == "working" and rig.watcher.snapshot()["sessions"]

    run(scenario)


def test_after_a_hide_a_closing_question_or_a_finish_is_announced_as_usual():
    async def scenario():
        rig = Rig()
        hooks = ClaudeHooks(rig.watcher, None)
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("PermissionRequest", agent="a1", tool_name="Write"))
        assert rig.watcher.set_aside("claude", "s1", rig.watcher.session("claude", "s1").wait)
        hooks.forget_waits("s1")
        await hooks.handle(event("Stop", last_assistant_message="Should I also update the docs?"))
        assert rig.watcher.snapshot()["sessions"][0]["state"] == "waiting"
        assert rig.said[-1][0].endswith("Should I also update the docs?")
        assert rig.watcher.set_aside("claude", "s1", rig.watcher.session("claude", "s1").wait)
        hooks.forget_waits("s1")
        await hooks.handle(event("UserPromptSubmit"))
        await hooks.handle(event("Stop", last_assistant_message="Updated the docs."))
        assert rig.watcher.state_of("claude", "s1") == "finished" and rig.said[-1][0].startswith("Claude Code finished")

    run(scenario)
