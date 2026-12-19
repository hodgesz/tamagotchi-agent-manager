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
    assert "PreToolUse" not in no_ans["busy-beaver"]

    # --approvals adds PreToolUse run_command gate
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--approvals"], check=True)
    with_appr = json.loads(hooks_file.read_text())
    assert with_appr["busy-beaver"]["PreToolUse"][0]["matcher"] == "run_command"
    assert with_appr["busy-beaver"]["PreToolUse"][0]["hooks"][0]["command"].endswith("antigravity_permission_hook.sh")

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
    # PreToolUse permission hook MUST fail safe to {"decision": "ask"}, never {} (which defaults to allow).
    perm = subprocess.run(["/bin/sh", str(LAB / "scripts" / "antigravity_permission_hook.sh")], input=payload,
                          text=True, capture_output=True, env=env, timeout=5)
    assert perm.returncode == 0
    assert json.loads(perm.stdout) == {"decision": "ask"}


def test_antigravity_word_boundary_title_poll_and_reconcile(tmp_path):
    from watch import Watcher
    from watch_sources import AntigravityHooks

    now = [1_800_000_000.0]
    root = tmp_path / ".gemini"
    ts_str = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now[0] - 5))
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-poll" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "type": "USER_INPUT",
                "created_at": ts_str,
                "content": "<USER_REQUEST>\nAsk me a yes/no question about whether to create a demonstration note file\n</USER_REQUEST>",
            },
            {"type": "PLANNER_RESPONSE", "created_at": ts_str, "tool_calls": [{"name": "read_file"}]},
        ],
    )
    os.utime(transcript, (now[0] - 5, now[0] - 5))
    async def noop(*_args, **_kwargs):
        return 0

    watcher = Watcher(noop, noop, clock=lambda: now[0])
    ag = AntigravityHooks(watcher, root)

    # Poll discovers the open transcript and trims the title on a clean word boundary.
    asyncio.run(ag.poll())
    assert watcher.state_of("antigravity", "conv-poll") == "working"
    title = watcher.names("antigravity")["conv-poll"]
    assert title.endswith("...") and not title.endswith("demonstratio...") and len(title) <= 60

    # Hook marks a separate session working, then its transcript finishes without firing Stop -> reconcile fixes it.
    t2 = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-rec" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"type": "USER_INPUT", "created_at": ts_str, "content": "Run checks"},
            {"type": "PLANNER_RESPONSE", "created_at": ts_str, "content": "All green."},
        ],
    )
    asyncio.run(ag.handle({
        "hookEventName": "PreInvocation",
        "conversationId": "conv-rec",
        "cwd": "/Users/me/app",
        "invocationNum": 0,
        "lastUserInput": "Run checks",
        "transcriptPath": str(t2),
    }))
    assert watcher.state_of("antigravity", "conv-rec") == "working"
    now[0] += 30.0
    asyncio.run(ag.reconcile(quiet_for=20.0))
    assert watcher.state_of("antigravity", "conv-rec") == "finished"


def test_antigravity_permission_hook_approves_and_denies(tmp_path):
    root = tmp_path / ".gemini"
    app = create_watch_app(SECRET, usage_file=None, approvals=True, approval_seconds=10, antigravity_root=root)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.send_json({"type": "hello", "stream": True, "board": True})
            for index, expected in ((0, {"decision": "allow"}),
                                    (1, {"decision": "deny", "reason": "The user denied this from the Busy Beaver."})):
                nonce = f"{int(time.time())}.{os.urandom(6).hex()}"
                body = json.dumps({
                    "hookEventName": "PreToolUse",
                    "conversationId": f"conv-perm-{index}",
                    "cwd": "/Users/me/code/app",
                    "lastUserInput": "Check git status",
                    "toolCall": {"id": f"t{index}", "name": "run_command", "args": {"CommandLine": "git status"}},
                }).encode()
                out = {}

                def call_perm():
                    out["resp"] = client.post("/hook/antigravity/permission", content=body,
                                              headers=_signed_headers(body, nonce))

                t = threading.Thread(target=call_perm)
                t.start()
                card_id = None
                for _ in range(40):
                    msg = ws.receive_json()
                    if msg.get("type") == "choice" and msg.get("agent") == "Antigravity":
                        card_id = msg["id"]
                        assert msg["options"] == ["Yes", "No"]
                        assert "git status" in msg["question"]
                        ws.send_json({"type": "choose", "id": card_id, "index": index})
                        break
                t.join(timeout=10)
                assert card_id is not None
                resp = out["resp"]
                assert resp.status_code == 200
                assert resp.json() == expected
                expected_sig = hmac.new(SECRET.encode(), b"response:" + nonce.encode() + resp.content,
                                        hashlib.sha256).hexdigest()
                assert resp.headers.get("X-Beaver-Sig") == expected_sig


def test_agent_day_counts_antigravity_time_and_tokens(tmp_path):
    from agent_day import AgentDay, midnight

    now = midnight(time.time()) + 12 * 3600
    root = tmp_path / ".gemini"
    log = root / "antigravity-cli" / "brain" / "c-day" / ".system_generated" / "logs" / "transcript.jsonl"
    log.parent.mkdir(parents=True)
    iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))
    entries = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": iso(now - 1200), "content": "Build feature"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso(now - 900),
         "input_tokens": 1200, "cache_read_tokens": 50000, "output_tokens": 300, "tool_calls": [{"name": "read_file"}]},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": iso(now - 600),
         "input_tokens": 800, "cache_read_tokens": 60000, "output_tokens": 700, "content": "Finished!"},
    ]
    log.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    os.utime(log, (now - 600, now - 600))
    view = AgentDay(None, None, clock=lambda: now, antigravity_root=root).refresh()
    assert view == {"busy": 600, "agents": 600, "peak": 1, "tokens": 3000}

