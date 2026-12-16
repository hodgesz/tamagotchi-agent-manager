"""Configuration loaded from .env (never committed)."""
import os
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite

from dotenv import load_dotenv


DEFAULT_TURN_QUIET_SECONDS = 1.5


@dataclass
class Config:
    devin_api_key: str
    devin_org_id: str
    devin_base_url: str
    devin_bot_session_id: str
    openai_api_key: str | None
    llm_model: str = "gpt-6-luna"
    secret: str | None = None
    dry_run: bool = True
    max_order_total: Decimal = Decimal("40")
    port: int = 8787
    orders_log: str = "orders.jsonl"
    poll_seconds: float = 1.0
    stt_model: str = "gpt-transcribe"
    tts_model: str = "tts-1"
    tts_voice: str = "alloy"
    turn_quiet_seconds: float = DEFAULT_TURN_QUIET_SECONDS
    verbatim_short_replies: bool = True
    agent_model: str = "gpt-4.1-mini"


def load() -> Config:
    load_dotenv()
    max_order_total = Decimal(os.getenv("MAX_ORDER_TOTAL", "40"))
    if not max_order_total.is_finite():
        raise ValueError("MAX_ORDER_TOTAL must be a finite decimal.")
    turn_quiet_seconds = float(os.getenv("TURN_QUIET_SECONDS", str(DEFAULT_TURN_QUIET_SECONDS)))
    if not isfinite(turn_quiet_seconds) or turn_quiet_seconds < 0:
        raise ValueError("TURN_QUIET_SECONDS must be finite and nonnegative.")
    return Config(
        devin_api_key=os.getenv("DEVIN_API_KEY", ""),
        devin_org_id=os.getenv("DEVIN_ORG_ID", ""),
        devin_base_url=os.getenv("DEVIN_BASE_URL", "https://api.devin.ai"),
        devin_bot_session_id=os.getenv("DEVIN_BOT_SESSION_ID", ""),
        openai_api_key=os.getenv("OPENAI_API_KEY") or None,
        llm_model=os.getenv("LLM_MODEL", "gpt-6-luna"),
        agent_model=os.getenv("AGENT_MODEL", "gpt-4.1-mini"),
        secret=os.getenv("BEAVER_SECRET"),
        dry_run=os.getenv("DRY_RUN", "true").lower() != "false",
        max_order_total=max_order_total,
        port=int(os.getenv("PORT", "8787")),
        orders_log=os.getenv("ORDERS_LOG", "orders.jsonl"),
        poll_seconds=float(os.getenv("POLL_SECONDS", "1.0")),
        stt_model=os.getenv("STT_MODEL", "gpt-transcribe"),
        tts_model=os.getenv("TTS_MODEL", "tts-1"),
        tts_voice=os.getenv("TTS_VOICE", "alloy"),
        turn_quiet_seconds=turn_quiet_seconds,
        verbatim_short_replies=os.getenv("VERBATIM_SHORT_REPLIES", "true").lower() == "true",
    )
