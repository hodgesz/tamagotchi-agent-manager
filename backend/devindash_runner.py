"""Runs the DevinDash server (the repo's backend/serve.py, unchanged) listening on this Mac only.

    python devindash_runner.py <repo backend folder> [--replay FIXTURE]

The repo's server listens on every network interface; with the shared secret anyone on the same Wi-Fi could then order
food. This runner swaps the host for 127.0.0.1 before the server starts. Nothing in the repo is edited.
"""
import os
import sys
import threading
import time
from pathlib import Path


def _exit_with_the_lab() -> None:
    """The lab can die without running its cleanup (a signal); then this server must not outlive it."""
    parent = os.getppid()
    while True:
        time.sleep(2)
        if os.getppid() != parent:
            os._exit(0)


threading.Thread(target=_exit_with_the_lab, daemon=True).start()

backend = Path(sys.argv[1]).resolve()
sys.argv = [str(backend / "serve.py"), *sys.argv[2:]]
sys.path.insert(0, str(backend))

import uvicorn  # noqa: E402

_Config = uvicorn.Config


def _this_mac_only(app, *args, **kwargs):
    kwargs["host"] = "127.0.0.1"
    return _Config(app, *args, **kwargs)


uvicorn.Config = _this_mac_only

import serve  # noqa: E402

serve.main()
