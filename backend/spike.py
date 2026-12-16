"""Text-only command line for the Devin transport spike."""
import argparse
import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime

from config import load
from devin import DevinClient
from transport import (
    ConfirmOrderError,
    DevinTransport,
    V3SessionTransport,
    audit,
    timestamp_seconds,
)


FRAMING = (
    "This is a text-only connectivity test from a voice device prototype. "
    "Do not add anything to a cart and do not place any order. "
    "Reply in under 60 words, one question at a time."
)


async def stdin_lines() -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    while line := await loop.run_in_executor(None, sys.stdin.readline):
        yield line


async def print_replies(transport: DevinTransport) -> None:
    async for reply in transport.replies():
        latency = reply.received_at - reply.created_at
        print(f"Devin ({latency:.2f}s): {reply.text}", flush=True)


async def chat(transport: V3SessionTransport) -> None:
    await transport.start()
    async with asyncio.TaskGroup() as tasks:
        replies = tasks.create_task(print_replies(transport))
        try:
            async with aclosing(stdin_lines()) as lines:
                async for line in lines:
                    text = line.rstrip("\r\n")
                    if text.strip() == "/quit":
                        break
                    if not text.strip():
                        continue
                    try:
                        await transport.send(text)
                    except ConfirmOrderError as error:
                        print(error, flush=True)
        finally:
            replies.cancel()


async def run(args: argparse.Namespace) -> None:
    cfg = load()
    if not cfg.devin_api_key or not cfg.devin_org_id:
        raise SystemExit("Set DEVIN_API_KEY and DEVIN_ORG_ID for the Devin spike.")
    client = DevinClient(cfg.devin_base_url, cfg.devin_api_key, cfg.devin_org_id)
    try:
        if args.command == "sessions":
            sessions = await client.list_sessions(first=args.limit)
            for session in sessions[:args.limit]:
                status = session.status
                if session.status_detail:
                    status += f"/{session.status_detail}"
                print(
                    session.session_id, session.origin or "-", session.parent_session_id or "-",
                    status, session.created_at, " ".join(session.title.splitlines()), sep="\t",
                )
        elif args.command == "messages":
            messages = await client.list_messages(args.session_id, max_pages=sys.maxsize)
            for msg in messages[-args.last:]:
                created_at = datetime.fromtimestamp(timestamp_seconds(msg["created_at"]), UTC)
                print(f"{created_at.isoformat()}\t{msg['source']}\t{msg['message']}")
        else:
            session_id = args.session
            if args.new:
                session = await client.create_session(FRAMING)
                session_id = session.session_id
                audit(cfg.orders_log, "sent", session_id=session_id, text=FRAMING)
                print(f"Session {session_id}", flush=True)
            await chat(V3SessionTransport(
                client, session_id, poll_seconds=cfg.poll_seconds, log_path=cfg.orders_log,
            ))
    finally:
        await client.close()


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sessions = commands.add_parser("sessions", help="List recent sessions")
    sessions.add_argument("--limit", type=positive_int, default=20)
    messages = commands.add_parser("messages", help="Read recent session messages")
    messages.add_argument("session_id")
    messages.add_argument("--last", type=positive_int, default=20)
    chat_command = commands.add_parser("chat", help="Send text and stream Devin replies")
    target = chat_command.add_mutually_exclusive_group(required=True)
    target.add_argument("--session", metavar="SESSION_ID")
    target.add_argument("--new", action="store_true")
    try:
        asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
