"""Away mode (Dec 15): the beaver reaches this Mac from anywhere while the Mac is awake at home.

    ./run.sh away on      publish only the beaver's socket at this Mac's Tailscale Funnel name, keep the Mac awake on power
    ./run.sh away off     take it down
    ./run.sh away status

Tailscale Funnel gives this Mac a stable public https name (name.tailnet.ts.net) with a valid certificate. Only the
path /ws is published, proxied to the service on this Mac: the Watcher page, the agents' hooks and the speech files
stay local. The beaver still proves BEAVER_SECRET before anything is sent, on that path as on the LAN. The name and
the keep-awake setting go into backend/.env; the service hands the name to the beaver the next time it is home.
Funnel must be enabled once for the Tailscale account: the first `away on` prints the link to do it.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import threading
from pathlib import Path

from dotenv import dotenv_values

LAB = Path(__file__).resolve().parent.parent
ENV = LAB / "backend" / ".env"
TAILSCALE = "/usr/local/bin/tailscale" if Path("/usr/local/bin/tailscale").exists() else "tailscale"
KEYS = ("BEAVER_REMOTE_HOST", "BEAVER_KEEP_AWAKE")


def watch_port() -> int:
    """Match the service without passing the rest of backend/.env to Tailscale."""
    port = os.getenv("WATCH_PORT")
    if port is None:
        port = dotenv_values(ENV).get("WATCH_PORT")
    return 8788 if port is None else int(port)


def set_env(path: Path, values: dict[str, str | None]) -> None:
    """Set or remove KEY=value lines in an env file, keeping every other line as it is (secrets are never read out)."""
    path = path.resolve()  # a worktree links backend/.env to the checkout's: write the real file, keep the link
    lines = path.read_text().splitlines() if path.exists() else []
    kept = [line for line in lines if not any(re.match(rf"^\s*{key}\s*=", line) for key in values)]
    kept += [f"{key}={value}" for key, value in values.items() if value]
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write("\n".join(kept) + "\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def tailscale(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([TAILSCALE, *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"Could not read Tailscale's answer. {exc}") from None


def dns_name() -> str:
    result = tailscale("status", "--json")
    if result.returncode != 0:
        raise SystemExit(f"Could not read Tailscale status. {result.stderr.strip()}")
    try:
        status = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise SystemExit("Could not read Tailscale status.") from None
    if status.get("BackendState") != "Running":
        raise SystemExit("Tailscale is not running on this Mac. Open Tailscale and sign in, then run this again.")
    return str((status.get("Self") or {}).get("DNSName", "")).rstrip(".")


def on() -> None:
    host = dns_name()
    if not host:
        raise SystemExit("Tailscale has no name for this Mac yet.")
    # Dec 15: don't leave a process waiting to publish after this command has reported failure.
    target = f"http://127.0.0.1:{watch_port()}/ws"
    proc = subprocess.Popen([TAILSCALE, "funnel", "--bg", "--yes", "--set-path=/ws", target],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    # Sol, Dec 15: a Tailscale that neither answers nor exits must not hold this command forever.
    timer = threading.Timer(90, proc.kill)
    timer.start()
    said = ""
    for line in proc.stdout:
        said += line
        link = re.search(r"https://login\.tailscale\.com/\S+", line)
        if link:
            timer.cancel()
            proc.terminate()
            proc.wait()
            print(f"Funnel is not on for your Tailscale account yet. Open this link and click Enable:\n{link.group(0)}")
            print("Then run ./run.sh away on again.")
            raise SystemExit(1)
    timer.cancel()
    if proc.wait() != 0:
        raise SystemExit(f"Tailscale could not turn on away mode. {said.strip()[:300]}")
    try:
        set_env(ENV, {"BEAVER_REMOTE_HOST": host, "BEAVER_KEEP_AWAKE": "power"})
    except OSError as exc:
        # Published but not saved: take it down again rather than leave a name the service does not know about.
        undone = tailscale("funnel", "--https=443", "--set-path=/ws", "off").returncode == 0
        raise SystemExit(f"Could not save the settings in backend/.env ({exc}). "
                         + ("Away mode is off again." if undone else "Turning it off failed too: run ./run.sh away off."))
    print(f"Away mode is on: the beaver reaches this Mac at https://{host}/ws from any network.")
    print("The Mac stays awake while the service runs on power. Restart the service once, then bring the beaver home "
          "once so it learns the name.")


def off() -> None:
    result = tailscale("funnel", "--https=443", "--set-path=/ws", "off")
    if result.returncode != 0:
        raise SystemExit(f"Tailscale could not turn off away mode. Settings are unchanged. {result.stderr.strip()}")
    set_env(ENV, {key: None for key in KEYS})
    print("Away mode is off: nothing is published, and the Mac sleeps as usual. Restart the service once.")


def status() -> None:
    result = tailscale("funnel", "status")
    if result.returncode != 0 or not result.stdout.strip():
        print(f"Could not read Tailscale Funnel status. {result.stderr.strip()}")
    else:
        print(result.stdout.strip())
    lines = ENV.read_text().splitlines() if ENV.exists() else []
    for key in KEYS:
        value = next((line.split("=", 1)[1] for line in lines if line.startswith(f"{key}=")), "")
        print(f"{key}: {value or 'off'}")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "status"
    {"on": on, "off": off, "status": status}.get(command, status)()
