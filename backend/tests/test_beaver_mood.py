"""The beaver's mood is the queue (beaver_mood.py): what each mood needs, what feeds it, what the dam keeps."""
import json
import threading
import time

from fastapi.testclient import TestClient

from beaver_mood import BeaverMood, in_quiet_hours, quiet_hours
from test_watch import SECRET, WavSpeaker
from watch_serve import create_watch_app

HOUR = 3600.0


def row(sid, state, since, agent="Claude Code", turned=True):
    return {"id": sid, "agent": agent, "state": state, "since": since, "turned": turned}


def noon(_now):  # every test clock reads as midday, so quiet hours never get in the way unless a test asks
    return time.struct_time((2026, 12, 15, 12, 0, 0, 1, 349, 0))


def beaver(**kwargs):
    return BeaverMood(clock=lambda: 0.0, local_time=kwargs.pop("local_time", noon), **kwargs)


def looked(mood, sessions, now):
    """The service's ticker looks every 5 s: walk the clock there, so only a test that skips time sees a gap (the Mac
    asleep)."""
    at = mood._seen_at[0] if mood._seen_at else None
    while at is not None and now - at > 30:
        at += 30
        mood.observe(sessions, at, mono=at)
    mood.observe(sessions, now, mono=now)
    return mood.view(sessions, now)


def jumped(mood, sessions, now):
    """One look after the Mac slept: the wall clock moved on, the monotonic clock (stopped in sleep) barely did."""
    mood.observe(sessions, now, mono=mood._seen_at[1] + 5)
    return mood.view(sessions, now)


def test_nothing_waiting_rests_or_works_and_says_so():
    mood = beaver()
    assert looked(mood, [], 0) == {"mood": "resting", "chomp": 0, "dam": 0, "line": "All quiet"}
    assert looked(mood, [row("a", "finished", 0)], 5)["line"] == "All done"
    view = looked(mood, [row("a", "working", 10), row("b", "working", 10)], 15)
    assert (view["mood"], view["line"]) == ("busy", "2 working")


def test_a_wait_grows_from_perked_to_hungry_to_panic_to_fainted_and_costs_three_logs(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    mood = beaver()
    mood.dam = 2
    wait = [row("a", "waiting", 0)]
    assert looked(mood, wait, 1)["mood"] == "perked"
    assert looked(mood, wait, 20 * 60)["mood"] == "hungry"  # BEAVER_HUNGRY_MINUTES, 20 by default
    assert looked(mood, wait, 50 * 60)["mood"] == "panic"  # the orange cache moment: 10 minutes left
    view = looked(mood, wait, HOUR - 5)
    assert view["mood"] == "panic" and view["dam"] == 2
    view = looked(mood, wait, HOUR + 1)  # seen warm 6 s ago, cold now
    assert (view["mood"], view["dam"]) == ("fainted", 0)  # three logs off, never below zero
    assert looked(mood, wait, HOUR + 400)["dam"] == 0  # once per wait


def test_codex_and_devin_have_no_cache_clock_and_stop_at_hungry():
    mood = beaver()
    for agent in ("Codex", "Devin"):
        wait = [row(agent, "waiting", 0, agent=agent)]
        assert looked(mood, wait, 1)["mood"] == "perked"
        assert looked(mood, wait, 5 * HOUR)["mood"] == "hungry"


def test_an_error_needs_you_but_never_faints():
    mood = beaver()
    assert looked(mood, [row("a", "error", 0)], 1)["mood"] == "perked"
    assert looked(mood, [row("a", "error", 0)], 3 * HOUR)["mood"] == "hungry"


def test_the_worst_wait_sets_the_mood():
    mood = beaver()
    sessions = [row("new", "waiting", 30 * 60), row("devin", "waiting", 0, agent="Devin"), row("w", "working", 0)]
    assert looked(mood, sessions, 30 * 60 + 5)["mood"] == "hungry"  # Devin waited 30 minutes; Claude just asked


def test_an_answer_feeds_it_one_chomp_and_a_log_while_the_cache_is_warm():
    mood = beaver()
    looked(mood, [row("a", "waiting", 0), row("x", "waiting", 0, agent="Codex")], 60)
    view = looked(mood, [row("a", "working", 70), row("x", "working", 70, agent="Codex")], 70)
    assert (view["mood"], view["chomp"], view["dam"]) == ("busy", 2, 2)  # no clock to go cold: Codex earns a log too
    assert looked(mood, [row("a", "working", 70)], 75)["chomp"] == 2  # a second look counts nothing twice


def test_answering_a_fainted_session_feeds_it_but_earns_no_log(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    mood = beaver()
    mood.dam = 5
    looked(mood, [row("a", "waiting", 0)], HOUR - 5)
    assert looked(mood, [row("a", "waiting", 0)], HOUR + 1)["dam"] == 2
    view = looked(mood, [row("a", "working", HOUR + 30)], HOUR + 30)
    assert (view["mood"], view["chomp"], view["dam"]) == ("busy", 1, 2)


def test_quiet_hours_sleep_silently_forgive_a_dead_cache_and_wake_perked(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    clock = {"hour": 21, "minute": 50}

    def local(_now):
        return time.struct_time((2026, 12, 15, clock["hour"], clock["minute"], 0, 1, 349, 0))

    mood = beaver(quiet=(22 * 60, 8 * 60), local_time=local)
    mood.dam = 4
    wait = [row("a", "waiting", 0)]
    assert looked(mood, wait, HOUR - 30)["mood"] == "panic" and not mood.asleep
    clock.update(hour=22, minute=0)
    view = looked(mood, wait, HOUR - 25)
    assert (view["mood"], view["line"]) == ("asleep", "Quiet hours") and mood.asleep
    assert looked(mood, wait, HOUR + 5)["dam"] == 4  # the cache died in its sleep: no logs lost
    clock.update(hour=8, minute=0)
    assert looked(mood, wait, HOUR + 30)["mood"] == "perked"  # straight to perked, never to fainted
    assert looked(mood, wait, HOUR + 30 + 20 * 60)["mood"] == "hungry"  # its wait counts from waking
    assert looked(mood, wait, 5 * HOUR)["mood"] == "hungry" and mood.dam == 4


def test_the_mac_locked_ten_minutes_puts_it_to_sleep():
    mood = beaver()
    mood.note_lock(True, 0)
    assert looked(mood, [], 0)["mood"] == "resting"
    assert looked(mood, [], 9 * 60)["mood"] == "resting"
    view = looked(mood, [], 10 * 60 + 5)
    assert (view["mood"], view["line"]) == ("asleep", "Mac locked")
    mood.note_lock(None, 10 * 60 + 10)  # macOS did not say: nothing changes
    assert looked(mood, [], 10 * 60 + 12)["mood"] == "asleep"
    mood.note_lock(False, 10 * 60 + 15)
    assert looked(mood, [], 10 * 60 + 15)["mood"] == "resting"


def test_quiet_hours_ending_with_the_mac_still_locked_keeps_it_asleep():
    clock = {"hour": 23}
    mood = beaver(quiet=(22 * 60, 8 * 60), local_time=lambda _now: time.struct_time((2026, 12, 15, clock["hour"], 0, 0, 1, 349, 0)))
    mood.note_lock(True, 0)
    assert looked(mood, [], 60)["line"] == "Quiet hours"
    clock["hour"] = 8
    assert looked(mood, [], 9 * HOUR)["line"] == "Mac locked"


def test_an_answer_just_after_the_cache_died_costs_three_logs_and_earns_none(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    mood = beaver()
    mood.dam = 5
    looked(mood, [row("a", "waiting", 0)], HOUR - 2)  # two seconds left at this look
    view = looked(mood, [row("a", "working", HOUR + 1)], HOUR + 1)  # answered three seconds later: too late
    assert (view["mood"], view["chomp"], view["dam"]) == ("busy", 1, 2)


def test_a_stalled_service_on_an_awake_mac_still_counts_a_dead_cache(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    mood = beaver()
    mood.dam = 4
    mood.observe([row("a", "waiting", 0)], HOUR - 30, mono=HOUR - 30)
    mood.observe([row("a", "waiting", 0)], HOUR + 60, mono=HOUR + 60)  # 90 s with no look, the Mac awake throughout
    assert (mood.view([row("a", "waiting", 0)], HOUR + 60)["mood"], mood.dam) == ("fainted", 1)


def test_a_quick_codex_turn_between_two_reads_still_feeds_it():
    mood = beaver()
    looked(mood, [row("x", "waiting", 0, agent="Codex")], 10)
    view = looked(mood, [row("x", "finished", 14, agent="Codex")], 15)  # started and finished between two reads
    assert (view["chomp"], view["dam"]) == (1, 1)
    looked(mood, [row("c", "waiting", 20)], 25)
    assert looked(mood, [row("c", "finished", 30)], 30)["chomp"] == 1  # Claude: Esc on a question is no answer


def test_on_waking_a_warm_cache_can_still_panic_and_faint_later_but_a_faint_shows_perked(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    clock = {"hour": 7}
    mood = beaver(quiet=(22 * 60, 8 * 60), local_time=lambda _now: time.struct_time((2026, 12, 15, clock["hour"], 0, 0, 1, 349, 0)))
    mood.dam = 9
    early, late = row("early", "waiting", 0), row("late", "waiting", 3 * HOUR)
    looked(mood, [early, late], 30)
    assert looked(mood, [early, late], 3 * HOUR)["mood"] == "asleep" and mood.dam == 9  # early's cache died asleep
    clock["hour"] = 8
    assert looked(mood, [early, late], 3 * HOUR + 60)["mood"] == "perked"  # woke with a cold one and a warm one
    assert looked(mood, [early, late], 3 * HOUR + 51 * 60)["mood"] == "panic"  # the warm one crossed after waking
    assert looked(mood, [early, late], 4 * HOUR + 30)["mood"] == "fainted" and mood.dam == 6
    mood2 = beaver(quiet=(22 * 60, 8 * 60), local_time=lambda _now: time.struct_time((2026, 12, 15, clock["hour"], 0, 0, 1, 349, 0)))
    clock["hour"] = 12
    looked(mood2, [early], HOUR - 10)
    assert looked(mood2, [early], HOUR + 5)["mood"] == "fainted"
    clock["hour"] = 23
    assert looked(mood2, [early], HOUR + 60)["mood"] == "asleep"
    clock["hour"] = 9
    assert looked(mood2, [early], HOUR + 120)["mood"] == "perked"  # never fainted on waking


def test_a_cache_that_died_while_the_mac_slept_costs_nothing(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    mood = beaver()
    mood.dam = 3
    looked(mood, [row("a", "waiting", 0)], HOUR - 120)
    view = jumped(mood, [row("a", "waiting", 0)], HOUR + 600)  # no look for 12 minutes: this service slept too
    assert (view["mood"], view["dam"]) == ("perked", 3)


def test_hide_and_a_restart_never_cost_logs(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "60")
    mood = beaver()
    mood.restore({"dam": 7})
    assert looked(mood, [row("a", "waiting", 0)], HOUR + 5)["dam"] == 7  # first seen already cold: a restart
    looked(mood, [row("b", "waiting", HOUR)], 2 * HOUR - 5)
    assert looked(mood, [], 2 * HOUR + 5)["dam"] == 7  # hidden (or gone) before it ran out
    assert mood.export() == {"dam": 7, "bag": None}


def test_quiet_hours_setting(monkeypatch):
    monkeypatch.delenv("BEAVER_QUIET_HOURS", raising=False)
    assert quiet_hours() == (22 * 60, 8 * 60)
    monkeypatch.setenv("BEAVER_QUIET_HOURS", "22:30-7:15")
    assert quiet_hours() == (22 * 60 + 30, 7 * 60 + 15)
    for off in ("off", "", "nonsense"):
        monkeypatch.setenv("BEAVER_QUIET_HOURS", off)
        assert quiet_hours() is None
    assert in_quiet_hours((22 * 60, 8 * 60), 23 * 60) and in_quiet_hours((22 * 60, 8 * 60), 7 * 60)
    assert not in_quiet_hours((22 * 60, 8 * 60), 12 * 60)
    assert in_quiet_hours((13 * 60, 14 * 60), 13 * 60 + 30) and not in_quiet_hours(None, 0)


def test_an_answer_from_the_beaver_and_one_typed_at_the_mac_both_feed_it(tmp_path):
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, transcripts=None,
                           codex_index=None)
    headers = {"X-Beaver-Token": SECRET}

    def next_choice(dev):
        while True:
            frame = dev.receive()
            if frame.get("text") and json.loads(frame["text"]).get("type") == "choice":
                return json.loads(frame["text"])

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            # On the beaver: a question at the end of a turn, answered with a touch.
            replies = []
            ask = {"session_id": "c1", "cwd": "/tmp/app", "hook_event_name": "Stop",
                   "last_assistant_message": "I ran the tests. Should I commit?"}
            thread = threading.Thread(target=lambda: replies.append(client.post("/hook/claude/stop", json=ask, headers=headers)))
            thread.start()
            card = next_choice(dev)
            dev.send_json({"type": "choose", "id": card["id"], "index": 0})
            thread.join(5)
            assert replies and replies[0].status_code == 200
            mood = app.state.beaver
            assert (mood.chomp, mood.dam) == (1, 1)
            # At the Mac: Claude asks in a notification, and the next prompt is typed on the Mac.
            note = {"session_id": "c2", "cwd": "/tmp/app", "hook_event_name": "Notification",
                    "message": "Claude needs your permission to use Bash"}
            assert client.post("/hook/claude", json=note, headers=headers).status_code == 200
            assert app.state.watcher.snapshot(include_hidden=True)["sessions"][0]["state"] == "waiting"
            typed = {"session_id": "c2", "cwd": "/tmp/app", "hook_event_name": "UserPromptSubmit"}
            assert client.post("/hook/claude", json=typed, headers=headers).status_code == 200
            assert (mood.chomp, mood.dam) == (2, 2)


def test_the_takeout_bag_shows_the_arrival_window_until_it_passes_or_a_tap():
    from beaver_mood import bag_for

    local = lambda at: time.localtime(at)  # noqa: E731
    at = time.mktime((2026, 12, 15, 12, 10, 0, 0, 0, -1))
    assert bag_for("30-40 min", at, local) == {"at": at, "until": at + 40 * 60, "eta": "12:40-12:50"}
    assert bag_for("Arriving in 25 minutes", at, local)["eta"] == "12:35"
    assert bag_for("soon", at, local) == {"at": at, "until": at + 3600, "eta": "On its way"}
    assert bag_for("1 hour 15 minutes", at, local)["eta"] == "1:25"  # not 15 minutes
    mood = beaver()
    mood.lunch = True
    assert looked(mood, [], at)["lunch"] is True and "bag" not in mood.view([], at)
    mood._local = local
    mood.hold_bag("30-40 min", at)
    assert looked(mood, [], at + 60)["bag"] == {"eta": "12:40-12:50"}
    assert mood.export()["bag"]["until"] == at + 40 * 60  # it survives a restart
    assert mood.observe([], at + 40 * 60, mono=at + 40 * 60) is True and "bag" not in mood.view([], at + 40 * 60)
    mood.hold_bag("30-40 min", at + 3600)
    assert mood.hold_bag("25 min", at + 3700, revised=True) and mood.view([], at + 3700)["bag"] == {"eta": "1:36"}
    mood.drop_bag()
    assert not mood.hold_bag("30-40 min", at + 3720)  # the same order's result again: no bag back after a tap
    assert "bag" not in mood.view([], at + 3720) and mood.dam == 0  # lunch never touches the dam


def test_only_a_real_placed_order_hands_the_beaver_a_bag():
    import asyncio

    from device_link import DeviceLink

    async def scenario():
        placed = []

        async def on_ordered(eta, revised):
            placed.append((eta, revised))

        link = DeviceLink(on_tap=lambda: asyncio.sleep(0), on_utterance=lambda *a: asyncio.sleep(0),
                          say=lambda text: asyncio.sleep(0), on_ordered=on_ordered)
        ws = object()
        dry = {"type": "state", "mood": "ordered", "dry_run": True, "eta": "30-40 min"}
        real = {**dry, "dry_run": False}
        link._placed(ws, [{"type": "state", "mood": "confirm", "dry_run": False}, dry])
        link._placed(ws, [{"type": "state", "mood": "idle"}, real, real])  # sent twice: one bag
        link._placed(ws, [{**real, "eta": "25 min"}])  # Devin revised the arrival
        await asyncio.sleep(0)
        assert placed == [("30-40 min", False), ("25 min", True)]

    asyncio.run(scenario())


def test_the_lunch_row_recommends_the_meal_with_your_usual_place_at_mealtimes(monkeypatch):
    from beaver_mood import lunch_label

    def at(hour, minute):
        return time.struct_time((2026, 12, 15, hour, minute, 0, 1, 349, 0))

    monkeypatch.delenv("BEAVER_MEALS", raising=False)
    assert lunch_label(at(12, 15), "Demo Roast") == "Lunch? Demo Roast"
    assert lunch_label(at(18, 0), "Demo Roast") == "Dinner? Demo Roast"
    assert lunch_label(at(12, 15), "") == "Lunch? Order your usual"
    assert lunch_label(at(16, 0), "Demo Roast") == ""  # outside mealtimes: no row at all
    assert lunch_label(at(11, 29), "Demo Roast") == "" and lunch_label(at(14, 0), "X") == ""
    monkeypatch.setenv("BEAVER_MEALS", "12:00-13:00,19:00-20:00")
    assert lunch_label(at(12, 15), "X") == "Lunch? X" and lunch_label(at(18, 0), "X") == ""


def test_the_service_names_the_newest_real_past_order_on_the_lunch_row(tmp_path, monkeypatch):
    import beaver_mood

    (tmp_path / "doordash.json").write_text(json.dumps({"orders": [
        {"restaurant": "Demo Roast (101 Sample St)", "items": "1x Stew", "price": "$16.53", "last": "Apr 9"},
        {"restaurant": "Pho Lantern", "items": "1x Pho", "price": "$15.75", "last": "Apr 2"}]}))
    monkeypatch.setattr(beaver_mood, "meals", lambda: [("Lunch", 0, 24 * 60)])
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcripts=None, codex_index=None,
                           devindash_url="ws://127.0.0.1:1/ws", doordash_file=tmp_path / "doordash.json")
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            while True:
                frame = dev.receive()
                if frame.get("text") and json.loads(frame["text"]).get("type") == "board":
                    assert json.loads(frame["text"])["beaver"]["lunch"] == "Lunch? Demo Roast"
                    break
