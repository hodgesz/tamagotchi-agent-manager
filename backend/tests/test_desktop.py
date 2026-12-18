"""The floating beaver uses the same hooks, board and decision cards as the device."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import watch_serve
from device_link import BOARD_ROWS
from watch_serve import create_watch_app

SECRET = "desktop-test-secret"
HEADERS = {"X-Beaver-Token": SECRET}
SID = "12345678-abcd-4567-abcd-123456789abc"


def test_desktop_serves_only_its_files():
    with TestClient(create_watch_app(SECRET, usage_file=None)) as client:
        for name in ("", "/desktop.js", "/desktop.css", "/lock-screen.png", "/needs-you.png"):
            response = client.get(f"/desktop{name}?token={SECRET}")
            assert response.status_code == 200 and response.content
            assert SECRET.encode() not in response.content
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["referrer-policy"] == "no-referrer"
        for name in ("unknown.js", "agents.png", "index.html"):
            assert client.get(f"/desktop/{name}").status_code == 404
        assert client.get("/desktop", headers={"Forwarded": "for=example"}).status_code == 404


def next_frame(dev, kind):
    while True:
        frame = dev.receive_json()
        if frame["type"] == kind:
            return frame


@pytest.fixture
def board(monkeypatch):
    monkeypatch.setattr(watch_serve, "ANSWER_SECONDS", 5)
    app = create_watch_app(SECRET, usage_file=None, approvals=True, approval_seconds=5)
    with TestClient(app) as client, client.websocket_connect(f"/ws?token={SECRET}") as dev, ThreadPoolExecutor() as pool:
        dev.send_json({"type": "hello", "stream": True, "board": True})
        next_frame(dev, "board")
        yield client, dev, pool


STOP = {"hook_event_name": "Stop", "session_id": SID, "last_assistant_message": "Should I commit?"}


def test_finished_card_keeps_its_own_key_and_project_even_below_the_last_visible_row(board):
    client, dev, _ = board
    for i in range(BOARD_ROWS):
        event = {"hook_event_name": "UserPromptSubmit", "session_id": str(i), "cwd": "/repo/Shared title"}
        client.post("/hook/claude", json=event, headers=HEADERS)
        next_frame(dev, "board")
    event = {"type": "agent-turn-complete", "thread-id": SID, "cwd": "/repo/api", "input-messages": ["Shared title"]}
    client.post("/hook/codex", json=event, headers=HEADERS)
    frame = next_frame(dev, "board")
    assert all(row["key"] != frame["card"]["key"] for row in frame["rows"])
    assert frame["card"]["title"] == frame["rows"][0]["title"]
    assert (frame["card"]["key"], frame["card"]["where"]) == (f"codex:{SID}", "api")


@pytest.mark.parametrize("suffix,words", [("", "  Keep  these ‘quotes’ and the spaces.  "), ("?agent=codex", "x" * 310)])
def test_answer_text_goes_straight_back_through_the_waiting_hook(board, suffix, words):
    client, dev, pool = board
    reply = pool.submit(client.post, "/hook/claude/stop" + suffix, json=STOP, headers=HEADERS)
    card = next_frame(dev, "choice")
    assert card["answer_limit"] == 300 and card["options"] == ["Yes", "No"]
    for card_id, text in (("wrong", "Yes"), (card["id"], 1), (card["id"], "  "), (card["id"], words)):
        dev.send_json({"type": "answer_text", "id": card_id, "text": text})
    assert next_frame(dev, "choice")["id"] is None  # no draft
    answer = reply.result(timeout=3).json()
    assert (answer["decision"], answer["reason"]) == ("block", words.strip()[:300])


def test_typed_answer_cannot_approve_a_permission_even_with_a_chat_key(board):
    client, dev, pool = board
    ask = {"session_id": SID, "hook_event_name": "PermissionRequest", "tool_name": "Bash",
           "tool_input": {"command": "git status"}}
    reply = pool.submit(client.post, "/hook/claude/permission", json=ask, headers=HEADERS)
    card = next_frame(dev, "choice")
    assert card["key"] and "answer_limit" not in card
    dev.send_json({"type": "answer_text", "id": card["id"], "text": "Yes"})
    dev.send_json({"type": "choose", "id": card["id"], "index": 1})
    assert reply.result(timeout=3).json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"


def test_typed_answer_cannot_follow_a_chat_to_its_next_question(board):
    client, dev, pool = board
    reply = pool.submit(client.post, "/hook/claude/stop", json=STOP, headers=HEADERS)
    card = next_frame(dev, "choice")
    # The row is still waiting, but the card is for an earlier wait. Its cleanup runs every two seconds.
    client.post("/hook/claude", json={**STOP, "last_assistant_message": "Should I push?"}, headers=HEADERS)
    dev.send_json({"type": "answer_text", "id": card["id"], "text": "Commit only"})
    assert reply.result(timeout=4).content == b""
    assert client.app.state.watcher.state_of("claude", SID) == "waiting"


def test_typed_tool_answer_cannot_reopen_an_ended_session(board):
    client, dev, pool = board
    ask = {"session_id": SID, "hook_event_name": "PermissionRequest", "tool_name": "AskUserQuestion",
           "tool_input": {"questions": [{"question": "Which database?"}]}}
    reply = pool.submit(client.post, "/hook/claude/permission", json=ask, headers=HEADERS)
    card = next_frame(dev, "choice")
    assert card["answer_limit"] and card["key"] == f"claude:{SID}"
    client.post("/hook/claude", json={"session_id": SID, "hook_event_name": "SessionEnd"}, headers=HEADERS)
    dev.send_json({"type": "answer_text", "id": card["id"], "text": "SQLite"})
    assert reply.result(timeout=4).content == b""
    assert client.app.state.watcher.state_of("claude", SID) is None


@pytest.fixture
def opened(monkeypatch):
    launch = AsyncMock()
    launch.return_value.wait.return_value = 0
    monkeypatch.setattr(watch_serve.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(watch_serve, "DESKTOP", True)
    return launch


def test_codex_stop_opens_its_terminal_before_any_notify(board, opened):
    client, dev, pool = board
    stop = {**STOP, "_beaver_term": {"app": "com.apple.Terminal", "tty": "ttys003"}}
    reply = pool.submit(client.post, "/hook/claude/stop?agent=codex", json=stop, headers=HEADERS)
    card = next_frame(dev, "choice")
    client.portal.call(client.app.state.device._on_open_row, card["key"])
    command, flag, script, tty = opened.await_args.args
    assert (command, flag, tty) == ("/usr/bin/osascript", "-e", "ttys003")
    assert "com.apple.Terminal" in script
    dev.send_json({"type": "choose", "id": card["id"], "index": 1})
    assert reply.result(timeout=3).json()["reason"] == "No"


def open_chat(client, source, **term):
    if source == "codex":
        path, event = "/hook/codex", {"thread-id": SID, "type": "agent-turn-complete"}
    else:
        path = "/hook/claude/stop" if source == "stop" else "/hook/claude"
        source = "claude"
        event = {"session_id": SID, "hook_event_name": "Stop" if path.endswith("/stop") else "SessionStart"}
    if term:
        event["_beaver_term"] = term
    assert client.post(path, json=event, headers=HEADERS).status_code == 200
    client.portal.call(client.app.state.device._on_open_row, f"{source}:{SID}")


@pytest.mark.parametrize("source,bundle", [("claude", "com.apple.Terminal"), ("stop", "com.googlecode.iterm2"),
                                            ("codex", "com.apple.Terminal")])
def test_open_terminal_tab_by_argument_and_fall_back_if_it_is_gone(opened, source, bundle):
    with TestClient(create_watch_app(SECRET, usage_file=None)) as client:
        open_chat(client, source, app=bundle, tty="ttys003")
        call, = opened.await_args_list
        command, flag, script, arg = call.args
        assert (command, flag, arg) == ("/usr/bin/osascript", "-e", "ttys003")
        assert "ttys003" not in script and "argv" in script and bundle in script
        opened.return_value.wait.return_value = 1
        client.portal.call(client.app.state.device._on_open_row, f"{'codex' if source == 'codex' else 'claude'}:{SID}")
        assert opened.await_args_list[1] == call
        opened.assert_awaited_with("/usr/bin/open", "-b", bundle)


def test_latest_terminal_is_validated_and_never_put_in_the_board(opened):
    with TestClient(create_watch_app(SECRET, usage_file=None)) as client:
        open_chat(client, "claude", app="com.mitchellh.ghostty", tty="ttys123")
        opened.assert_awaited_once_with("/usr/bin/open", "-b", "com.mitchellh.ghostty")
        open_chat(client, "claude", app="com.apple.Terminal", tty="ttys003\n")
        opened.assert_awaited_with("/usr/bin/open", "-b", "com.apple.Terminal")
        assert "com.apple.Terminal" not in str(client.app.state.watcher.snapshot())
        open_chat(client, "claude", app="bad app!", tty="ttys003")
        assert opened.await_count == 2


def test_editor_and_codex_app_keep_their_links(opened, monkeypatch):
    monkeypatch.setattr(watch_serve, "claude_entrypoint", lambda path: "claude-vscode")
    with TestClient(create_watch_app(SECRET, usage_file=None)) as client:
        open_chat(client, "claude", app="com.apple.Terminal", tty="ttys002")
        opened.assert_awaited_once_with("/usr/bin/open", f"{watch_serve.EDITOR_SCHEME}://anthropic.claude-code/open?session={SID}")
        for term in ({}, {"app": "com.openai.codex"}, {"app": ["invalid"], "tty": "ttys001"}):
            open_chat(client, "codex", **term)
            opened.assert_awaited_with("/usr/bin/open", f"codex://threads/{SID}")
        assert opened.await_count == 4
