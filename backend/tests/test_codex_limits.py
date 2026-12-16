import asyncio
import os
import stat
import sys
import textwrap

from codex_limits import CodexLimits

# Like the npm `codex` launcher: a parent that starts the real app-server as a child sharing its stdin and stdout,
# then waits. The child answers initialize and account/rateLimits/read, then keeps running until its stdin closes.
LAUNCHER = textwrap.dedent("""\
    #!{python}
    import json, os, subprocess, sys
    if len(sys.argv) > 2 and sys.argv[2] == "child":
        with open(sys.argv[3], "w") as f:
            f.write(str(os.getpid()))
        for line in sys.stdin:
            msg = json.loads(line)
            if msg.get("id") == 0:
                print(json.dumps({{"id": 0, "result": {{}}}}), flush=True)
            elif msg.get("id") == 1:
                window = {{"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 4102444800}}
                print(json.dumps({{"id": 1, "result": {{"rateLimitsByLimitId": {{"codex": {{"primary": window}}}}}}}}),
                      flush=True)
        sys.exit(0)
    subprocess.run([sys.executable, __file__, "app-server", "child", {pidfile!r}])
""")


def _launcher(tmp_path):
    pidfile = tmp_path / "child.pid"
    exe = tmp_path / "codex"
    exe.write_text(LAUNCHER.format(python=sys.executable, pidfile=str(pidfile)))
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe, pidfile


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_read_returns_and_stops_the_app_server_the_launcher_started(tmp_path):
    exe, pidfile = _launcher(tmp_path)

    async def scenario():
        return await asyncio.wait_for(CodexLimits(exe).read(), 10)

    windows = asyncio.run(scenario())
    assert windows == [{"label": "wk", "used": 10.0, "resets_at": 4102444800.0}]
    child = int(pidfile.read_text())
    for _ in range(50):
        if not _alive(child):
            break
        asyncio.run(asyncio.sleep(0.1))
    assert not _alive(child), "the app-server child outlived the reading"


def test_read_without_a_codex_command_gives_nothing(tmp_path):
    assert asyncio.run(CodexLimits(tmp_path / "missing").read()) is None
