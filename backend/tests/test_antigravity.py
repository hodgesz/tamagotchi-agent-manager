"""Antigravity CLI hooks, transcript parsing, Stop continuation, and installer tests."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from watch_serve import create_watch_app
from watch_sources import AntigravityTranscripts

SECRET = "antigravity-test-secret"
LAB = Path(__file__).resolve().parents[2]


def _signed_headers(body: bytes, nonce: str | None = None) -> dict[str, str]:
    nonce = nonce or f"{int(time.time())}.{os.urandom(8).hex()}"
    sig = hmac.new(SECRET.encode(), nonce.encode() + body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-Beaver-Nonce": nonce, "X-Beaver-Sig": sig}


def _write_transcript(path: Path, entries: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return path


def test_transcript_reads_latest_planner_response_and_enforces_root(tmp_path):
    root = tmp_path / ".gemini"
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"type": "USER_INPUT", "content": "Old turn"},
            {"type": "PLANNER_RESPONSE", "content": "Should I delete the old branch?"},
            {"type": "USER_INPUT", "content": "New turn"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
            {"type": "GENERIC", "content": "tool output"},
            {"type": "PLANNER_RESPONSE", "content": "All tests pass. Should I push the commit?"},
        ],
    )
    reader = AntigravityTranscripts(root)
    assert reader.last_message(str(transcript)) == "All tests pass. Should I push the commit?"

    # Stops at USER_INPUT so an unanswered new turn never leaks the prior turn's question.
    no_reply = _write_transcript(
        root / "antigravity-cli" / "brain" / "c2" / "transcript.jsonl",
        [
            {"type": "PLANNER_RESPONSE", "content": "Old question?"},
            {"type": "USER_INPUT", "content": "Next turn"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]},
        ],
    )
    assert reader.last_message(str(no_reply)) == ""

    # Paths outside the configured root are never read.
    outside = _write_transcript(tmp_path / "elsewhere.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Secret?"}])
    assert reader.last_message(str(outside)) == ""


def test_antigravity_lifecycle_and_logo_route(tmp_path):
    root = tmp_path / ".gemini"
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-1" / "transcript.jsonl",
        [{"type": "PLANNER_RESPONSE", "content": "Done refactoring the parser."}],
    )
    app = create_watch_app(SECRET, usage_file=None, antigravity_root=root)
    with TestClient(app) as client:
        assert client.get("/logos/antigravity.png").status_code == 200

        def post(payload: dict):
            body = json.dumps(payload).encode()
            r = client.post("/hook/antigravity", content=body, headers=_signed_headers(body))
            assert r.status_code == 200

        # SessionStart -> quiet finished placeholder
        post({"hookEventName": "SessionStart", "conversationId": "conv-1", "cwd": "/Users/me/code/myapp"})
        assert app.state.watcher.state_of("antigravity", "conv-1") == "finished"
        assert app.state.watcher.names("antigravity")["conv-1"] == "myapp"

        # PreInvocation upgrades title from <USER_REQUEST> and transitions to working
        post({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "invocationNum": 0,
            "lastUserInput": "<USER_REQUEST>\nRefactor the parser cleanly\n</USER_REQUEST>",
            "transcriptPath": str(transcript),
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "working"
        assert app.state.watcher.names("antigravity")["conv-1"] == "Refactor the parser cleanly"

        # Stop with fullyIdle=False keeps working while waiting on background tasks
        post({
            "hookEventName": "Stop",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
            "transcriptPath": str(transcript),
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "working"

        # Normal Stop marks finished
        post({
            "hookEventName": "Stop",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(transcript),
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "finished"

        # Error Stop marks error
        post({
            "hookEventName": "Stop",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "terminationReason": "ERROR",
            "error": "rate limit exceeded",
            "fullyIdle": True,
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "error"


def test_antigravity_stop_question_returns_signed_continue(tmp_path):
    root = tmp_path / ".gemini"
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-q" / "transcript.jsonl",
        [
            {"type": "USER_INPUT", "content": "Deploy staging"},
            {"type": "PLANNER_RESPONSE", "content": "Build succeeded. Should I deploy to staging now?"},
        ],
    )
    app = create_watch_app(SECRET, usage_file=None, antigravity_root=root)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.send_json({"type": "hello", "stream": True, "board": True})
            nonce = f"{int(time.time())}.abc123def456"
            body = json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-q",
                "cwd": "/Users/me/code/app",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "lastUserInput": "Deploy staging",
                "transcriptPath": str(transcript),
            }).encode()
            result = {}

            def call_stop():
                result["resp"] = client.post("/hook/antigravity/stop", content=body, headers=_signed_headers(body, nonce))

            t = threading.Thread(target=call_stop)
            t.start()
            card_id = None
            for _ in range(40):
                msg = ws.receive_json()
                if msg.get("type") == "choice" and msg.get("agent") == "Antigravity":
                    card_id = msg["id"]
                    assert msg["options"][:2] == ["Yes", "No"]
                    ws.send_json({"type": "choose", "id": card_id, "index": 0})
                    break
            t.join(timeout=10)
            assert card_id is not None
            resp = result["resp"]
            assert resp.status_code == 200
            data = resp.json()
            # Strict protojson Stop contract: only decision="continue" and reason.
            assert data == {"decision": "continue", "reason": "Yes"}
            expected_sig = hmac.new(SECRET.encode(), b"response:" + nonce.encode() + resp.content, hashlib.sha256).hexdigest()
            assert resp.headers.get("X-Beaver-Sig") == expected_sig
            assert app.state.watcher.state_of("antigravity", "conv-q") == "working"


def test_install_antigravity_hooks_preserves_other_hooks(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    existing = {"other-plugin": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"command": "./check.sh"}]}]}}
    hooks_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    installer = LAB / "scripts" / "install_antigravity_hooks.py"

    # Dry-run writes nothing
    dry = subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--dry-run"],
                         capture_output=True, text=True, check=True)
    assert "busy-beaver" in json.loads(dry.stdout)
    assert json.loads(hooks_file.read_text()) == existing

    # Install preserves other-plugin and creates backup
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file)], check=True)
    installed = json.loads(hooks_file.read_text())
    assert installed["other-plugin"] == existing["other-plugin"]
    assert set(installed["busy-beaver"]) == {"SessionStart", "PreInvocation", "PostToolUse", "Stop"}
    assert installed["busy-beaver"]["Stop"][0]["command"].endswith("antigravity_stop_hook.sh")
    assert hooks_file.with_name("hooks.json.bak-beaver").exists()

    # --no-answers swaps Stop to non-blocking hook
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--no-answers"], check=True)
    no_ans = json.loads(hooks_file.read_text())
    assert no_ans["busy-beaver"]["Stop"][0]["command"].endswith("antigravity_hook.sh")

    # --remove removes only busy-beaver
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--remove"], check=True)
    assert json.loads(hooks_file.read_text()) == existing


def test_antigravity_shell_wrappers_fail_open_with_valid_json(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "WATCH_PORT": "1", "BEAVER_ENV_FILE": str(tmp_path / "missing.env")}
    payload = json.dumps({"hookEventName": "PreInvocation", "conversationId": "c1", "invocationNum": 0})
    for script in ("antigravity_hook.sh", "antigravity_stop_hook.sh"):
        r = subprocess.run(["/bin/sh", str(LAB / "scripts" / script)], input=payload, text=True,
                           capture_output=True, env=env, timeout=5)
        assert r.returncode == 0
        assert json.loads(r.stdout) == {}
