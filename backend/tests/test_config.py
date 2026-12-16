import asyncio
from argparse import Namespace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import config
import serve


@pytest.fixture(autouse=True)
def isolate_config_env(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    for name in (
        "DEVIN_API_KEY", "DEVIN_ORG_ID", "DEVIN_BASE_URL", "DEVIN_BOT_SESSION_ID",
        "OPENAI_API_KEY", "LLM_MODEL", "BEAVER_SECRET", "DRY_RUN", "MAX_ORDER_TOTAL",
        "PORT", "ORDERS_LOG", "POLL_SECONDS", "TURN_QUIET_SECONDS", "VERBATIM_SHORT_REPLIES",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(("value", "expected"), [
    (None, True), ("false", False), ("False", False), ("true", True),
    ("garbage", True), (" false ", True),
])
def test_dry_run_parsing(value, expected, monkeypatch):
    if value is not None:
        monkeypatch.setenv("DRY_RUN", value)
    assert config.load().dry_run is expected


def test_load_defaults():
    cfg = config.load()
    assert cfg.llm_model == "gpt-6-luna"
    assert cfg.openai_api_key is None
    assert cfg.secret is None
    assert isinstance(cfg.max_order_total, Decimal)
    assert cfg.max_order_total == Decimal("40")
    assert cfg.port == 8787
    assert cfg.orders_log == "orders.jsonl"
    assert cfg.poll_seconds == 1.0
    assert cfg.turn_quiet_seconds == 1.5
    assert cfg.verbatim_short_replies is True


def test_load_env_overrides(monkeypatch):
    monkeypatch.setenv("DEVIN_BOT_SESSION_ID", "devin-test")
    monkeypatch.setenv("MAX_ORDER_TOTAL", "18.75")
    monkeypatch.setenv("PORT", "8877")
    monkeypatch.setenv("ORDERS_LOG", "test-orders.jsonl")
    monkeypatch.setenv("POLL_SECONDS", "0.25")
    monkeypatch.setenv("TURN_QUIET_SECONDS", "0.75")
    monkeypatch.setenv("VERBATIM_SHORT_REPLIES", "false")

    cfg = config.load()

    assert cfg.devin_bot_session_id == "devin-test"
    assert cfg.max_order_total == Decimal("18.75")
    assert cfg.port == 8877
    assert cfg.orders_log == "test-orders.jsonl"
    assert cfg.poll_seconds == 0.25
    assert cfg.turn_quiet_seconds == 0.75
    assert cfg.verbatim_short_replies is False


@pytest.mark.parametrize("value", ["-1", "NaN", "Infinity"])
def test_invalid_turn_quiet_gap_is_rejected(value, monkeypatch):
    monkeypatch.setenv("TURN_QUIET_SECONDS", value)
    with pytest.raises(ValueError, match="TURN_QUIET_SECONDS"):
        config.load()


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_order_cap_is_rejected(value, monkeypatch):
    monkeypatch.setenv("MAX_ORDER_TOTAL", value)
    with pytest.raises(ValueError, match="MAX_ORDER_TOTAL"):
        config.load()


@pytest.mark.parametrize("secret", [None, "", "x" * 15])
def test_serve_requires_secret(secret, monkeypatch):
    if secret is not None:
        monkeypatch.setenv("BEAVER_SECRET", secret)
    with pytest.raises(SystemExit, match="BEAVER_SECRET to at least 16 characters"):
        asyncio.run(serve.run(Namespace(replay=None)))


@pytest.mark.parametrize("replay", [None, Path(__file__).parent / "fixtures" / "burrito.json"])
def test_serve_requires_openai_key(monkeypatch, replay):
    monkeypatch.setenv("BEAVER_SECRET", "x" * 16)
    if replay is None:
        for name in ("DEVIN_API_KEY", "DEVIN_ORG_ID", "DEVIN_BOT_SESSION_ID"):
            monkeypatch.setenv(name, "unused")
    monkeypatch.setattr(serve, "AsyncOpenAI", lambda **kwargs: pytest.fail("unexpected OpenAI client"))
    start = AsyncMock()
    monkeypatch.setattr(serve.uvicorn.Server, "serve", start)
    with pytest.raises(SystemExit, match="Set OPENAI_API_KEY for the voice backend"):
        asyncio.run(serve.run(Namespace(replay=replay)))
    start.assert_not_awaited()
