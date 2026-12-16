"""Today's agent time comes from the agents' logs when the lab has a day source (agent_day.AgentDay.view)."""
from __future__ import annotations

from device_link import device_board
from test_watch import Rig, run


def test_the_day_source_drives_the_numbers_and_history_is_not_announced(monkeypatch):
    monkeypatch.setattr("watch.SPEAK_MILESTONES", True)  # the hourly lines are off in v1
    async def scenario():
        reading = {"busy": 5 * 3600 + 4 * 60, "agents": 6 * 3600 + 41 * 60, "peak": 5}
        rig = Rig(day_source=lambda: reading)
        w = rig.watcher
        assert w.agent_time() == reading
        await w.tick()  # the first reading is the day so far: no "five hours" line at start-up
        assert rig.said == []
        reading["busy"] = 6 * 3600 + 30
        await w.tick()
        assert rig.said and rig.said[-1][0].startswith("Six hours of agent work today")
        board = device_board({**w.snapshot(), "usage": None, "codex_usage": None})
        assert board["headline"] == "6h agent work today" or "6h" in board["today"] or "6h" in board["headline"]

    run(scenario)


def test_focus_keeps_the_milestone_quiet():
    async def scenario():
        reading = {"busy": 0, "agents": 0, "peak": 0}
        rig = Rig(day_source=lambda: reading)
        rig.watcher.focus = True
        await rig.watcher.tick()
        reading["busy"] = 3600
        await rig.watcher.tick()
        assert rig.said == []

    run(scenario)
