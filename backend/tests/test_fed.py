"""Fed learns from daily totals, fills with new tokens and drains between replies."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from agent_day import AgentDay, midnight
from device_link import device_board
from fed import Fed, friendly_step
from test_agent_day import reply, write
from watch_serve import create_watch_app


@pytest.fixture(autouse=True)
def learned_goal(monkeypatch):
    monkeypatch.delenv("BEAVER_FED_GOAL", raising=False)


def noon(day):
    return time.mktime((2026, 12, day, 12, 0, 0, 0, 0, -1))


def test_goal_uses_completed_active_days_and_stays_put_across_a_restart(tmp_path):
    path = tmp_path / "run" / "fed.json"
    fed = Fed(path)
    fed.update(1_000_000, noon(1))
    fed.update(4_000_000, noon(1) + 60)  # the latest reading replaces the earlier one
    fed.update(0, noon(2))
    fed.update(1_000_000_000, noon(3))
    fed.update(2_000_000, noon(4))
    assert fed.goal == 8_000_000
    assert fed.view() == {"lit": 2, "of": 8, "step": "1M"}
    fed.update(500_000, noon(5))
    assert fed.goal == 4_000_000
    assert fed.view() == {"lit": 1, "of": 8, "step": "500K"}
    restarted = Fed(path)
    restarted.update(3_000_000, noon(5) + 60)
    assert restarted.goal == fed.goal and restarted.lit == 6 and restarted.burst == 0
    restarted.update(0, noon(6))
    assert restarted.goal == 3_500_000  # median of an even number of active days


def test_history_covers_fourteen_local_dates_and_ages_out_across_gaps(tmp_path):
    path = tmp_path / "fed.json"
    path.write_text("corrupt")
    fed = Fed(path)
    for day in range(1, 17):
        fed.update(100, noon(day))
    saved = json.loads(path.read_text())["days"]
    assert len(saved) == 14 and min(saved) == "2026-12-03" and max(saved) == "2026-12-16"
    assert not path.with_suffix(".tmp").exists()
    assert fed.goal == 1_000_000 and fed.view()["step"] == "100K"
    fed.update(1, noon(31))
    assert fed.goal == 8_000_000 and json.loads(path.read_text())["days"] == {"2026-12-31": 1}


def test_old_totals_teach_the_goal_and_seed_today_once(tmp_path):
    path = tmp_path / "fed.json"
    path.write_text(json.dumps({"2026-12-01": 2_000_000, "2026-12-02": 6_000_000,
                                "2026-12-03": 4_000_000, "2026-12-04": 1_000_000}))
    fed = Fed(path)
    fed.update(1_000_000, noon(4))
    assert fed.goal == 4_000_000 and fed.lit == 2 and fed.burst == 0
    restarted = Fed(path)
    restarted.update(1_000_000, noon(4) + 10 * 60)
    assert restarted.goal == fed.goal and restarted.lit == 1 and restarted.burst == 0


def test_explicit_goal_overrides_history_and_invalid_values_keep_learning(tmp_path, monkeypatch):
    path = tmp_path / "fed.json"
    fed = Fed(path)
    for day in (1, 2, 3):
        fed.update(1_000_000_000, noon(day))
    fed.update(100_000_000, noon(4))
    assert fed.goal == 1_000_000_000 and fed.view() == {"lit": 1, "of": 8, "step": "100M"}
    for value in ("", "invalid", "-1", "0"):
        monkeypatch.setenv("BEAVER_FED_GOAL", value)
        restarted = Fed(path)
        restarted.update(100_000_000, noon(4))
        assert restarted.goal == 1_000_000_000
    monkeypatch.setenv("BEAVER_FED_GOAL", "400000000")
    restarted = Fed(path)
    restarted.update(300_000_000, noon(4))  # A new goal keeps the old segment (Dec 15).
    assert restarted.goal == 400_000_000 and restarted.view() == {"lit": 5, "of": 8, "step": "50M"}


@pytest.mark.parametrize(("goal", "step"), [
    (1_000_000, 100_000), (1_600_000, 200_000), (20_000_000, 2_500_000),
    (39_000_000, 5_000_000), (79_000_000, 10_000_000), (1_000_000_000, 100_000_000),
])
def test_friendly_step(goal, step):
    assert friendly_step(goal) == step


def test_burst_is_one_per_rise_and_never_for_startup_or_midnight(monkeypatch):
    monkeypatch.setenv("BEAVER_FED_GOAL", "20000000")  # a 2.5M step, pinned
    fed = Fed()
    at = noon(1)
    assert fed.update(12_500_000, at)
    assert fed.view() == {"lit": 5, "of": 8, "step": "2.5M"} and fed.burst == 0
    assert not fed.update(14_999_999, at + 60)
    assert fed.update(15_000_000, at + 120) and fed.burst == 1
    assert fed.update(22_500_000, at + 180) and fed.burst == 2
    assert not fed.update(30_000_000, at + 240) and fed.lit == 8 and fed.burst == 2
    assert fed.update(0, noon(2)) and fed.lit == 0 and fed.burst == 2
    assert fed.update(2_500_000, noon(2) + 60) and fed.burst == 3
    assert fed.update(10_000_000, noon(3)) and fed.lit == 4 and fed.burst == 3


def test_drain_at_10_25_and_40_minutes_then_refill_from_what_remains():
    fed = Fed()
    at = noon(1)
    total = 5_250_000
    assert fed.update(total, at) and fed.lit == 5
    for minute, lit in ((10, 4), (25, 3), (40, 2)):
        due = at + minute * 60
        assert not fed.update(total, due - 1) and fed.lit == lit + 1
        assert fed.update(total, due) and fed.lit == lit
        assert not fed.update(total, due) and fed.burst == 0
    assert not fed.update(total + 749_999, due + 60)
    assert fed.update(total + 750_000, due + 120) and fed.lit == 3 and fed.burst == 0
    assert fed.update(6_000_000, at + 4 * 3600) and fed.lit == 0
    assert not fed.update(6_000_000, at + 5 * 3600)


def test_new_tokens_reset_idle_time_even_at_the_cap_and_excess_is_not_saved_up():
    fed = Fed()
    at = noon(1)
    fed.update(8_000_000, at)
    assert not fed.update(50_000_000, at + 9 * 60)
    assert not fed.update(50_000_000, at + 10 * 60) and fed.lit == 8
    assert fed.update(50_000_000, at + 19 * 60) and fed.lit == 7
    assert not fed.update(50_000_001, at + 27 * 60)
    assert not fed.update(50_000_001, at + 34 * 60) and fed.lit == 7
    assert fed.update(51_000_000, at + 35 * 60) and fed.lit == 8


def test_a_missing_log_returning_cannot_refill_or_postpone_a_drain():
    fed = Fed()
    at = noon(1)
    fed.update(4_000_000, at)
    assert not fed.update(1_000_000, at + 60)
    assert not fed.update(4_000_000, at + 120)
    assert fed.update(4_000_000, at + 10 * 60) and fed.lit == 3 and fed.burst == 0


def test_after_sleep_new_tokens_fill_the_drained_bar_without_celebrating_a_drop():
    fed = Fed()
    at = noon(1)
    fed.update(8_000_000, at)
    assert fed.update(9_000_000, at + 61 * 60)
    assert fed.lit == 5 and fed.burst == 0


# It went out at 10 minutes: an hour dark is 70 (review, Dec 15).
@pytest.mark.parametrize(("minutes", "bursts"), [(30, 1), (69, 1), (70, 2), (71, 2)])
def test_refill_celebrates_only_after_an_hour(minutes, bursts):
    fed = Fed()
    at = noon(1)
    fed.update(0, at - 60)
    assert fed.update(1_000_000, at) and fed.burst == 1
    assert fed.update(1_000_000, at + 10 * 60) and fed.lit == 0
    assert fed.update(2_000_000, at + minutes * 60) and fed.lit == 1 and fed.burst == bursts


def test_quiet_refills_also_restart_the_hour_and_one_new_segment_is_enough():
    fed = Fed()
    at = noon(1)
    fed.update(1_000_000, at)
    fed.update(1_000_000, at + 10 * 60)
    assert fed.update(2_000_000, at + 30 * 60) and fed.burst == 0
    fed.update(2_000_000, at + 40 * 60)
    assert fed.update(3_000_000, at + 61 * 60) and fed.burst == 0
    fed.update(3_000_000, at + 71 * 60)
    assert fed.update(6_000_000, at + 72 * 60) and fed.lit == 3 and fed.burst == 1


def test_midnight_keeps_the_level_and_idle_clock_even_when_the_step_changes():
    fed = Fed()
    fed.update(2_000_000, noon(1))
    fed.update(2_000_000, noon(2))
    start = midnight(noon(4))
    fed.update(2_500_000, start - 5 * 60)
    assert fed.lit == 2 and fed.step == 1_000_000
    assert fed.update(0, start) and fed.lit == 2 and fed.step == 250_000
    assert fed.update(0, start + 5 * 60) and fed.lit == 1
    assert fed.update(125_000, start + 6 * 60) and fed.lit == 2 and fed.burst == 0


def test_restart_keeps_partial_steps_drain_deadlines_and_each_segments_last_rise(tmp_path):
    path = tmp_path / "fed.json"
    at = noon(1)
    fed = Fed(path)
    fed.update(1_500_000, at)
    fed.update(2_500_000, at + 8 * 60)
    restarted = Fed(path)
    restarted.update(2_500_000, at + 17 * 60)
    assert restarted.lit == 2 and restarted.burst == 0
    assert restarted.update(2_500_000, at + 18 * 60) and restarted.lit == 1
    restarted = Fed(path)
    restarted.update(2_500_000, at + 32 * 60)
    assert restarted.lit == 1
    assert restarted.update(2_500_000, at + 33 * 60) and restarted.lit == 0
    restarted = Fed(path)
    restarted.update(2_500_000, at + 60 * 60)
    # The bottom segment went out at 33 minutes: back at 61 it has been dark under an hour, so no celebration.
    assert restarted.update(3_000_000, at + 61 * 60) and restarted.lit == 1 and restarted.burst == 0
    restarted = Fed(path)
    restarted.update(3_000_000, at + 92 * 60)
    # The restart kept when each went out: the bottom one at 71 minutes, the second at 18. Relit at 93, the second
    # has been dark over an hour, so this reading celebrates once.
    assert restarted.lit == 0
    assert restarted.update(5_000_000, at + 93 * 60) and restarted.lit == 2 and restarted.burst == 1


def test_ticker_publishes_a_rise_and_a_drain_without_a_busy_minute_or_sound(tmp_path, monkeypatch):
    now = midnight(time.time()) + 3600
    path = tmp_path / "chat.jsonl"
    write(path, reply(now, "a"))  # 87 tokens, no open turn
    monkeypatch.setenv("BEAVER_FED_GOAL", "800")
    day = AgentDay(tmp_path, None, clock=lambda: now)
    app = create_watch_app("test", agent_day=day, usage_file=None, clock=lambda: now,
                           state_file=tmp_path / "run" / "sessions.json")
    sent = app.state.device.state = AsyncMock()

    async def scenario():
        finished = asyncio.Event()
        ticks = 0

        async def tick(seconds):
            nonlocal ticks, now
            assert seconds == 5
            if ticks == 0:
                write(path, reply(now, "b"))
            if ticks == 12:
                now += 10 * 60 - seconds  # Wake one tick before a drain is due (Dec 15).
            if ticks == 13:
                now += seconds
            if ticks == 14:
                finished.set()
                await asyncio.Event().wait()
            ticks += 1

        monkeypatch.setattr(asyncio, "sleep", tick)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(finished.wait(), 3)

    asyncio.run(scenario())
    assert day.view()["busy"] == 0
    boards = [device_board(call.args[0]) for call in sent.await_args_list]
    board = next(b for b in boards if b["beaver"]["fed"]["lit"])
    assert board["beaver"]["fed"] == {"lit": 1, "of": 8, "step": "100"}
    assert board["beaver"]["fed_burst"] == 1
    assert boards[-1]["beaver"]["fed"] == {"lit": 0, "of": 8, "step": "100"}
    assert boards[-1]["beaver"]["fed_burst"] == 1
    assert not any(b[key] for b in boards for key in ("beep", "beep2", "chime", "chime2"))
    assert list(json.loads((tmp_path / "run" / "fed.json").read_text())["days"].values()) == [174]


def test_a_refill_after_a_drain_checks_every_segment_it_lights_again(tmp_path):
    """A drain caught up in the same reading as a refill: each relit segment counts its own hour (review, Dec 15)."""
    from fed import FIRST_DRAIN, NEXT_DRAIN, Fed

    fed, t0 = Fed(), 1_765_000_000.0
    fed.update(0, t0)
    fed.update(3 * fed.step, t0)  # three segments lit at t0
    burst = fed.burst
    later = t0 + FIRST_DRAIN + 2 * NEXT_DRAIN + 3600  # all three drained long ago, more than an hour after lighting
    fed.update(6 * fed.step, later)  # one reading: the drains catch up, then the refill lights segments 1 to 3 again
    assert fed.lit == 3 and fed.burst == burst + 1
