import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import cli
import order
from config import Config
from llm import Item, Summary
from order import OrderRelay


@pytest.mark.parametrize("manual_speak", [False, True], ids=["automatic", "manual"])
@pytest.mark.parametrize("dry_run", [False, True], ids=["live", "dry-run"])
def test_cli_simulates_device_events_only_in_dry_run(tmp_path, monkeypatch, capsys, dry_run, manual_speak):
    async def check():
        log_path = tmp_path / "orders.jsonl"
        cfg = Config("", "", "", "fixture", None, dry_run=dry_run, orders_log=log_path, turn_quiet_seconds=0.75)
        summary = Summary("Your cart is ready.", "cart", Decimal("21.39"), "$21.39", [Item("Burrito", 1)], None)
        summarizer = SimpleNamespace(summarize=AsyncMock(return_value=summary))
        transport = SimpleNamespace(replies=lambda: None, send_confirm=AsyncMock())
        cart_spoken = asyncio.Event()
        client_events = []

        class RecordingRelay(OrderRelay):
            async def handle_client(self, msg):
                client_events.append(msg)
                await super().handle_client(msg)

        async def deliver_cart(replies, turns, on_group, **kwargs):
            assert turns.quiet_seconds == 0.75
            await on_group("FINAL TOTAL: $21.39")
            cart_spoken.set()

        async def input_lines():
            await cart_spoken.wait()
            yield "/done"
            yield "/hold"
            yield "/quit"

        monkeypatch.setattr(cli, "OrderRelay", RecordingRelay)
        monkeypatch.setattr(order, "pump", deliver_cart)
        monkeypatch.setattr(cli, "stdin_lines", input_lines)
        await cli.run_relay(cfg, transport, summarizer, manual_speak)

        transport.send_confirm.assert_not_awaited()
        if dry_run:
            cart, confirm = map(json.loads, log_path.read_text().splitlines())
            assert cart["kind"] == "cart"
            assert (confirm["kind"], confirm["dry_run"], confirm["total"]) == ("confirm", True, "21.39")
        else:
            assert client_events == []
            assert "Live confirms only come from the device's on-screen hold." in capsys.readouterr().out

    asyncio.run(asyncio.wait_for(check(), timeout=1))
