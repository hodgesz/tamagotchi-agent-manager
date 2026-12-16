"""Devin usage this month: the sums, the month's start, DEVIN_LIMIT, and the Usage page row."""
import asyncio
import time
from datetime import datetime

import httpx
import pytest

from devin import DevinClient
from devin_usage import PACIFIC, DevinUsage, month_bounds, month_usage, parse_limit
from idle_views import limits_view

DEC_4 = datetime(2026, 12, 4, 15, 0, tzinfo=PACIFIC).timestamp()
DEC_1 = datetime(2026, 12, 1, tzinfo=PACIFIC).timestamp()
JAN_1 = datetime(2027, 1, 1, tzinfo=PACIFIC).timestamp()


def item(sid, *, acu=0.0, usd=None, updated=DEC_4 - 3600):
    out = {"session_id": sid, "acus_consumed": acu, "updated_at": updated}
    if usd is not None:
        out["on_demand_usage"] = usd
    return out


def test_month_starts_at_midnight_pacific():
    key, start, nxt = month_bounds(DEC_4)
    assert (key, start, nxt) == ("2026-12", DEC_1, JAN_1)
    assert month_bounds(DEC_1 - 1)[0] == "2026-11"  # 23:59 Pacific on Nov 30 is still November


def test_limit_is_acus_or_dollars():
    assert parse_limit("250") == (250.0, "acu")
    assert parse_limit(" $100 ") == (100.0, "usd")
    assert parse_limit("$1,000") == (1000.0, "usd")
    assert parse_limit("") is None and parse_limit("lots") is None and parse_limit("0") is None


def test_this_month_counts_what_each_session_added():
    sessions = [item("new", usd=1.25), item("old", usd=2.5), item("idle", usd=9.0, updated=DEC_1 - 60)]
    first, state = month_usage(sessions, {}, DEC_4)
    assert first == {"acu": 0.0, "usd": 3.75}  # no reading before the month: whole totals; idle sessions never count
    dec_30 = JAN_1 - 2 * 86400
    later = [item("new", usd=1.5, updated=dec_30), item("old", usd=3.0, updated=dec_30), item("idle", usd=9.0, updated=DEC_1 - 60)]
    dec, state = month_usage(later, state, dec_30)
    assert dec == {"acu": 0.0, "usd": 4.5}
    jan, state = month_usage(later, state, JAN_1 + 3600)
    assert jan == {"acu": 0.0, "usd": 0.0}  # a new month starts from the last December reading
    jan, _ = month_usage([item("old", usd=3.75, updated=JAN_1 + 7200), item("fresh", acu=4.0, updated=JAN_1 + 7200)],
                         state, JAN_1 + 7200)
    assert jan == {"acu": 4.0, "usd": 0.75}


class FakeClient:
    _org = "org-1"
    _qs_style = "flat"

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    async def _get(self, path, params):
        self.calls.append((path, params))
        return self.pages[len(self.calls) - 1]


def test_reads_every_page_and_shows_dollars_when_that_is_all(tmp_path):
    client = FakeClient([{"items": [item("a", usd=1.0)], "has_next_page": True, "end_cursor": "c1"},
                         {"items": [item("b", usd=2.0)], "has_next_page": False, "end_cursor": None}])
    reader = DevinUsage(client, path=tmp_path / "devin-usage.json", limit="", clock=lambda: DEC_4)
    assert reader.view() is None
    assert asyncio.run(reader.refresh()) is True
    assert client.calls[1] == ("/v3/organizations/org-1/sessions", {"first": 100, "after": "c1"})
    assert reader.view() == {"used": 3.0, "unit": "usd", "limit": None, "resets_at": JAN_1, "stale": False}
    assert asyncio.run(DevinUsage(FakeClient([{"items": [item("a", usd=1.0)]}]), path=tmp_path / "devin-usage.json",
                                  clock=lambda: DEC_4).refresh()) is True
    assert (tmp_path / "devin-usage.json").exists()


def test_limit_sets_the_unit(tmp_path):
    reader = DevinUsage(FakeClient([{"items": [item("a", acu=30.0, usd=5.0)]}]), path=None, limit="$50",
                        clock=lambda: DEC_4)
    asyncio.run(reader.refresh())
    assert reader.view()["unit"] == "usd" and reader.view()["used"] == 5.0 and reader.view()["limit"] == 50.0


def test_devin_errors_keep_response_text_and_private_paths_out_of_messages():
    async def scenario():
        def fail(request):
            return httpx.Response(429, text="private body", headers={"Retry-After": "17"})

        client = DevinClient("https://fake.invalid", "fake", "private-org")
        await client.close()
        async with httpx.AsyncClient(base_url="https://fake.invalid", transport=httpx.MockTransport(fail)) as http:
            client._http = http
            for call, action in ((client.get_session("private-session"), "read"),
                                 (DevinUsage(client, path=None).refresh(), "read"),
                                 (client.create_session("prompt"), "create_session"),
                                 (client.send_message("private-session", "text"), "send_message")):
                with pytest.raises(RuntimeError) as err:
                    await call
                assert str(err.value) == f"Devin API 429 {action} failed"
            with pytest.raises(httpx.HTTPStatusError) as limited:
                await client.session_page()
            assert str(limited.value) == "Devin API 429 rate limited"
            assert limited.value.response.headers["Retry-After"] == "17"

    asyncio.run(scenario())


def test_usage_page_row():
    local = time.localtime
    amount = limits_view(None, None, DEC_4, local, {"used": 4.1, "unit": "usd", "limit": None, "resets_at": JAN_1})
    row = amount["groups"][0]["rows"][0]
    assert amount["groups"][0]["logo"] == "devin" and row["label"] == "Month" and row["value"] == "$4.10"
    assert row["note"] == "resets " + time.strftime("%b ", time.localtime(JAN_1)) + str(time.localtime(JAN_1).tm_mday)
    pct = limits_view(None, None, DEC_4, local, {"used": 200.0, "unit": "acu", "limit": 250.0, "resets_at": JAN_1})
    row = pct["groups"][0]["rows"][0]
    assert row["pct"] == 80 and row["tone"] == "ahead" and "value" not in row
    assert row["note"].startswith("200.0 ACUs of 250.0 ACUs")
    stale = limits_view(None, None, DEC_4, local, {"used": 1.0, "unit": "acu", "limit": None, "resets_at": JAN_1,
                                                   "stale": True})
    assert stale["groups"][0]["rows"][0]["tone"] == "dim"


def test_too_many_sessions_keeps_the_last_reading(tmp_path):
    from devin_usage import MAX_PAGES
    pages = [{"items": [item(f"s{i}", usd=1.0)], "has_next_page": True, "end_cursor": f"c{i}"} for i in range(MAX_PAGES)]
    reader = DevinUsage(FakeClient(pages), path=tmp_path / "devin-usage.json", limit="", clock=lambda: DEC_4)
    try:
        asyncio.run(reader.refresh())
        raise AssertionError("an undercount was taken as a reading")
    except RuntimeError:
        pass
    assert reader.view() is None and not (tmp_path / "devin-usage.json").exists()
