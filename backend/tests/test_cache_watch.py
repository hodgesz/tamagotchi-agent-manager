"""The prompt-cache clock on Claude Code rows, and its one soft beep."""
from cache_watch import WARN_SECONDS, CacheBeep, cache_left, cache_seconds, warn_seconds
from device_link import device_board

TTL = 3600.0
NOW = 1_800_000_000.0


def chat(sid="c1", state="finished", agent="Claude Code", idle=0.0):
    return {"id": sid, "agent": agent, "state": state, "since": NOW - idle, "name": "Fix login", "tag": "webapp",
            "detail": "", "repo": "webapp"}


def test_only_idle_claude_chats_have_a_cache_clock():
    assert cache_left(chat(idle=600), NOW, TTL) == 3000
    assert cache_left(chat(state="waiting", idle=3000), NOW, TTL) == 600
    assert cache_left(chat(state="working"), NOW, TTL) == 0
    assert cache_left(chat(agent="Codex"), NOW, TTL) == 0
    assert cache_left(chat(idle=3700), NOW, TTL) == 0  # cold


def test_cache_minutes_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "5")
    assert cache_seconds() == 300
    monkeypatch.setenv("BEAVER_CACHE_MINUTES", "soon")
    assert cache_seconds() == 3600


def test_one_beep_per_chat_per_wait_and_one_for_several():
    beep = CacheBeep(TTL)
    early = [chat("a", idle=TTL - WARN_SECONDS - 30), chat("b", idle=TTL - WARN_SECONDS - 20)]
    assert beep.tick(early, NOW, muted=False) is False and beep.count == 0
    crossing = [chat("a", idle=TTL - WARN_SECONDS + 5), chat("b", idle=TTL - WARN_SECONDS + 10)]
    assert beep.tick(crossing, NOW, muted=False) is True and beep.count == 1  # two chats, one beep
    assert beep.tick(crossing, NOW + 5, muted=False) is False and beep.count == 1  # never again for this wait
    answered = [chat("a", idle=TTL - WARN_SECONDS + 5)]
    answered[0]["since"] = NOW - TTL + WARN_SECONDS - 1  # a new turn ended: a new wait
    assert beep.tick(answered, NOW, muted=False) is True and beep.count == 2


def test_no_beep_on_mute_or_for_chats_already_deep_in_the_window():
    beep = CacheBeep(TTL)
    assert beep.tick([chat("a", idle=TTL - WARN_SECONDS + 5)], NOW, muted=True) is False and beep.count == 0
    assert beep.tick([chat("b", idle=TTL - 120)], NOW, muted=False) is False  # e.g. after a restart: orange, no beep


def test_board_rows_carry_the_cache_clock_and_the_beep_count():
    snapshot = {"now": NOW, "sessions": [chat(idle=3100), chat("w", state="working", idle=60)], "beep": 3}
    board = device_board(snapshot)
    assert board["beep"] == 3
    assert [r["cache"] for r in board["rows"]] == [int(cache_seconds() - 3100), 0]


def test_a_five_minute_cache_warns_in_its_last_half():
    assert warn_seconds(300) == 150 and warn_seconds(3600) == WARN_SECONDS
    beep = CacheBeep(300)
    assert beep.tick([chat("a", idle=140)], NOW, muted=False) is False
    assert beep.tick([chat("a", idle=155)], NOW, muted=False) is True  # 145 s left: crossed into the last 150


def test_a_hidden_chat_keeps_its_one_beep():
    beep = CacheBeep(TTL)
    a = chat("a", idle=TTL - WARN_SECONDS + 5)
    assert beep.tick([a], NOW, muted=False) is True
    assert beep.tick([a, chat("b", state="working")], NOW + 10, muted=False) is False  # still known: no second beep


def test_two_beeps_with_five_minutes_left():
    beep = CacheBeep(TTL)
    first = chat("a", idle=TTL - WARN_SECONDS + 5)
    assert beep.tick([first], NOW, muted=False) and (beep.count, beep.count2) == (1, 0)
    assert beep.tick([first], NOW + 60, muted=False) is False  # no repeat
    later = NOW + WARN_SECONDS / 2 - 5  # the same wait, five minutes on: 5 minutes of cache left
    assert beep.tick([first], later, muted=False) and (beep.count, beep.count2) == (1, 1)
    assert beep.tick([first], later + 5, muted=False) is False
