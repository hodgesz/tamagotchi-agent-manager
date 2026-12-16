import asyncio

from transport import Reply
from turns import TurnBuffer, pump


def test_groups_unread_replies_in_creation_order_after_quiet_gap():
    turns = TurnBuffer()
    turns.begin(100)
    turns.add(Reply("two", "Second paragraph.", 20, 101))
    turns.add(Reply("one", "First paragraph.", 10, 102))
    turns.add(Reply("one", "Duplicate.", 10, 104))

    assert not turns.ready(103.49)
    assert turns.ready(103.5)
    assert turns.take() == "First paragraph.\nSecond paragraph."
    assert not turns.ready(106)
    assert turns.take() == ""

    turns.add(Reply("two", "Duplicate after take.", 20, 107))
    assert not turns.ready(110)
    turns.add(Reply("three", "A late follow-up.", 30, 110))
    assert turns.ready(113)
    assert turns.take() == "A late follow-up."


def test_deadline_only_counts_substantive_replies_received_in_time():
    turns = TurnBuffer()
    turns.add(Reply("before", "Before the order.", 10, 99))
    assert not turns.expired(500)
    turns.begin(100)
    assert turns.take() == ""
    assert not turns.expired(459.99)
    assert turns.expired(460)
    turns.add(Reply("late", "Sorry for the wait.", 11, 461))
    turns.take()
    turns.mark_answered()
    assert turns.expired(461)

    turns.begin(500)
    turns.add(Reply("ack", "On it.", 20, 501))
    assert turns.take() == "On it."
    assert turns.expired(860)
    turns.add(Reply("question", "Chicken or beef?", 21, 859))
    turns.take()
    turns.mark_answered()
    assert not turns.expired(1000)

    turns.add(Reply("old", "Unread from the old turn.", 30, 1000))
    turns.begin(1001)
    turns.add(Reply("old", "Still a duplicate.", 30, 1002))
    assert turns.take() == ""
    assert turns.expired(1361)


def test_pump_checks_quiet_gap_while_stream_waits_and_flushes_late_replies():
    async def check():
        now = 100.0
        turns = TurnBuffer(quiet_seconds=3)
        turns.begin(now)
        waiting = asyncio.Event()
        release_late_reply = asyncio.Event()
        exhausted = asyncio.Event()
        groups = asyncio.Queue()

        async def replies():
            yield Reply("two", "Second.", 20, 1_700_000_000)
            yield Reply("one", "First.", 10, 1_700_000_000)
            waiting.set()
            await release_late_reply.wait()
            yield Reply("three", "Later.", 30, 1_700_000_010)
            exhausted.set()

        async def on_group(text, new_text):
            groups.put_nowait((text, new_text))

        task = asyncio.create_task(pump(replies(), turns, on_group, clock=lambda: now, tick=0))
        try:
            await waiting.wait()
            now = 102.99
            await asyncio.sleep(0)
            assert groups.empty()
            now = 103
            assert await groups.get() == ("First.\nSecond.", "Second.\nFirst.")

            now = 110
            release_late_reply.set()
            await exhausted.wait()
            assert groups.empty()
            now = 113
            assert await groups.get() == ("First.\nSecond.\nLater.", "Later.")
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(check(), timeout=1))
