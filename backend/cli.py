"""Run the Busy Beaver text relay."""
import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from threading import Thread

from config import Config, load
from devin import DevinClient
from llm import build_summarizer
from order import OrderRelay
from transport import V3SessionTransport
from turns import TurnBuffer


_COMMANDS = {"/tap": "tap", "/cancel": "cancel"}


async def stdin_lines() -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str | None] = asyncio.Queue()

    def read() -> None:
        with suppress(RuntimeError):  # The loop may close while stdin is blocked.
            for line in sys.stdin:
                loop.call_soon_threadsafe(lines.put_nowait, line)
                if line.strip() == "/quit":
                    break
            loop.call_soon_threadsafe(lines.put_nowait, None)

    Thread(target=read, daemon=True).start()
    while (line := await lines.get()) is not None:
        yield line.rstrip("\r\n")


async def timer(relay: OrderRelay, *, cleanup=None) -> None:
    while True:
        await asyncio.sleep(1)
        if cleanup is not None:
            cleanup()
        await relay.handle_timer()


async def run_relay(cfg: Config, transport, summarizer, manual_speak: bool) -> None:
    turns = TurnBuffer(quiet_seconds=cfg.turn_quiet_seconds)
    last_speak_id = None
    displayed_total = None

    async def emit(msg: dict) -> None:
        nonlocal last_speak_id, displayed_total
        if msg["type"] == "state":
            displayed_total = msg["total"]
            print(f"STATE: {json.dumps(msg)}", flush=True)
        elif msg["type"] == "speak":
            print(f"BEAVER: {msg['text']}", flush=True)
            if not cfg.dry_run:
                return
            if manual_speak:
                last_speak_id = msg["id"]
            else:
                # Acknowledge after the relay's current handler can release its lock.
                tasks.create_task(relay.handle_client({"type": "speak_done", "id": msg["id"]}))

    async with asyncio.TaskGroup() as tasks:
        relay = OrderRelay(cfg, transport, summarizer, turns, emit)
        if cfg.dry_run:
            print("DRY RUN", flush=True)
        await emit(relay.state_payload())
        replies = tasks.create_task(relay.run_replies())
        ticker = tasks.create_task(timer(relay))
        try:
            async for line in stdin_lines():
                command = line.strip()
                if not command:
                    continue
                if command == "/quit":
                    break
                if command in _COMMANDS:
                    await relay.handle_client({"type": _COMMANDS[command]})
                elif command == "/hold":
                    if not cfg.dry_run:
                        print("Live confirms only come from the device's on-screen hold.", flush=True)
                    elif displayed_total is not None and (presentation_id := relay.presentation_id) is not None:
                        await relay.handle_client({
                            "type": "confirm_hold", "id": presentation_id, "total": displayed_total,
                        })
                elif command == "/done":
                    if cfg.dry_run and last_speak_id is not None:
                        speak_id, last_speak_id = last_speak_id, None
                        await relay.handle_client({"type": "speak_done", "id": speak_id})
                elif command.startswith("/"):
                    print("Commands: /tap, /hold, /cancel, /done, /quit", flush=True)
                else:
                    await relay.handle_text(line)
        finally:
            replies.cancel()
            ticker.cancel()


async def run(args: argparse.Namespace) -> None:
    cfg = load()
    if args.replay:
        from tests.fixture_transport import FixtureSummarizer, FixtureTransport

        fixture = json.loads(args.replay.read_text(encoding="utf-8"))
        await run_relay(
            cfg,
            FixtureTransport(fixture, cfg.orders_log, loop=True),
            FixtureSummarizer(fixture),
            args.manual_speak,
        )
        return

    if not (cfg.devin_api_key and cfg.devin_org_id and cfg.devin_bot_session_id):
        raise SystemExit("Set DEVIN_API_KEY, DEVIN_ORG_ID, and DEVIN_BOT_SESSION_ID.")
    summarizer = build_summarizer(cfg)
    client = DevinClient(cfg.devin_base_url, cfg.devin_api_key, cfg.devin_org_id)
    try:
        transport = V3SessionTransport(
            client, cfg.devin_bot_session_id, poll_seconds=cfg.poll_seconds, log_path=cfg.orders_log
        )
        await run_relay(cfg, transport, summarizer, args.manual_speak)
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, metavar="FIXTURE")
    parser.add_argument("--manual-speak", action="store_true", help="Acknowledge speech with /done")
    with suppress(KeyboardInterrupt):
        asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
