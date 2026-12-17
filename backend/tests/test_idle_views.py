"""The idle carousel's data (idle_views.py): pure, with UTC standing in for local time so the clock is fixed."""
from __future__ import annotations

import calendar
import json
import time

from fastapi.testclient import TestClient

from device_link import device_board
from idle_views import (IdleFeed, OrderLog, clock_at, fit, idle_board, idle_key, last_cart, limits_view, order_text,
                        today_view)
from test_watch import SECRET, WavSpeaker
from watch_serve import create_watch_app

LOCAL = time.gmtime


def at(day: int, hour: int, minute: int = 0) -> float:
    """December 2026, UTC: Tuesday the 1st, Wednesday the 2nd."""
    return float(calendar.timegm((2026, 12, day, hour, minute, 0)))


NOW = at(1, 15, 12)  # Tuesday 3:12 PM
HOURS = [0] * 8 + [12, 44, 26, 33, 57, 57, 54, 24] + [0] * 8
CART = {"items": [{"name": "squash and pinto bean burrito", "quantity": 1}], "store": "Demo Taqueria"}


def usage(**changes):
    view = {"window": "five hour", "used": 48, "week": 62, "fable": 79, "stale": False,
            "resets_at": at(1, 18, 30), "week_resets_at": at(2, 22), "fable_resets_at": at(2, 22),
            "tones": {"used": "normal", "week": "good", "fable": "good"}}
    view.update(changes)
    return view


CODEX = [{"label": "5h", "used": 7.0, "resets_at": at(1, 19)}, {"label": "wk", "used": 1.0, "resets_at": at(7, 10)}]
GITHUB = {
    "queue": {"title": "Waiting on people", "sub": "Your pull requests, outside the agents",
              "rows": [{"icon": "fail", "title": "Fix the login redirect", "where": "webapp #431 - CI failed", "age": 720}],
              "empty": "Nothing on GitHub needs you.", "footer": "12 open PRs - 1 to review"},
    "dam": {"title": "This week's dam", "sub": "3 PRs merged this week", "logs": 3,
            "ticker": "PR #6 merged - busy-beaver - 2h ago", "empty": "No logs yet. Last merge: admin #743, Nov 18."},
    "stale": False,
}


def snapshot(sessions=(), card=None, **changes):
    snap = {"sessions": list(sessions), "card": card, "agent_time": {"busy": 5 * 3600 + 7 * 60, "agents": 30000, "peak": 5},
            "usage": usage(), "now": NOW}
    snap.update(changes)
    return snap


def session(state, since):
    return {"id": f"claude:{state}", "state": state, "since": since, "name": "app", "tag": "APP", "agent": "Claude Code"}


def board(snap=None, now=NOW, **kwargs):
    args = {"local": LOCAL, "hours": HOURS, "github": GITHUB, "codex_windows": CODEX, "last_order": CART,
            "started": now - 3600}
    args.update(kwargs)
    return idle_board(snap or snapshot([session("finished", now - 300)]), now=now, **args)


def test_a_quiet_afternoon_builds_every_view_per_the_contract():
    idle = board()
    assert idle == {
        "active": True, "order": ["today", "limits", "queue", "dam", "hungry"], "home": "today",
        "clock": 15 * 3600 + 12 * 60, "night_in": 300,
        "today": {"busy": "5h 07m", "peak": "up to 5 agents at once", "line": "Five hours. Your agents are busy beavers.",
                  "start": 8, "hours": [12, 44, 26, 33, 57, 57, 54, 24], "slots": 12},
        "limits": {"title": "Usage", "sub": "Plenty for a long task right now", "groups": [
            {"logo": "claude", "rows": [
                {"label": "5 hours", "pct": 48, "tone": "normal", "note": "resets 6:30 PM"},
                {"label": "Week", "pct": 62, "tone": "good", "note": "resets Wed 10 PM"},
                {"label": "Fable", "pct": 79, "tone": "good", "note": "resets Wed 10 PM"}]},
            {"logo": "codex", "rows": [  # Codex says when it resets too (Dec 4)
                {"label": "5 hours", "pct": 7, "tone": "normal", "note": "resets 7 PM"},
                {"label": "Week", "pct": 1, "tone": "good", "note": "resets Mon 10 AM"}]}]},
        "queue": {k: v for k, v in GITHUB["queue"].items()},
        "dam": {k: v for k, v in GITHUB["dam"].items()},
        "hungry": {"title": "DevinDash", "line": "Your agents worked 5h 07m. You earned a burrito.",
                   "hint": "Tap to load your past orders.", "stale": True,
                   "last": "Last time: squash and pinto bean burrito - Demo Taqueria",
                   "note": "Only past orders. You confirm before it orders."},
        "night": {"line1": "All quiet. Agents worked 5h 07m today.", "line2": "Claude's 5 hours reset at 6:30 PM."},
    }
    assert json.loads(json.dumps(idle)) == idle  # plain JSON for the board message


def test_the_carousel_waits_for_two_quiet_minutes_with_nothing_running_and_no_card():
    assert board(snapshot([session("finished", NOW - 119)]))["active"] is False
    assert board(snapshot([session("finished", NOW - 120)]))["active"] is True
    assert board(started=NOW - 60)["active"] is False  # the lab started a minute ago
    assert board(snapshot([session("finished", NOW - 600)], card={"state": "finished"}))["active"] is False
    for state in ("working", "waiting", "error"):
        idle = board(snapshot([session(state, NOW - 3600)]))
        assert idle["active"] is False and idle["night_in"] == -1
    assert board(snapshot([]), started=None)["active"] is True  # nothing known: quiet


def test_night_may_show_after_ten_quiet_minutes_or_at_once_in_the_evening():
    assert board(snapshot([session("finished", NOW - 300)]))["night_in"] == 300
    assert board(snapshot([session("finished", NOW - 900)]))["night_in"] == 0
    assert board(snapshot([]), started=NOW - 150)["night_in"] == 450  # no sessions: quiet since the lab started
    evening, early = at(1, 20, 5), at(2, 6, 59)
    assert board(snapshot([session("finished", evening - 130)]), now=evening)["night_in"] == 0
    assert board(snapshot([session("finished", early - 130)]), now=early)["night_in"] == 0
    assert board(snapshot([session("finished", at(2, 7) - 130)]), now=at(2, 7))["night_in"] == 470


def test_hungry_is_home_at_lunch_and_dinner_unless_the_nudge_is_off():
    homes = {f"{h}:{m:02d}": board(now=at(1, h, m))["home"] for h, m in ((11, 29), (11, 30), (13, 29), (13, 30),
                                                                         (17, 59), (18, 0), (19, 59), (20, 0))}
    assert homes == {"11:29": "today", "11:30": "hungry", "13:29": "hungry", "13:30": "today",
                     "17:59": "today", "18:00": "hungry", "19:59": "hungry", "20:00": "today"}
    assert board(now=at(1, 12), meal_nudge=False)["home"] == "today"


def test_views_without_data_are_left_out():
    idle = board(snapshot([session("finished", NOW - 300)], usage=None), github=None, codex_windows=None)
    # Usage always shows, empty with why (Codex, Dec 4): Choosing "Usage" in the control center must land somewhere.
    assert idle["order"] == ["today", "limits", "hungry"] and idle["limits"]["groups"] == []
    assert idle["queue"] is None and idle["dam"] is None
    only_codex = board(snapshot([session("finished", NOW - 300)], usage=None))
    assert [g["logo"] for g in only_codex["limits"]["groups"]] == ["codex"]
    no_day = board(snapshot([session("finished", NOW - 300)], agent_time=None), now=at(1, 12))
    assert no_day["today"] is None and no_day["order"][0] == "limits" and no_day["home"] == "hungry"
    assert board(snapshot([session("finished", NOW - 300)], agent_time=None, usage=None), github=None, codex_windows=None,
                 now=at(1, 16))["home"] == "hungry"  # today is not there: the first view is home


def test_limits_sub_line_warns_on_the_five_hours_then_on_weekly_pace():
    def sub(claude=None, codex=None):
        return limits_view(claude, codex, NOW, LOCAL)["sub"]

    assert sub(usage()) == "Plenty for a long task right now"
    assert sub(usage(used=70, tones={"used": "ahead", "week": "good", "fable": "good"})) == "Getting close on Claude's 5 hours"
    assert sub(usage(used=72), [{"label": "5h", "used": 81.0, "resets_at": None}]) == "Getting close on Codex's 5 hours"
    assert sub(usage(tones={"used": "normal", "week": "over", "fable": "good"})) == "Claude is over pace this week"
    assert sub(usage(tones={"used": "normal", "week": "good", "fable": "over"})) == "Fable is over pace this week"
    assert sub(None, [{"label": "wk", "used": 90.0, "resets_at": NOW + 6 * 86400}]) == "Codex is over pace this week"
    assert sub(usage(used=95, tones={"used": "over", "week": "over", "fable": "good"})) == "Getting close on Claude's 5 hours"
    stale = limits_view(usage(stale=True), None, NOW, LOCAL)
    assert stale["sub"] == "Claude's reading is old. Is the Mac online?"
    assert {r["tone"] for r in stale["groups"][0]["rows"]} == {"dim"}
    assert [r["note"] for r in stale["groups"][0]["rows"]] == ["resets 6:30 PM", "resets Wed 10 PM", "resets Wed 10 PM"]
    assert limits_view(None, None, NOW, LOCAL) == {
        "title": "Usage", "sub": "No usage readings yet. They show up within a few minutes.", "groups": []}


def test_limits_notes_say_only_when_each_resets():  # the color is the pace: no "on pace" words (Dec 4)
    weekly_only = limits_view(usage(window="weekly", used=55, week=None, resets_at=at(2, 22),
                                    tones={"used": "ahead", "week": "dim", "fable": "dim"}, fable=None), None, NOW, LOCAL)
    assert weekly_only["groups"][0]["rows"] == [{"label": "Week", "pct": 55, "tone": "ahead", "note": "resets Wed 10 PM"}]
    past = limits_view(usage(resets_at=NOW - 60, week_resets_at=None), None, NOW, LOCAL)["groups"][0]["rows"]
    assert past[0]["note"] == "" and past[1]["note"] == ""  # no reset time to say: nothing
    assert limits_view(usage(used=104), None, NOW, LOCAL)["groups"][0]["rows"][0]["pct"] == 100


def test_the_devindash_page_lists_the_three_latest_past_orders():
    """Dec 4: all three past orders Devin read, not only the last one; nothing when DoorDash is signed out."""
    recent = [{"restaurant": "Demo Noodles", "items": "1x Noodles (Sesame)", "price": "$22.80", "last": "Apr 16"},
              {"restaurant": "The Demo Deli", "items": "1x Bean Wrap (no corn or peppers)", "last": "Apr 12"},
              {"restaurant": "Demo Bowls", "items": "1x Rice Bowl (add peas)", "last": "Apr 11"},
              {"restaurant": "A fourth one", "items": "x", "last": "Apr 1"}]
    orders = board(food_recent=recent)["hungry"]["orders"]
    assert [o["restaurant"] for o in orders] == ["Demo Noodles", "The Demo Deli", "Demo Bowls"]
    assert orders[0] == {"restaurant": "Demo Noodles", "items": "Noodles (Sesame)", "when": "Apr 16"}
    assert "orders" not in board()["hungry"]  # replay and tests: the single last order, as before
    assert "orders" not in board(food_recent=recent, food_signed_out=True)["hungry"]  # signed out: none shown


def test_reset_times_read_like_a_clock():
    assert clock_at(at(1, 18, 30), NOW, LOCAL) == "6:30 PM"
    assert clock_at(at(1, 18, 0) - 20, NOW, LOCAL) == "6 PM"  # to the nearest minute
    assert clock_at(at(2, 22), NOW, LOCAL) == "Wed 10 PM"
    assert clock_at(at(2, 0, 5), NOW, LOCAL) == "Wed 12:05 AM"
    assert clock_at(at(1, 12), NOW, LOCAL) == "12 PM"


def test_today_bars_start_by_8_or_earlier_and_always_reach_the_current_hour():
    lt = lambda h: time.gmtime(at(1, h, 30))  # noqa: E731
    day = {"busy": 600, "peak": 1}
    early = [0] * 6 + [10, 20] + [0] * 16
    assert today_view(day, early, lt(9)) == {"busy": "10m", "peak": "one agent at a time", "line": "10 minutes so far. Warming up.",
                                             "start": 6, "hours": [10, 20, 0, 0], "slots": 12}
    late = today_view(day, HOURS, lt(23))
    assert (late["start"], late["slots"], len(late["hours"])) == (8, 16, 16)
    night_owl = today_view(day, [0, 0, 30] + [0] * 21, lt(22))
    assert (night_owl["start"], night_owl["slots"], len(night_owl["hours"])) == (7, 16, 16)  # 2 AM would not fit
    dawn = today_view({"busy": 0, "peak": 0}, None, lt(6))
    assert (dawn["start"], dawn["hours"], dawn["slots"], dawn["peak"], dawn["line"]) == (6, [0], 12, "", "No agent work yet today.")
    assert today_view({"busy": 3700, "peak": 2}, HOURS, lt(12))["line"] == "One hour. Good start."


def test_hungry_rotates_its_line_by_the_hour_and_names_the_last_order():
    lines = {board(now=at(1, h))["hungry"]["line"] for h in range(12, 15)}
    assert lines == {"Your agents worked 5h 07m. You earned a burrito.", "Agents don't eat. You do.",
                     "Lunch? Your agents can wait."}
    short_day = snapshot([session("finished", NOW - 300)], agent_time={"busy": 1800, "peak": 1})
    assert {board(short_day, now=at(1, h))["hungry"]["line"] for h in range(12, 15)} == {
        "Agents don't eat. You do.", "Lunch? Your agents can wait."}  # under an hour: nothing earned yet
    assert board(last_order=None)["hungry"]["last"] == ""  # no last order: no card
    # After the first use only the note goes away.
    later = board(food_first=False)["hungry"]
    assert (later["title"], later["hint"], later["note"]) == ("DevinDash", "Tap to load your past orders.", "")
    assert order_text({"items": [{"name": "taco", "quantity": 2}], "store": "Demo Tacos"}) == "Last time: 2x taco - Demo Tacos"
    assert order_text({"items": [{"name": "Café crème", "quantity": 1}], "store": ""}) == "Last time: Cafe creme"


def test_every_string_is_ascii_and_within_the_limits_whatever_comes_in():
    loud = "Ünïcödé “quotes” — and a very long tail that keeps going and going past every limit there is"
    github = {"queue": {"title": loud, "sub": loud, "rows": [{"icon": "boom", "title": loud, "where": loud, "age": -5}] * 5,
                        "empty": loud, "footer": loud},
              "dam": {"title": loud, "sub": loud, "logs": -2, "ticker": loud, "empty": loud}}
    idle = board(github=github, last_order={"items": [{"name": loud, "quantity": 1}], "store": loud})
    limits = {"title": 24, "where": 40, "label": 10, "last": 110}  # the last order slides on the device (Dec 4)

    def walk(value, key="", in_rows=False):
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, k, in_rows)
        elif isinstance(value, list):
            for v in value:
                walk(v, key, in_rows or key == "rows")
        elif isinstance(value, str):
            assert value.isascii(), value
            assert len(value) <= (40 if in_rows and key == "title" else limits.get(key, 52)), (key, value)

    walk(idle)
    assert len(idle["queue"]["rows"]) == 3 and idle["queue"]["rows"][0]["icon"] == "wait" and idle["queue"]["rows"][0]["age"] == 0
    assert idle["queue"]["title"].endswith("...") and idle["dam"]["logs"] == 0
    assert fit("Taquería “La Prueba”", 52) == 'Taqueria "La Prueba"'
    assert fit("one two three four", 12, dots=True) == "one two..."


def test_the_last_cart_comes_from_the_tail_of_the_devindash_log(tmp_path):
    log = tmp_path / "orders.jsonl"
    cart = {"ts": 1, "kind": "cart", "items": [{"name": "pho", "quantity": 1}], "store": "Pho 0000", "total_text": "$18"}
    lines = [json.dumps(cart), json.dumps({"ts": 2, "kind": "sent", "text": "x" * 200}), "not json",
             json.dumps({"ts": 3, "kind": "confirm", "dry_run": True})]
    log.write_text("\n".join(lines) + "\n")
    assert last_cart(log) == {"items": [{"name": "pho", "quantity": 1}], "store": "Pho 0000"}
    assert last_cart(log, tail=120) is None  # only the tail is read: the cart is further back
    assert last_cart(tmp_path / "missing.jsonl") is None
    orders = OrderLog(log)
    assert orders.latest()["store"] == "Pho 0000"
    with open(log, "a") as f:
        f.write(json.dumps({**cart, "store": "Demo Greens", "items": [{"name": "pea shoot salad", "quantity": 2}]}) + "\n")
    assert orders.latest()["store"] == "Pho 0000"  # a cart nobody ordered (cancelled, left) is not the last order
    with open(log, "a") as f:
        f.write(json.dumps({"ts": 5, "kind": "confirm", "dry_run": True}) + "\n")
    assert orders.latest() == {"items": [{"name": "pea shoot salad", "quantity": 2}], "store": "Demo Greens"}
    assert OrderLog(None).latest() is None


def test_the_device_hears_again_only_when_the_carousel_starts_stops_or_home_changes():
    clock = {"now": NOW}
    feed = IdleFeed(clock=lambda: clock["now"], local=LOCAL)
    quiet = snapshot([])
    first = feed.board(quiet, None)
    feed.sent(first)
    assert first["active"] is False and not feed.moved(feed.board(quiet, None))
    clock["now"] += 130
    assert feed.moved(feed.board(quiet, None))  # two quiet minutes since the lab started
    feed.sent(feed.board(quiet, None))
    clock["now"] = at(1, 18)
    assert feed.moved(feed.board(quiet, None)) and feed.board(quiet, None)["home"] == "hungry"
    assert idle_key(None) == (False, None)
    fresh = IdleFeed(clock=lambda: clock["now"], local=LOCAL)
    assert not fresh.moved(fresh.board(quiet, None))  # right after the start: nothing to say, whatever home is
    assert IdleFeed(clock=lambda: clock["now"], local=LOCAL).moved({"active": True, "home": "today"})  # never sent yet


def test_the_page_updates_when_the_list_arrives_ages_or_an_order_is_placed(tmp_path):
    from food_options import DoorDashMemory, Menu, PastOrder

    now = NOW
    memory = DoorDashMemory(tmp_path / "doordash.json")
    feed = IdleFeed(clock=lambda: now, local=LOCAL, doordash=memory, v1=True)
    menu = Menu("Which one?", (PastOrder("Pho Lantern", "Chicken pho", None, None, "pickup"),))
    missing = feed.board(snapshot(), None)["hungry"]
    assert missing["stale"] and missing["hint"] == "Tap to load your past orders."
    memory.orders(menu, int(now))  # the background answer came before the first tick
    fresh = feed.board(snapshot(), None)
    assert feed.moved(fresh) and not fresh["hungry"]["stale"]
    assert fresh["hungry"]["orders"][0]["restaurant"] == "Pho Lantern"
    assert fresh["hungry"]["hint"] == "Tap to see your past orders, then pick one."
    feed.sent(fresh)
    assert not feed.moved(feed.board(snapshot(), None))
    now += 86400
    stale = feed.board(snapshot(), None)
    assert feed.moved(stale) and stale["hungry"] == {**fresh["hungry"], "stale": True}
    memory.orders(menu, int(now))
    feed.sent(feed.board(snapshot(), None))
    memory.mark_stale()
    assert feed.moved(feed.board(snapshot(), None))


def test_device_board_carries_the_idle_field():
    snap = {**snapshot([]), "caption": "No sessions", "focus": False, "idle": {"active": True, "order": ["hungry"]}}
    assert device_board(snap)["idle"] == {"active": True, "order": ["hungry"]}
    assert device_board({**snap, "idle": None})["idle"] is None


class FakeGitHub:
    def __init__(self):
        self.on_change = None

    def view(self):
        return GITHUB

    async def run(self, on_change):
        self.on_change = on_change


def test_the_app_sends_idle_screens_to_a_lab_beaver_with_github_and_the_last_order(tmp_path):
    clock = {"now": time.time()}
    orders = tmp_path / "orders.jsonl"
    orders.write_text(json.dumps({"kind": "cart", "items": [{"name": "pho", "quantity": 1}], "store": "Pho 0000"}) + "\n"
                      + json.dumps({"kind": "confirm", "dry_run": True}) + "\n")
    github = FakeGitHub()
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, clock=lambda: clock["now"],
                           github=github, orders_file=orders, meal_nudge=False, devindash_url="ws://127.0.0.1:1/ws")
    with TestClient(app) as client:
        assert github.on_change is not None  # the lifespan started GitHub's reader
        clock["now"] += 200  # two quiet minutes after the lab started
        with client.websocket_connect(f"/ws?token={SECRET}") as beaver:
            assert [beaver.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]
            beaver.send_json({"type": "hello", "stream": True, "board": True})
            assert [beaver.receive_json()["type"] for _ in range(2)] == ["state", "agent_card"]
            idle = beaver.receive_json()["idle"]
            assert idle["active"] is True and idle["home"] == "today"
            assert idle["order"] == ["today", "limits", "queue", "dam", "hungry"]  # no usage yet: Usage says so
            assert idle["queue"]["rows"][0]["title"] == "Fix the login redirect" and idle["dam"]["logs"] == 3
            assert idle["hungry"]["last"] == "Last time: pho - Pho 0000"
            client.portal.call(github.on_change)  # GitHub read something new: the screen goes out again
            assert beaver.receive_json()["type"] == "state"
            assert beaver.receive_json()["idle"]["queue"]["footer"] == "12 open PRs - 1 to review"


def test_a_beaver_without_devindash_shows_no_food_page_lunch_row_or_devindash_tile(tmp_path, monkeypatch):
    """Sahar, Dec 17: someone who never connected Devin and DoorDash sees nothing about food, even at mealtime."""
    import beaver_mood

    monkeypatch.setattr(beaver_mood, "meals", lambda: [("Lunch", 0, 24 * 60)])  # mealtime all day
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, transcripts=None,
                           codex_index=None)

    def next_of(dev, kind):
        while True:
            frame = dev.receive()
            if frame.get("text") and json.loads(frame["text"]).get("type") == kind:
                return json.loads(frame["text"])

    with TestClient(app) as client, client.websocket_connect(f"/ws?token={SECRET}") as dev:
        dev.send_json({"type": "hello", "stream": True, "board": True})
        board = next_of(dev, "board")
        assert "hungry" not in board["idle"]["order"] and board["idle"]["hungry"] is None
        assert not board.get("beaver", {}).get("lunch")
        dev.send_json({"type": "menu"})
        assert next_of(dev, "choice")["options"] == ["Home", "Sound: Talk", "Volume: High", "Usage"]
