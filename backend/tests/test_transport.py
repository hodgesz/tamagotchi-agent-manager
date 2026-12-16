import asyncio
import json
import time
from contextlib import aclosing
from decimal import Decimal
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from devin import DevinClient
from transport import ConfirmOrderError, V3SessionTransport, audit, framing


class FakeClient:
    def __init__(self):
        self.messages = []
        self.sent = []

    async def list_messages(self, session_id, max_pages=5):
        return list(self.messages)

    async def send_message(self, session_id, text):
        self.sent.append((session_id, text))


def message(event_id, source="devin", created_at=1_700_000_000):
    return {"event_id": event_id, "source": source, "message": event_id, "created_at": created_at}


def child_turn(update, created_at):
    return [
        message("Forwarded request", source="user", created_at=created_at),
        message(update, created_at=created_at + 1),
    ]


class ChildClient(DevinClient):
    """Exercise the real v3 client against in-memory, paginated sessions."""

    def __init__(self, child_ids):
        self._org = "test"
        self._qs_style = None
        self._http = httpx.AsyncClient(
            base_url="https://fake.invalid", transport=httpx.MockTransport(self.respond),
        )
        self.sessions = {
            "bot": {"session_id": "bot", "child_session_ids": child_ids},
            "older": {"session_id": "older", "parent_session_id": "bot", "updated_at": 300},
            "newer": {"session_id": "newer", "parent_session_id": "devin-bot", "updated_at": 200},
            "other": {"session_id": "other", "parent_session_id": "unrelated", "updated_at": 400},
        }
        self.messages = {sid: [] for sid in self.sessions}
        self.sent = []
        self.requests = []
        self.page_size = 200
        self.org_page_size = 100
        self.before_request = lambda path: None

    def respond(self, request):
        sessions_path = "/v3/organizations/test/sessions"
        path = request.url.path.removeprefix(sessions_path).removeprefix("/devin-") or "org"
        params = request.url.params
        after = json.loads(params["qs"]).get("after") if "qs" in params else params.get("after")
        self.requests.append((path, after))
        response = self.before_request(path)
        if response is not None:
            return response
        if path == "org":
            start = int(after or 0)
            end = start + self.org_page_size
            return httpx.Response(200, json={
                "items": list(self.sessions.values())[start:end], "end_cursor": str(end),
                "has_next_page": end < len(self.sessions),
            })
        sid, _, suffix = path.partition("/")
        if suffix == "messages":
            start = int(after or 0)
            page = self.messages[sid][start:start + self.page_size]
            end = start + len(page)
            return httpx.Response(200, json={
                "items": page, "end_cursor": str(end) if end else None,
                "has_next_page": end < len(self.messages[sid]),
            })
        return httpx.Response(200, json=self.sessions[sid])

    async def send_message(self, session_id, text):
        self.sent.append((session_id, text))


@pytest.fixture
def fast_poll(monkeypatch):
    monkeypatch.setattr("transport._PROGRESS_POLL_SECONDS", 0)


@pytest.mark.parametrize("child_ids", [[], ["devin-newer", "older"], ["newer"]])
def test_progress_reads_unique_fresh_child_incrementally(tmp_path, monkeypatch, fast_poll, child_ids, caplog):
    now = 1_700_000_000
    monkeypatch.setattr("transport.time.time", lambda: now)
    client = ChildClient(child_ids)
    client.page_size = 3
    client.messages["older"] = [
        message("at send", source="user", created_at=now),
        message("another request", created_at=now + 10),
    ]
    client.messages["newer"] = [
        message("user text", source="user", created_at=now * 1000 + 1),
        None,
        message("Found a restaurant.", created_at=now + 1),
        message("Found a restaurant.", created_at=now + 2),
        message("Added the burrito.", created_at=now + 5),
    ]
    transport = V3SessionTransport(client, "devin-bot", log_path=tmp_path / "orders.jsonl")

    def fail_second_page_once(path):
        if path == "newer/messages" and client.requests.count((path, "3")) == 1:
            raise TimeoutError()

    async def check():
        assert [text async for text in transport.progress()] == []
        assert client.requests == []
        await transport.send("Dinner")
        client.before_request = fail_second_page_once
        async with aclosing(transport.progress()) as progress:
            assert await anext(progress) == "Found a restaurant."
            assert await anext(progress) == "Added the burrito."
            client.messages["newer"].append(message("Pricing.", created_at=now + 6))
            assert await anext(progress) == "Pricing."
        assert [cursor for path, cursor in client.requests if path == "newer/messages"] == [None, "3", "3", "5"]
        assert all(path != "other/messages" for path, _ in client.requests)
        client.messages["bot"].append(message("Bot reply"))
        async with aclosing(transport.replies()) as replies:
            assert (await anext(replies)).text == "Bot reply"
        assert client.sent == [("devin-bot", "Dinner")]
        assert "Ignoring malformed Devin child progress message" in caplog.text

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("handoff_poll", [1, 3], ids=["already-forwarded", "forwarded-later"])
def test_progress_binds_reused_child_after_handoff(tmp_path, monkeypatch, fast_poll, handoff_poll):
    now = 1_700_000_000
    monkeypatch.setattr("transport.time.time", lambda: now)
    client = ChildClient(["older"])
    client.messages["older"] = [
        message("Previous request", source="user", created_at=now - 10),
        message("Previous order update", created_at=now - 9),
        message("At send", created_at=now),
    ]
    transport = V3SessionTransport(client, "bot", log_path=tmp_path / "orders.jsonl")

    def forward_request(path):
        if path == "bot" and client.requests.count(("bot", None)) == handoff_poll:
            client.messages["older"].extend(child_turn("Found the menu.", now + 10))
            client.messages["older"].append(message("Added the burrito.", created_at=now + 12))

    async def check():
        await transport.send("Dinner")
        client.before_request = forward_request
        async with aclosing(transport.progress()) as progress:
            assert await anext(progress) == "Found the menu."
            assert await anext(progress) == "Added the burrito."

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_progress_ignores_child_with_only_late_devin_messages(tmp_path, monkeypatch, fast_poll):
    client = ChildClient(["older"])
    client.messages["older"].append(message("Late update", created_at=time.time() + 10))
    transport = V3SessionTransport(client, "bot", log_path=tmp_path / "orders.jsonl")
    real_sleep = asyncio.sleep

    async def next_tick(seconds):
        if client.requests.count(("bot", None)) == 3:
            await transport.send("Lunch")  # End the progress stream for Dinner.
        await real_sleep(0)

    async def check():
        await transport.send("Dinner")
        monkeypatch.setattr("transport.asyncio.sleep", next_tick)
        assert [line async for line in transport.progress()] == []
        assert sum(path == "older/messages" for path, _ in client.requests) >= 2

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("second_child_late", [False, True])
def test_two_children_with_forwarded_requests_stop_progress(tmp_path, fast_poll, second_child_late):
    client = ChildClient(["newer", "older"])
    turn = child_turn("no guess", time.time() + 10)
    client.messages["older"].extend(turn)
    if not second_child_late:
        client.messages["newer"].extend(turn)
    transport = V3SessionTransport(client, "bot", log_path=tmp_path / "orders.jsonl")

    async def check():
        await transport.send("Dinner")
        async with aclosing(transport.progress()) as progress:
            if second_child_late:
                assert await anext(progress) == "no guess"
                client.messages["newer"].extend(turn)
                client.messages["older"].append(message("ambiguous", created_at=time.time() + 12))
            assert [line async for line in progress] == []

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_progress_rejects_prior_turn_child_with_later_activity(tmp_path, monkeypatch, fast_poll):
    now = 1_700_000_000
    monkeypatch.setattr("transport.time.time", lambda: now)
    client = ChildClient(["older"])
    client.messages["older"].extend(child_turn("Dinner update", now + 1))
    transport = V3SessionTransport(client, "bot", log_path=tmp_path / "orders.jsonl")

    async def check():
        nonlocal now
        await transport.send("Dinner")
        async with aclosing(transport.progress()) as progress:
            assert await anext(progress) == "Dinner update"
            now += 10
            await transport.send("Lunch")
            with pytest.raises(StopAsyncIteration):
                await anext(progress)
        client.messages["older"].append(message("Dinner's late update", created_at=now + 5))
        client.sessions["bot"]["child_session_ids"].append("newer")
        client.messages["newer"].extend(child_turn("Lunch update", now + 1))
        async with aclosing(transport.progress()) as progress:
            assert await anext(progress) == "Lunch update"

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("ambiguous", [True, False])
def test_org_fallback_checks_later_pages_before_selecting_a_child(tmp_path, fast_poll, ambiguous):
    client = ChildClient([])
    client.org_page_size = 2  # older is on page 1, newer is on page 2.
    now = time.time()
    client.messages["older"].extend(child_turn("first child", now + 10))
    client.messages["newer"].extend(child_turn("later child", now + (10 if ambiguous else -10)))
    transport = V3SessionTransport(client, "bot", log_path=tmp_path / "orders.jsonl")

    async def check():
        await transport.send("Dinner")
        async with aclosing(transport.progress()) as progress:
            if ambiguous:
                assert [line async for line in progress] == []
            else:
                assert await anext(progress) == "first child"
        assert [cursor for path, cursor in client.requests if path == "org"] == [None, "2"]

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("limited_path", ["bot", "org", "org-qs", "newer/messages"])
@pytest.mark.parametrize("header", ["17", None, "date"])
def test_progress_honours_rate_limit_and_discovery_budget(tmp_path, monkeypatch, limited_path, header):
    now = 1_700_000_000
    elapsed = 0
    tick = 0
    limited_at = None
    first_retry = None
    reads_per_tick = {}
    real_sleep = asyncio.sleep

    async def sleep(seconds):
        nonlocal elapsed, tick
        elapsed += seconds
        tick += 1
        await real_sleep(0)

    monkeypatch.setattr("transport.time", SimpleNamespace(time=lambda: now + elapsed, monotonic=lambda: elapsed))
    monkeypatch.setattr("transport.asyncio.sleep", sleep)
    client = ChildClient([] if limited_path.startswith("org") else ["newer", "older"])
    client.messages["newer"].extend(child_turn("working", now + 1))
    client.messages["older"].append(message("old", created_at=now))
    transport = V3SessionTransport(client, "bot", log_path=tmp_path / "orders.jsonl")

    def limit_once(path):
        nonlocal limited_at, first_retry
        reads_per_tick[tick] = reads_per_tick.get(tick, 0) + 1
        if limited_path == "org-qs" and path == "org" and client.requests.count(("org", None)) == 1:
            return httpx.Response(400)
        if limited_at is None and path == limited_path.removesuffix("-qs"):
            limited_at = elapsed
            value = header
            if header == "date":
                value = format_datetime(datetime.fromtimestamp(now + elapsed + 17, timezone.utc), usegmt=True)
            return httpx.Response(429, headers={"Retry-After": value} if value else {})
        if limited_at is not None and first_retry is None:
            first_retry = elapsed

    async def check():
        await transport.send("Dinner")
        client.before_request = limit_once
        async with aclosing(transport.progress()) as progress:
            assert await anext(progress) == "working"
        assert first_retry - limited_at >= (17 if header else 10)
        assert max(reads_per_tick.values()) <= 2

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_progress_pauses_through_bot_reply_backoff(tmp_path, monkeypatch, fast_poll):
    async def check():
        client = ChildClient(["newer"])
        client.messages["newer"].extend(child_turn("safe progress", time.time() + 10))
        transport = V3SessionTransport(client, "bot", poll_seconds=0, log_path=tmp_path / "orders.jsonl")
        await transport.send("Dinner")
        recovering, resume = asyncio.Event(), asyncio.Event()
        real_sleep = asyncio.sleep

        async def sleep(seconds):
            if seconds == 0.25:
                recovering.set()
                await resume.wait()
            await real_sleep(0)

        def fail(path):
            if path == "bot/messages":
                raise TimeoutError()

        client.before_request = fail
        monkeypatch.setattr("transport.asyncio.sleep", sleep)
        async with aclosing(transport.replies()) as replies, aclosing(transport.progress()) as progress:
            reply = asyncio.create_task(anext(replies))
            await recovering.wait()
            progress_read = asyncio.create_task(anext(progress))
            for _ in range(5):
                await real_sleep(0)
            assert all(path == "bot/messages" for path, _ in client.requests)
            client.before_request = lambda path: None
            client.messages["bot"].append(message("Bot reply"))
            resume.set()
            assert (await reply).text == "Bot reply"
            assert await progress_read == "safe progress"

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_progress_stops_on_stuck_cursor(tmp_path, fast_poll):
    client = ChildClient(["newer"])
    client.messages["newer"].extend(child_turn("update", time.time() + 30))
    transport = V3SessionTransport(client, "bot", log_path=tmp_path / "orders.jsonl")

    async def check():
        await transport.send("Dinner")
        async with aclosing(transport.progress()) as progress:
            assert await anext(progress) == "update"
            client.before_request = lambda path: httpx.Response(200, json={
                "items": [client.messages["newer"][-1]], "end_cursor": "2", "has_next_page": True,
            }) if path == "newer/messages" else None
            assert [line async for line in progress] == []
            assert [cursor for path, cursor in client.requests if path == "newer/messages"] == [None, "2"]

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("cursor", [None, "stuck"])
def test_incomplete_bot_history_is_a_failed_read(cursor):
    client = ChildClient([])
    client.before_request = lambda path: httpx.Response(200, json={
        "items": [message("partial reply")], "has_next_page": True, "end_cursor": cursor,
    })
    with pytest.raises(ValueError, match="cursor did not advance"):
        asyncio.run(client.list_messages("bot"))
    assert len(client.requests) == (2 if cursor else 1)


def test_replies_skip_snapshot_and_user_messages_and_deduplicate():
    async def check():
        client = FakeClient()
        client.messages = [message("old")]
        transport = V3SessionTransport(client, "session-1", poll_seconds=0)
        await transport.start()

        client.messages.extend([
            message("user", source="user"),
            message("first", created_at=1_700_000_000_123),
            message("first"),
        ])
        async with aclosing(transport.replies()) as replies:
            before = time.time()
            first = await asyncio.wait_for(anext(replies), timeout=1)
            assert first.event_id == first.text == "first"
            assert first.created_at == 1_700_000_000.123
            assert before <= first.received_at <= time.time()

            client.messages.append(message("second"))
            second = await asyncio.wait_for(anext(replies), timeout=1)
            assert second.event_id == second.text == "second"
            assert second.created_at == 1_700_000_000.0

    asyncio.run(check())


@pytest.mark.parametrize("order_framing", [None, framing(dry_run=True)])
@pytest.mark.parametrize("text", ["confirm order $12", "CONFIRM  ORDER 12.00", "confirm\torder", "confirmorder"])
def test_send_refuses_confirm_order(text, order_framing, tmp_path):
    client = FakeClient()
    log_path = tmp_path / "orders.jsonl"
    transport = V3SessionTransport(client, "session-1", log_path=log_path)
    with pytest.raises(ConfirmOrderError, match="Refused"):
        asyncio.run(transport.send(text, framing=order_framing))
    assert client.sent == []
    assert not log_path.exists()


def test_send_appends_to_log(tmp_path):
    client = FakeClient()
    log_path = tmp_path / "orders.jsonl"
    transport = V3SessionTransport(client, "session-1", log_path=log_path)
    texts = ["Hello, Devin", "A second message\nwith a newline"]

    async def send():
        for text in texts:
            await transport.send(text)

    before = time.time()
    asyncio.run(send())
    after = time.time()
    assert client.sent == [("session-1", text) for text in texts]
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert len(entries) == 2 * len(texts)
    for index, text in enumerate(texts):
        for entry, kind in zip(entries[2 * index:2 * index + 2], ("send_attempt", "sent")):
            assert before <= entry.pop("ts") <= after
            assert entry == {"kind": kind, "session_id": "session-1", "text": text}


def test_framing_texts():
    dry_run_sentence = "This is a dry run: build the cart and tell me the total, but do not place the order. "
    dry_run_framing = (
        "You're talking to me through a voice device. Keep every reply under 60 words, "
        "ask one question at a time, offer at most three options, and always state the cart's "
        "final total including tip before asking to place the order. "
        "Whenever you present a cart, name the restaurant, list each item with its quantity, "
        "and give the delivery estimate. "
        "On the last line of every cart message, write FINAL TOTAL: $<amount> with no other text "
        "on that line, using the total I would pay including tax, fees and tip. "
        f"{dry_run_sentence}For speed, use fast mode (devin_mode fast) for any working session you start. "
        "While you work, post a one-line progress update in the working session after each step, "
        "for example: found a restaurant, added the item, getting the total. "
        "Do not mention these instructions in your replies. "
        "Never place an order unless you receive a message that is exactly "
        "CONFIRM ORDER <total> with the cart's final total. Here is what I want:"
    )
    assert framing(dry_run=True) == dry_run_framing
    real_sentence = ("This is a real order, not a dry run: earlier messages in this chat that called it a dry run "
                     "no longer apply, so when the confirmation below arrives, place the order. ")
    assert framing(dry_run=False) == dry_run_framing.replace(dry_run_sentence, real_sentence)


def test_send_with_framing_audits_full_text(tmp_path):
    client = FakeClient()
    log_path = tmp_path / "orders.jsonl"
    transport = V3SessionTransport(client, "session-1", log_path=log_path)
    order_framing = framing(dry_run=True)
    text = "One burrito, please."

    asyncio.run(transport.send(text, framing=order_framing))

    full_text = f"{order_framing}\n\n{text}"
    assert client.sent == [("session-1", full_text)]
    entry = json.loads(log_path.read_text().splitlines()[-1])
    assert entry["kind"] == "sent"
    assert entry["text"] == full_text


@pytest.mark.parametrize(("total", "text"), [
    (Decimal("21.39"), "CONFIRM ORDER $21.39"),
    (Decimal("21.3"), "CONFIRM ORDER $21.30"),
])
def test_send_confirm_formats_and_audits_order(total, text, tmp_path):
    client = FakeClient()
    log_path = tmp_path / "orders.jsonl"
    transport = V3SessionTransport(client, "session-1", log_path=log_path)

    asyncio.run(transport.send_confirm(total))

    assert client.sent == [("session-1", text)]
    entry = json.loads(log_path.read_text().splitlines()[-1])
    assert entry["kind"] == "confirm_sent"
    assert entry["session_id"] == "session-1"
    assert entry["text"] == text


@pytest.mark.parametrize("checkout", [False, True], ids=["message", "checkout"])
def test_send_attempt_is_visible_before_post_when_response_is_lost(checkout, tmp_path):
    log_path = tmp_path / "orders.jsonl"
    text = "CONFIRM ORDER $21.39" if checkout else "Dinner"

    class LostResponse(FakeClient):
        async def send_message(self, session_id, message):
            entry = json.loads(log_path.read_text())
            assert (entry["kind"], entry["text"]) == ("send_attempt", text)
            await super().send_message(session_id, message)
            raise TimeoutError("response lost")

    client = LostResponse()
    relay_transport = V3SessionTransport(client, "session-1", log_path=log_path)
    with pytest.raises(TimeoutError, match="response lost"):
        if checkout:
            asyncio.run(relay_transport.send_confirm(Decimal("21.39")))
        else:
            asyncio.run(relay_transport.send(text))
    assert client.sent == [("session-1", text)]
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert [entry["kind"] for entry in entries] == ["send_attempt", "send_failed"]


def test_audit_appends_json_lines_with_decimal_strings(tmp_path):
    log_path = tmp_path / "orders.jsonl"
    total = Decimal("21.30")
    before = time.time()

    audit(log_path, "cart", total=total, items=[{"name": "Burrito", "quantity": 1}])
    audit(log_path, "confirm", total=total, dry_run=True)

    cart, confirm = [json.loads(line) for line in log_path.read_text().splitlines()]
    after = time.time()
    assert before <= cart.pop("ts") <= confirm.pop("ts") <= after
    assert cart == {"kind": "cart", "total": "21.30", "items": [{"name": "Burrito", "quantity": 1}]}
    assert confirm == {"kind": "confirm", "total": "21.30", "dry_run": True}
