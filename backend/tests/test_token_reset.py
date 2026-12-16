"""v1: the beaver says once when a well-used limit comes back, for Claude and Codex."""
from usage import ResetWatch, reset_windows


def test_a_well_used_limit_that_resets_is_announced_once():
    watch = ResetWatch()
    view = {"window": "five hour", "used": 88, "week": 60, "fable": 79, "stale": False}
    assert watch.lines(reset_windows(view, [{"label": "5h", "used": 55.0}])) == []
    after = {**view, "used": 2}
    lines = watch.lines(reset_windows(after, [{"label": "5h", "used": 1.0}]))
    assert len(lines) == 2 and "Claude's five-hour limit" in lines[0] and "Codex's five-hour limit" in lines[1]
    assert watch.lines(reset_windows(after, [{"label": "5h", "used": 1.0}])) == []  # once


def test_a_lightly_used_limit_or_a_stale_reading_says_nothing():
    watch = ResetWatch()
    watch.lines(reset_windows({"window": "five hour", "used": 20, "week": None, "fable": None, "stale": False}, None))
    assert watch.lines(reset_windows({"window": "five hour", "used": 0, "week": None, "fable": None, "stale": False}, None)) == []
    assert reset_windows({"window": "five hour", "used": 0, "stale": True}, None) == []


def test_mute_commands_and_total_silence():
    import asyncio
    from commands import Commands
    from test_watch import Rig
    async def scenario():
        rig = Rig()
        commands = Commands(rig.watcher, None)
        assert await commands.handle("meeting mode") == "mute" and rig.watcher.muted
        assert rig.said == []  # silent: the MUTED tag is the answer
        assert rig.states[-1]["muted"] is True
        assert await commands.handle("unmute") == "mute" and not rig.watcher.muted
    asyncio.run(scenario())
