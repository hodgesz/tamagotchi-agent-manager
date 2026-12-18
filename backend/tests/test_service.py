"""The lab's network boundary, startup settings and private DevinDash listener."""
import atexit
import json
import os
import socket
import stat
import subprocess
import sys
from contextlib import ExitStack
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.sync.client import connect, unix_connect

import watch_serve

SECRET = "main-secret-for-the-test"


@pytest.mark.parametrize(("host", "headers"), [
    ("192.168.1.9", {}),
    ("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}),
    ("::1", {"Forwarded": "for=localhost"}),
    ("127.0.0.1", {"Tailscale-Funnel-Request": ""}),
])
def test_only_the_device_handshake_is_reachable_from_the_network(host, headers):
    app = watch_serve.create_watch_app(SECRET, usage_file=None)
    with TestClient(app, client=(host, 50000), headers=headers) as client:
        for path in ("/", "/watch.js", "/device", "/app.js", "/tts/x.wav", "/healthz", "/docs", "/ws"):
            assert client.get(path).status_code == 404, path
        for path in ("/hook/claude", "/hook/claude/permission", "/hook/codex"):
            assert client.post(path, json={}, headers={"X-Beaver-Token": SECRET}).status_code == 404, path
        for path in (f"/watch/ws?token={SECRET}", f"/ws?token={SECRET}", "/ws?token=", "/other"):
            with pytest.raises(WebSocketDisconnect) as closed:
                with client.websocket_connect(path):
                    pytest.fail(f"accepted {path}")
            assert closed.value.code == 4403
        with client.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "challenge"
            ws.send_json({"type": "no proof"})


def test_docs_are_disabled_even_on_loopback():
    with TestClient(watch_serve.create_watch_app(SECRET, usage_file=None), client=("::1", 10000)) as client:
        assert client.get("/healthz").status_code == 200
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404


@pytest.mark.parametrize(("allow_lan", "mode"), [(False, "live"), (True, "off")])
def test_away_mode_uses_lan_gates_and_demo_always_replays(monkeypatch, capsys, tmp_path, allow_lan, mode):
    monkeypatch.setattr(sys, "argv", ["watch_serve.py", "--demo"])
    monkeypatch.setattr(watch_serve, "LAB", tmp_path)
    monkeypatch.setattr(watch_serve, "ensure_secret", lambda path: SECRET)
    monkeypatch.setattr(watch_serve, "SaySpeaker", Mock())
    monkeypatch.setattr(watch_serve, "start_devindash", Mock(return_value="ws://unused"))
    monkeypatch.setattr(watch_serve, "create_watch_app", Mock())
    monkeypatch.setattr(watch_serve.uvicorn, "run", Mock())
    monkeypatch.setattr(os, "umask", Mock())
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("BEAVER_REMOTE_HOST", "mac.example.ts.net")
    monkeypatch.setenv("DEVINDASH", mode)
    monkeypatch.setenv("DEVINDASH_REAL_ORDERS", "true")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    for key in ("BEAVER_APPROVALS", "BEAVER_TASKS", "BEAVER_EASY_YES"):
        monkeypatch.setenv(key, "true")
    for key in ("BEAVER_APPROVALS_LAN", "BEAVER_TASKS_LAN"):
        if allow_lan:
            monkeypatch.setenv(key, "true")
        else:
            monkeypatch.delenv(key, raising=False)

    watch_serve.main()
    os.umask.assert_called_once_with(0o077)
    watch_serve.start_devindash.assert_called_once_with("replay", SECRET)
    settings = watch_serve.create_watch_app.call_args.kwargs
    assert settings["orders_test"] and settings["doordash_file"] is None
    assert settings["approvals"] is allow_lan
    assert watch_serve.uvicorn.run.call_args.kwargs["ws_max_size"] == 64 * 1024
    lines = capsys.readouterr().out.splitlines()
    if allow_lan:
        assert any("no targets.json" in line for line in lines)  # passed the network gate
    else:
        assert settings["tasks"] is None
        for key in ("BEAVER_APPROVALS_LAN", "BEAVER_TASKS_LAN"):
            assert any("away mode" in line and key in line for line in lines)


@pytest.mark.parametrize("setting", [None, "off", "replay", "live"])
def test_devindash_starts_only_when_it_is_set(monkeypatch, tmp_path, setting):
    """Sahar, Dec 17: no food screens for someone who never connected Devin and DoorDash, so an unset DEVINDASH is off.
    The simulation (replay) and the real bot (live) still start when they are asked for."""
    monkeypatch.setattr(sys, "argv", ["watch_serve.py"])
    monkeypatch.setattr(watch_serve, "LAB", tmp_path)
    monkeypatch.setattr(watch_serve, "ensure_secret", lambda path: SECRET)
    monkeypatch.setattr(watch_serve, "SaySpeaker", Mock())
    monkeypatch.setattr(watch_serve, "start_devindash", Mock(return_value="ws://unused"))
    monkeypatch.setattr(watch_serve, "create_watch_app", Mock())
    monkeypatch.setattr(watch_serve.uvicorn, "run", Mock())
    monkeypatch.setattr(os, "umask", Mock())
    monkeypatch.setenv("HOST", "127.0.0.1")
    for key in ("DEVIN_API_KEY", "OPENAI_API_KEY", "DEVINDASH_REAL_ORDERS", "BEAVER_APPROVALS", "BEAVER_TASKS"):
        monkeypatch.delenv(key, raising=False)
    if setting is None:
        monkeypatch.delenv("DEVINDASH", raising=False)
    else:
        monkeypatch.setenv("DEVINDASH", setting)

    watch_serve.main()
    url = watch_serve.create_watch_app.call_args.kwargs["devindash_url"]
    if setting in ("replay", "live"):
        watch_serve.start_devindash.assert_called_once_with(setting, SECRET)
        assert url == "ws://unused"
    else:
        watch_serve.start_devindash.assert_not_called()
        assert url is None


@pytest.mark.parametrize(("setting", "on"), [(None, True), ("true", True), ("false", False)])
def test_answering_from_the_beaver_is_on_from_the_first_run_on_the_wifi(monkeypatch, capsys, tmp_path, setting, on):
    """Sahar, Dec 17: a tap on the beaver answers a permission request and a Devin question without any setting, on the
    Wi-Fi the device has to use. BEAVER_APPROVALS=false and ALLOW_DEVIN_ANSWERS=false turn each off. Away mode keeps
    its own gate (the test above)."""
    monkeypatch.setattr(sys, "argv", ["watch_serve.py"])
    monkeypatch.setattr(watch_serve, "LAB", tmp_path)
    monkeypatch.setattr(watch_serve, "ensure_secret", lambda path: SECRET)
    monkeypatch.setattr(watch_serve, "SaySpeaker", Mock())
    monkeypatch.setattr(watch_serve, "start_devindash", Mock(return_value="ws://unused"))
    monkeypatch.setattr(watch_serve, "create_watch_app", Mock())
    monkeypatch.setattr(watch_serve.uvicorn, "run", Mock())
    monkeypatch.setattr(os, "umask", Mock())
    monkeypatch.setenv("HOST", "0.0.0.0")
    for key in ("DEVIN_API_KEY", "OPENAI_API_KEY", "DEVINDASH", "BEAVER_TASKS", "BEAVER_REMOTE_HOST", "BEAVER_APPROVALS_LAN"):
        monkeypatch.delenv(key, raising=False)
    for key in ("BEAVER_APPROVALS", "ALLOW_DEVIN_ANSWERS"):
        if setting is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, setting)

    watch_serve.main()
    settings = watch_serve.create_watch_app.call_args.kwargs
    assert settings["approvals"] is on and settings["devin_answers"] is on
    assert ("Approvals from the beaver: on" in capsys.readouterr().out) is on


def test_udp_discovery_limits_replies_across_private_and_link_local_senders(monkeypatch):
    probe = b"busy-beaver?"
    allowed = ["10.1.1.1", "172.16.0.1", "172.31.0.1", "192.168.0.1", "169.254.1.2"]
    blocked = ["8.8.8.8", "172.32.0.1", "127.0.0.1", "192.0.2.1", "0.0.0.0"]
    sock = Mock()
    sock.recvfrom.side_effect = [(b"other", (allowed[0], 1234))] + [
        (probe, (host, 1234)) for host in blocked + allowed + ["10.1.1.2", "10.1.1.3"]
    ]
    monkeypatch.setattr(watch_serve.socket, "socket", lambda *args: sock)
    times = [0.75] * (len(blocked) + len(allowed)) + [1.1, 1.75]
    monkeypatch.setattr(watch_serve, "time", Mock(monotonic=Mock(side_effect=times)))
    with pytest.raises(StopIteration):
        watch_serve.answer_probes(12345)
    assert [call.args for call in sock.sendto.call_args_list] == [
        (b"busy-beaver-server 12345", (host, 1234)) for host in allowed + ["10.1.1.3"]
    ]


def test_secret_file_is_private_even_with_a_permissive_umask(tmp_path, monkeypatch):
    monkeypatch.delenv("BEAVER_SECRET", raising=False)
    path = tmp_path / ".env"
    old = os.umask(0)
    try:
        secret = watch_serve.ensure_secret(path)
    finally:
        os.umask(old)
    assert path.read_text() == f"BEAVER_SECRET={secret}\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_away_checks_tailscale_before_changing_settings(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(watch_serve.LAB / "scripts"))
    import away

    env = tmp_path / ".env"
    monkeypatch.setattr(away, "ENV", env)
    monkeypatch.delenv("WATCH_PORT", raising=False)
    assert away.watch_port() == 8788
    env.write_text('WATCH_PORT="9191"\n')
    assert away.watch_port() == 9191
    monkeypatch.setenv("WATCH_PORT", "9292")
    result = subprocess.CompletedProcess([], 1, stdout="", stderr="unavailable")
    monkeypatch.setattr(away, "tailscale", lambda *args: result)
    with pytest.raises(SystemExit, match="Could not read Tailscale status"):
        away.on()
    monkeypatch.setattr(away, "dns_name", lambda: "mac.example.ts.net")
    proc = Mock(stdout=["refused"], wait=Mock(return_value=1))
    start = Mock(return_value=proc)
    monkeypatch.setattr(away.subprocess, "Popen", start)
    with pytest.raises(SystemExit, match="could not turn on"):
        away.on()
    assert start.call_args.args[0][-1] == "http://127.0.0.1:9292/ws"
    assert env.read_text() == 'WATCH_PORT="9191"\n'
    proc.wait.return_value = 0
    away.on()
    saved = env.read_text()
    assert "BEAVER_REMOTE_HOST=mac.example.ts.net" in saved and "BEAVER_KEEP_AWAKE=power" in saved
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    with pytest.raises(SystemExit, match="could not turn off"):
        away.off()
    assert env.read_text() == saved
    away.status()
    output = capsys.readouterr().out
    assert "Could not read Tailscale Funnel status" in output and "No funnel" not in output
    result.returncode = 0
    away.off()
    assert env.read_text() == 'WATCH_PORT="9191"\n'


# Only the temporary serve.py runs. Its port 0 cannot reach the parent's port unless uvicorn uses the inherited fd.
STUB = """
import os
import sys
import uvicorn
from fastapi import FastAPI, WebSocket

app = FastAPI()

@app.websocket("/ws")
async def check(ws: WebSocket):
    assert ws.query_params["token"] == os.environ["BEAVER_SECRET"]
    await ws.accept()
    await ws.send_json([os.environ["MAX_ORDER_TOTAL"], os.environ["DRY_RUN"], "--replay" in sys.argv])
    await ws.close()

def main():
    uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning")).run()
"""


def connected_stream(backend, cleanup, monkeypatch):
    """Where loopback binds are forbidden, pass one connected stream and let Uvicorn handle it on the same fd."""
    client, server = socket.socketpair()
    cleanup.enter_context(client)
    cleanup.enter_context(server)
    listener = Mock(wraps=server)
    listener.bind = Mock()
    listener.listen = Mock()
    listener.getsockname.return_value = ("127.0.0.1", 12345)
    monkeypatch.setattr(watch_serve, "socket", SimpleNamespace(socket=lambda: listener))
    # Only replace the accept step. Uvicorn still has to obtain sock from Config.fd.
    (backend / "serve.py").write_text(STUB + """
import asyncio
from unittest.mock import AsyncMock, Mock
async def connected(self, factory, *, sock, **kwargs):
    await self.connect_accepted_socket(factory, sock)
    return Mock(sockets=[sock], wait_closed=AsyncMock())
asyncio.BaseEventLoop.create_server = connected
""")
    return partial(unix_connect, sock=client)


def test_devindash_serves_on_the_inherited_socket_with_its_own_token(tmp_path, monkeypatch):
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "serve.py").write_text(STUB)
    monkeypatch.setattr(watch_serve, "LAB", tmp_path)
    monkeypatch.setenv("BEAVER_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("BEAVER_SECRET", SECRET)
    monkeypatch.setenv("DEVINDASH_REAL_ORDERS", "true")
    monkeypatch.setenv("MAX_ORDER_TOTAL", "12.34")
    popen = subprocess.Popen
    with ExitStack() as cleanup:
        monkeypatch.setattr(atexit, "register", cleanup.callback)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: cleanup.enter_context(popen(*a, **kw)))
        client = connect
        try:
            url = watch_serve.start_devindash("replay", SECRET)
        except PermissionError:
            client = connected_stream(backend, cleanup, monkeypatch)
            url = watch_serve.start_devindash("replay", SECRET)
        assert url.startswith("ws://127.0.0.1:") and SECRET not in url
        with client(uri=url, proxy=None, open_timeout=10, close_timeout=1) as ws:
            assert json.loads(ws.recv(timeout=5)) == ["12.34", "true", True]
