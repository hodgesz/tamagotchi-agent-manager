"""The event stays in the hook process until the lab proves it knows the secret."""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from watch_serve import create_watch_app

SECRET = "local-hook-test-secret"
EVENT = json.dumps({"type": "agent-turn-complete", "thread-id": "t1", "last-assistant-message": "Private text."})


@pytest.fixture
def hook(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import beaver_hook

    monkeypatch.setattr(beaver_hook, "shared_secret", lambda: SECRET.encode())
    monkeypatch.setattr(beaver_hook, "headless_claude", lambda: False)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(EVENT.encode())))
    return beaver_hook


@pytest.mark.parametrize("kind", ["claude", "permission", "stop", "rewake", "codex", "codex-stop"])
def test_impostor_gets_only_a_nonce_for_every_hook(hook, monkeypatch, kind, capsys):
    lab = Mock()
    hello = io.BytesIO(b"0" * 64)
    hello.status = 200
    lab.getresponse.return_value = hello
    monkeypatch.setattr(hook.http.client, "HTTPConnection", Mock(return_value=lab))
    monkeypatch.setattr(sys, "argv", ["beaver_hook.py", kind, EVENT])
    assert hook.main() == 0 and capsys.readouterr() == ("", "")
    request, = lab.request.call_args_list
    assert request.args == ("GET", "/hook/hello")
    assert set(request.kwargs["headers"]) == {"X-Beaver-Nonce"}
    assert len(bytes.fromhex(request.kwargs["headers"]["X-Beaver-Nonce"])) == 16


def test_hook_sends_the_signed_event_only_on_the_proven_connection(hook, monkeypatch):
    app = create_watch_app(SECRET, usage_file=None)
    lab = Mock()
    with TestClient(app) as client:
        def request(method, path, body=None, headers=None):
            result = client.request(method, path, content=body, headers=headers)
            response = io.BytesIO(result.content)
            response.status, response.headers = result.status_code, result.headers
            lab.getresponse.return_value = response

        lab.request.side_effect = request
        connect = Mock(return_value=lab)
        monkeypatch.setattr(hook.http.client, "HTTPConnection", connect)
        monkeypatch.setattr(sys, "argv", ["beaver_hook.py", "codex", EVENT])
        lab.sock = None  # even a valid proof is useless after the lab closed the socket
        assert hook.main() == 0 and lab.request.call_count == 1
        lab.sock = Mock()
        assert hook.main() == 0 and connect.call_count == 2
        first, second, event = lab.request.call_args_list
        assert first.kwargs["headers"] != second.kwargs["headers"]
        assert event.args == ("POST", "/hook/codex", EVENT.encode())
        assert app.state.watcher.state_of("codex", "t1") == "finished"
