"""Busy Beaver backend — milestone 1: no audio, console in/out.

Run:  python main.py            (from backend/, with .env configured)
      BEAVER_MOCK_DEVIN=1 python main.py   (no keys needed, simulated sessions)

Type what you would say and press Enter — it goes through the same
classify → act path a voice transcript does. Meta commands start with /.
"""
import asyncio
import json
import logging
import sys

import uvicorn

from config import load
from core import BeaverCore
from devin import DevinClient
from llm import build_llm
from mock_devin import MockDevin
from server import create_app

log = logging.getLogger("beaver")

HELP = """Commands:
  <text>      say it — classified as answer / skip / go-to / status / repeat
  /tap        tap the beaver (roll call or repeat the question)
  /tag <id>   tap a session tag
  /state      print the client state payload
  /sessions   list tracked sessions
  /quit       exit
"""


def console(kind: str, payload: dict):
    if kind == "speak":
        print(f"\n🦫 BEAVER: {payload['text']}")
    elif kind == "state":
        p = payload
        sess = "  ".join(
            f"{'*' if s['focused'] else ''}{s['tag']}:{s['state']}" for s in p["sessions"]
        )
        print(
            f"  [state] mood={p['mood']} stage={p['stage']} need={p['need_count']} "
            f"| {sess or '(none)'} | cap={p['caption']!r}"
        )


async def stdin_loop(core: BeaverCore, server: uvicorn.Server):
    loop = asyncio.get_running_loop()
    print(HELP)
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return  # stdin closed (e.g. backgrounded) — keep serving
        line = line.strip()
        if not line:
            continue
        if line == "/quit":
            break
        elif line == "/tap":
            await core.handle_tap()
        elif line.startswith("/tag"):
            sid = line[4:].strip()
            if not sid:
                print("usage: /tag <session-id or tag>")
            else:
                tr = core.sessions.get(sid) or next(
                    (s for s in core.sessions.values() if s.tag == sid), None
                )
                if tr:
                    await core.handle_tag_tap(tr.session_id)
                else:
                    print(f"no session matching {sid!r}")
        elif line == "/state":
            print(json.dumps(core.state_payload(), indent=2))
        elif line == "/sessions":
            for s in core.sessions.values():
                print(
                    f"  {s.session_id} [{s.tag}] {s.nickname}: {s.state} "
                    f"wait={s.wait_seconds():.0f}s parked={s.parked} | {s.title}"
                )
        elif line == "/help":
            print(HELP)
        elif line.startswith("/"):
            print("unknown command — /help")
        else:
            await core.handle_transcript(line)
    server.should_exit = True


async def amain():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    cfg = load()

    if cfg.mock_devin:
        devin = MockDevin()
        print("MODE: mock Devin (3 simulated sessions, beaver-tagged)")
    elif not cfg.devin_api_key or not cfg.devin_org_id:
        print(
            "No DEVIN_API_KEY / DEVIN_ORG_ID in .env — running the mock instead.\n"
            "Set them for real sessions, or keep BEAVER_MOCK_DEVIN=1.\n"
        )
        devin = MockDevin()
    else:
        devin = DevinClient(cfg.devin_base_url, cfg.devin_api_key, cfg.devin_org_id)
        print(f"MODE: real Devin org {cfg.devin_org_id}, tag '{cfg.beaver_tag}'")

    llm = build_llm(cfg.openai_api_key, cfg.llm_model)

    # emit fans out to console + ws hub
    hub_holder: dict = {}

    async def emit(kind: str, payload: dict):
        console(kind, payload)
        if hub_holder.get("hub"):
            await hub_holder["hub"].emit(kind, payload)

    core = BeaverCore(cfg, devin, llm, emit)
    app, hub = create_app(core, cfg.secret)
    hub_holder["hub"] = hub

    await core.start()
    poll_task = asyncio.create_task(core.poll_loop())
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=cfg.port, log_level="warning")
    )
    stdin_task = asyncio.create_task(stdin_loop(core, server))

    print(f"backend up — ws://localhost:{cfg.port}/ws?token=<BEAVER_SECRET>  (Ctrl-C to stop)\n")
    try:
        await server.serve()
    finally:
        poll_task.cancel()
        stdin_task.cancel()
        if core._speak_task:
            core._speak_task.cancel()
        await devin.close()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass
