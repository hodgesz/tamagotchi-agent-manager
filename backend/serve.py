"""Run the Busy Beaver voice backend."""

import argparse
import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack, suppress
from functools import partial
from pathlib import Path

import uvicorn
from openai import AsyncOpenAI

from agent import FrontAgent
from config import Config, load
from conversation import Conversation, SpeechOut
from devin import DevinClient
from llm import OpenAISummarizer
from order import OrderRelay
from server import create_app
from speech import SpeechToText, TextToSpeech
from stt_stream import StreamingTranscriber
from transport import V3SessionTransport
from turns import TurnBuffer


def build_app(cfg: Config, transport, summarizer, stt, tts, *, openai: AsyncOpenAI | None = None):
    async def emit(msg: dict) -> None:
        await app.state.emit(msg)

    turns = TurnBuffer(quiet_seconds=cfg.turn_quiet_seconds)
    relay = OrderRelay(cfg, transport, summarizer, turns, emit)
    if cfg.openai_api_key and openai is not None:
        agent = FrontAgent(openai, cfg.agent_model)

        def conversation_factory(speech: SpeechOut, relay: OrderRelay) -> Conversation:
            return Conversation(agent, relay, speech)

        transcriber_factory = partial(StreamingTranscriber, cfg.openai_api_key, fallback=stt)
    else:
        conversation_factory = transcriber_factory = None
    app = create_app(
        relay, cfg.secret, stt=stt, tts=tts,
        conversation_factory=conversation_factory, transcriber_factory=transcriber_factory,
    )
    return app


async def run(args: argparse.Namespace) -> None:
    cfg = load()
    if not cfg.secret or len(cfg.secret) < 16:
        raise SystemExit("Set BEAVER_SECRET to at least 16 characters for the voice backend.")
    if not cfg.openai_api_key:
        raise SystemExit("Set OPENAI_API_KEY for the voice backend.")
    if not args.replay and not (cfg.devin_api_key and cfg.devin_org_id and cfg.devin_bot_session_id):
        raise SystemExit("Set DEVIN_API_KEY, DEVIN_ORG_ID, and DEVIN_BOT_SESSION_ID.")

    async with AsyncExitStack() as resources:
        openai = await resources.enter_async_context(AsyncOpenAI(api_key=cfg.openai_api_key))
        speech_client = openai.with_options(timeout=10.0, max_retries=0)
        stt = SpeechToText(speech_client, cfg.stt_model)
        tts = TextToSpeech(speech_client, cfg.tts_model, cfg.tts_voice)

        if args.replay:
            from tests.fixture_transport import FixtureSummarizer, FixtureTransport

            fixture = json.loads(args.replay.read_text(encoding="utf-8"))
            transport = FixtureTransport(fixture, cfg.orders_log, loop=True)
            summarizer = FixtureSummarizer(fixture)
        else:
            client = DevinClient(cfg.devin_base_url, cfg.devin_api_key, cfg.devin_org_id)
            resources.push_async_callback(client.close)
            transport = V3SessionTransport(
                client, cfg.devin_bot_session_id, poll_seconds=cfg.poll_seconds, log_path=cfg.orders_log
            )
            summarizer = OpenAISummarizer(cfg.openai_api_key, cfg.llm_model, client=openai)

        app = build_app(cfg, transport, summarizer, stt, tts, openai=openai)
        if cfg.dry_run:
            print("DRY RUN", flush=True)
        logging.basicConfig()
        logging.getLogger("beaver.timing").setLevel(logging.INFO)
        logging.getLogger("beaver.server").setLevel(logging.INFO)
        logging.getLogger("order").setLevel(logging.INFO)
        logging.getLogger("transport").setLevel(logging.INFO)
        # Uvicorn's INFO logs include the WebSocket URL and its token.
        server = uvicorn.Server(uvicorn.Config(app, host=os.getenv("HOST", "127.0.0.1"), port=cfg.port, log_level="warning"))
        await server.serve()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, metavar="FIXTURE")
    with suppress(KeyboardInterrupt):
        asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
