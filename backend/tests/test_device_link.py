import pytest
import asyncio
import time

from device_link import DeviceLink


async def _nothing(*args, **kwargs):
    return None


def test_a_card_with_a_deadline_carries_the_time_left_worked_out_at_each_send():
    """A permission card's deadline is the Mac's: whenever the card goes out (first shown, shown after waiting behind
    another, sent again after a reconnect) it carries what is left of it, never a fresh full time."""
    sent = []

    class Beaver:
        client = None

        async def send_json(self, frame):
            sent.append(frame)

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing)
        beaver = Beaver()
        link._clients[beaver] = asyncio.Lock()
        link._boards.add(beaver)
        await link.choice({"type": "choice", "id": "c1", "options": ["Yes", "No"], "expires_at": time.time() + 20})
        assert "expires_at" not in sent[-1] and 19_000 < sent[-1]["left_ms"] <= 20_000
        assert link.current_choice_id() == "c1"
        link._choice["expires_at"] = time.time() + 5  # the same card sent again later: what is left now
        assert 4_000 < link._choice_frame()["left_ms"] <= 5_000
        link._choice["expires_at"] = time.time() - 1
        assert link._choice_frame()["left_ms"] == 0
        await link.choice({"type": "choice", "id": "c2", "options": ["OK"]})  # no deadline: nothing added
        assert sent[-1] == {"type": "choice", "id": "c2", "options": ["OK"]}
        await link.choice(None)
        assert sent[-1] == {"type": "choice", "id": None}

    asyncio.run(scenario())


def test_mute_silences_devindash_too():
    """Dec 4: with Mute on, the beaver still spoke every DevinDash line during a food order."""
    muted = [True]
    link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, muted=lambda: muted[0])
    speak = {"type": "speak", "id": 1_000_001, "text": "Here are your past orders."}
    audio = (1_000_001).to_bytes(4, "little") + b"\x10\x20" * 800
    hushed = link._hushed([speak, audio, {"type": "speak_end", "id": 1_000_001}])
    assert hushed[0] is speak and hushed[2]["type"] == "speak_end"  # the words still show
    assert hushed[1][:4] == audio[:4] and hushed[1][4:] == bytes(1600)  # same length, all silence
    muted[0] = False
    assert link._hushed([audio]) == [audio]  # Mute off: DevinDash's voice as it was


def test_cancel_or_close_during_devindash_leaves_at_once_and_devindash_discards():
    """Dec 4: Cancel on the cart kept the beaver on "Removing the cart" for minutes while Devin emptied it. Now
    Cancel, and Close on any DevinDash screen, tell DevinDash to discard and end the session right away; Devin goes on
    in the background. (Close was worse before: the frame never reached anything.)"""
    import json

    class Session:
        def __init__(self):
            self.got, self.closed = [], False

        async def from_device(self, frame):
            self.got.append(frame)

        async def close(self):
            self.closed = True

        def touch(self):
            pass

    class Beaver:
        client = None

        def __init__(self, frames):
            self.frames = [{"type": "websocket.receive", "text": json.dumps(f)} for f in frames]
            self.sent = []

        async def accept(self):
            pass

        async def receive(self):
            await asyncio.sleep(0)
            return self.frames.pop(0) if self.frames else {"type": "websocket.disconnect"}

        async def send_json(self, frame):
            self.sent.append(frame)

    async def scenario(kind):
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing)
        beaver, session = Beaver([{"type": kind}, {"type": "speak_done", "id": 7}]), Session()
        link._dash[beaver] = session
        link._state, link._board = {"type": "state", "mood": "idle"}, {"type": "board", "show": True}
        await link.serve(beaver, {})
        await asyncio.sleep(0.05)
        return session

    for kind in ("cancel", "food_close"):
        session = asyncio.run(scenario(kind))
        assert session.got[0] == {"type": "cancel"} and session.closed, (kind, session.got)
        assert {"type": "food_close"} not in session.got  # never sent on: DevinDash's server does not know it


def test_a_task_card_is_a_decision_card_on_a_lab_firmware_beaver():
    """Dec 5: the v1 firmware draws no "card" frame, so a spoken task was read back with nothing to start it. A
    lab-firmware beaver gets it as a decision card; Start reaches the task manager as the hold, Cancel as cancel."""
    from device_link import TASK_CHOICE, task_choice

    card = {"type": "card", "id": "c7", "kind": "start", "title": "Investigate in web-app",
            "text": "Claude Code in web-app. Investigate, read only: why the login redirect loses the page.",
            "bar": "Hold to start", "cancel": "Cancel", "speak_id": 12}
    shown = task_choice(card, None)
    assert shown["id"] == TASK_CHOICE + "c7" and shown["options"] == ["Start", "Cancel"] and shown["other"] is True
    assert "read only" in shown["question"]
    yes = task_choice({**card, "kind": "yes", "cancel": "Not now"}, None)
    assert yes["options"] == ["Yes", "Not now"] and yes["other"] is False and yes["agent"] == "Busy Beaver"
    under = {"type": "choice", "id": "q1", "options": ["Yes", "No"]}
    assert task_choice(None, under) is under and task_choice(None, None) == {"type": "choice", "id": None}

    got = []

    async def on_card(kind, msg, played):
        got.append((kind, msg, played(12)))

    sent = []

    class Beaver:
        client = None

        async def send_json(self, frame):
            sent.append(frame)

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, on_card=on_card)
        beaver = Beaver()
        link._clients[beaver] = asyncio.Lock()
        link._boards.add(beaver)
        await link.card(card)
        assert sent[-1]["id"] == TASK_CHOICE + "c7"  # the board beaver got the decision card, not the raw card
        link._played[beaver] = {12}
        # what the beaver's "choose" does, through the same routing as serve()
        if link._on_card is not None and link._task_card:
            await link._on_card("confirm_hold", {"id": "c7"}, lambda speech: speech in link._played.get(beaver, ()))
        await link.card({"type": "card", "id": None})
        assert sent[-1] == {"type": "choice", "id": None}

    asyncio.run(scenario())
    assert got == [("confirm_hold", {"id": "c7"}, True)]


def test_the_new_task_card_names_its_agent_and_repo_reads_back_without_the_hold_and_has_redo():
    """The New task confirmation (Dec 5 design): the agent in the header (its color dot and name), "New task - repo"
    (ASCII: the device font's own separator), the readback without " Hold to start." (the button says Start), Start,
    Cancel and the Redo talk button."""
    from device_link import TASK_CHOICE, task_choice

    card = {"type": "card", "id": "start-3-4", "kind": "start", "title": "why signup emails bounce", "speak_id": 9,
            "text": "Investigate why signup emails bounce", "cancel": "Cancel", "agent": "Devin", "alias": "web-app",
            "question": "Devin in web-app, up to 2 ACUs, asked not to push: Investigate why signup emails bounce."}
    shown = task_choice(card, None)
    assert shown == {"type": "choice", "id": TASK_CHOICE + "start-3-4", "agent": "Devin", "title": "New task - web-app",
                     "question": "Devin in web-app, up to 2 ACUs, asked not to push: Investigate why signup emails bounce.",
                     "options": ["Start", "Cancel"], "other": True, "other_label": "Redo"}
    assert all(c.isascii() for c in shown["title"] + shown["question"])
    assert task_choice({**card, "alias": ""}, None)["title"] == "New task"


def test_the_board_lists_only_known_agents_for_the_new_task_button():
    from device_link import device_board

    snap = {"caption": "", "sessions": [], "now": 0.0}
    assert device_board({**snap, "tasks": ["claude", "codex", "devin"]})["tasks"] == ["claude", "codex", "devin"]
    assert device_board({**snap, "tasks": ["codex", "cursor"]})["tasks"] == ["codex"]
    assert device_board(snap)["tasks"] == [] and device_board({**snap, "tasks": None})["tasks"] == []


class _Socket:
    """A beaver on the lab socket: plays its frames (dicts as text, bytes as audio), keeps what it was sent."""
    client = None

    def __init__(self, frames):
        import json
        self.frames = [{"type": "websocket.receive", "bytes": f} if isinstance(f, bytes)
                       else {"type": "websocket.receive", "text": json.dumps(f)} for f in frames]
        self.sent = []

    async def accept(self):
        pass

    async def receive(self):
        await asyncio.sleep(0.01)
        return self.frames.pop(0) if self.frames else {"type": "websocket.disconnect"}

    async def send_json(self, frame):
        self.sent.append(frame)


async def _serve(link, frames):
    """A lab-firmware beaver says hello, plays `frames`, and leaves; whatever its holds started has finished."""
    link._state, link._board = {"type": "state", "mood": "idle"}, {"type": "board", "show": True}
    await link.serve(_Socket([{"type": "hello", "stream": True, "board": True}, *frames]), {})
    await asyncio.sleep(0.1)


def _hold(turn, agent=None):
    """A hold on the beaver: {"type": "task_agent"} first when it began on an agent of the New task screen."""
    return ([{"type": "task_agent", "agent": agent}] if agent else []) + [
        {"type": "ptt_start", "turn": turn}, b"\x01\x00" * 8000, {"type": "ptt_end", "turn": turn}]


def test_a_hold_names_the_visible_card_even_after_another_draft_covers_it(monkeypatch):
    from unittest.mock import AsyncMock
    from watch_serve import create_watch_app

    async def scenario():
        app = create_watch_app("secret", usage_file=None)
        link = app.state.device
        link._transcribe = AsyncMock(return_value="My usual lunch")
        link._route = AsyncMock(return_value="food")
        link._dash_url = "unused"
        link._say = AsyncMock()
        shown = asyncio.Queue()
        choice = link.choice

        async def show(card):
            await choice(card)
            if card:
                shown.put_nowait(card)

        monkeypatch.setattr(link, "choice", show)
        replies, cards = [], []
        for sid in ("a", "b"):
            await app.state.watcher.update("codex", sid, name=sid, state="working", quiet=True)
            replies.append(asyncio.create_task(link._on_row_text("codex:" + sid, "First try")))
            cards.append(await asyncio.wait_for(shown.get(), 1))
        a, b = cards
        assert link.current_choice_id() == b["id"]
        hold = _hold(1)
        hold[0].update(origin="card", card_id=a["id"])
        await _serve(link, hold)
        redo = await asyncio.wait_for(shown.get(), 1)
        assert (redo["source_card"], redo["key"], redo["question"]) == (a["id"], "codex:a", "My usual lunch")
        await link._on_choose(redo["id"], redo["options"].index("Delete"))
        await asyncio.wait_for(replies[0], 1)
        assert link.current_choice_id() == b["id"]
        await _serve(link, hold)  # the old id has closed. The same words must not redo B or start a food request.
        link._say.assert_awaited_once()
        assert "moved on" in link._say.await_args.args[0]
        link._route.assert_not_awaited()
        assert link.current_choice_id() == b["id"] and not replies[1].done()
        await link._on_choose(b["id"], b["options"].index("Delete"))
        await asyncio.wait_for(replies[1], 1)

    asyncio.run(scenario())


def test_an_explicit_task_redo_cannot_follow_a_replacement_or_fall_through():
    from unittest.mock import AsyncMock

    async def transcribe(pcm):
        link._task_card = {"id": "b", "kind": "start"}
        return "Try again"

    redo, general, say = AsyncMock(), AsyncMock(), AsyncMock()
    link = DeviceLink(on_tap=_nothing, on_utterance=general, say=say, transcribe=transcribe, on_task_redo=redo)
    link._task_card = {"id": "a", "kind": "start"}
    first, second, missing = _hold(1), _hold(2), _hold(3)
    first[0].update(origin="card", card_id="task:a")
    second[0].update(origin="card", card_id="task:b")
    missing[0].update(origin="card")
    asyncio.run(_serve(link, first + second + missing))
    redo.assert_awaited_once_with("b", "Try again")
    general.assert_not_awaited()
    assert say.await_count == 2


def test_legacy_holds_keep_the_current_card_snapshot_and_new_holds_need_their_selection():
    from unittest.mock import AsyncMock, Mock
    from server import valid_message

    general, choice, say = AsyncMock(), Mock(), AsyncMock()
    transcribe = AsyncMock(return_value="Yes")
    link = DeviceLink(on_tap=_nothing, on_utterance=general, say=say, transcribe=transcribe, on_choice_text=choice)
    link._choice = {"type": "choice", "id": "b"}
    row, task, legacy = _hold(1), _hold(2), _hold(3)
    row[0]["origin"], task[0]["origin"] = "row", "task"
    for start in (row[0], task[0], legacy[0], {**legacy[0], "origin": "card", "card_id": "a"}):
        assert valid_message(start, "client_to_server")
    asyncio.run(_serve(link, row + task + legacy))
    assert say.await_count == 2 and transcribe.await_count == 1
    choice.assert_not_called()
    general.assert_awaited_once()
    voice = general.await_args.args[1]
    assert voice["card_at_press"] == voice["card_now"] == "b"


@pytest.mark.parametrize("probe", ["opening", "connected"])
def test_a_card_hold_is_answered_when_a_dash_page_that_was_opening_never_opens(probe):
    """Sol, Dec 16: a swipe to the food page starts a probe; if it fails before release, the card still gets the words,
    whether the probe was still opening or had already connected."""
    from unittest.mock import AsyncMock, Mock

    choice, say = Mock(return_value=True), AsyncMock()
    link = DeviceLink(on_tap=_nothing, on_utterance=AsyncMock(), say=say,
                      transcribe=AsyncMock(return_value="Ship it"), on_choice_text=choice)
    hold = _hold(1)
    hold[0].update(origin="card", card_id="a")

    class Beaver(_Socket):
        async def receive(self):
            if len(self.frames) == 3:  # the probe is pending when the hold starts
                if probe == "opening":
                    link._dash_starting.add(self)
                else:
                    link._dash[self] = AsyncMock()
            elif len(self.frames) == 1:  # and fails before the finger lifts
                link._dash_starting.discard(self)
                link._dash.pop(self, None)
            return await super().receive()

    async def scenario():
        await link.serve(Beaver([_HELLO, *hold]), {})
        await asyncio.sleep(0.1)

    link._state, link._board = _FREE, {"type": "board", "show": True}
    asyncio.run(scenario())
    choice.assert_called_once_with("a", "Ship it")
    say.assert_not_awaited()


@pytest.mark.parametrize("origin", ["row", "task", None])
@pytest.mark.parametrize("opens", ["before_start", "after_start", "before_end"])
def test_a_pending_dash_open_never_gets_a_targeted_turn_or_its_tail(origin, opens):
    from unittest.mock import AsyncMock

    general, target, say, session = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    transcribe = AsyncMock(return_value="Yes")
    link = DeviceLink(on_tap=_nothing, on_utterance=general, say=say, transcribe=transcribe,
                      on_row_text=target, on_task_text=target)
    selection = {"type": "task_agent", "agent": "devin"} if origin == "task" else {"type": "row_target", "key": "codex:a"}
    hold = _hold(1)
    if origin:
        hold[0]["origin"] = origin

    class Beaver(_Socket):
        async def receive(self):
            if len(self.frames) == {"before_start": 3, "after_start": 2, "before_end": 1}[opens]:
                link._dash[self] = session
            return await super().receive()

    beaver = Beaver([_HELLO, selection, *hold])
    link._state, link._board = _FREE, {"type": "board", "show": True}
    asyncio.run(link.serve(beaver, {}))
    session.from_device.assert_not_awaited()
    # Whether DevinDash took the screen is decided after speech, never at the press (a page that is opening may fail).
    transcribe.assert_awaited_once_with(hold[1])
    target.assert_not_awaited()
    general.assert_not_awaited()
    say.assert_awaited_once()
    assert "Nothing sent" in say.await_args.args[0]
    assert beaver.sent[-1] == {"type": "transcript", "turn": 1, "text": "", "rejected": True}


@pytest.mark.parametrize("end", ["ptt_cancel", "ptt_end"])
def test_a_relay_turn_stays_with_the_session_that_received_start(end):
    from unittest.mock import AsyncMock, call

    first, second = AsyncMock(), AsyncMock()
    link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing)
    hold = _hold(1)
    hold[-1]["type"] = end

    class Beaver(_Socket):
        async def receive(self):
            link._dash[self] = first if len(self.frames) == 3 else second
            return await super().receive()

    link._state, link._board = _FREE, {"type": "board", "show": True}
    asyncio.run(link.serve(Beaver(hold), {}))
    assert first.from_device.await_args_list == [call(frame) for frame in hold]
    second.from_device.assert_not_awaited()


def test_cancelling_a_local_hold_after_dash_opens_releases_only_that_turn():
    from unittest.mock import AsyncMock, call

    session, transcribe, say = AsyncMock(), AsyncMock(), AsyncMock()
    link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=say, transcribe=transcribe)
    first, second = _hold(1), _hold(2)
    first[-1]["type"] = "ptt_cancel"

    class Beaver(_Socket):
        async def receive(self):
            if len(self.frames) == 5:  # the local turn has started
                link._dash[self] = session
            return await super().receive()

    link._state, link._board = _FREE, {"type": "board", "show": True}
    asyncio.run(link.serve(Beaver([{"type": "row_target", "key": "codex:a"}, *first, *second]), {}))
    assert session.from_device.await_args_list == [call(frame) for frame in second]
    transcribe.assert_not_awaited()
    say.assert_not_awaited()


@pytest.mark.parametrize("selection", [{"type": "row_target", "key": "codex:a"}, {"type": "task_agent", "agent": "devin"}])
def test_a_slow_turn_keeps_its_destination_even_across_another_hold(monkeypatch, selection):
    import device_link
    from unittest.mock import AsyncMock, Mock

    clock = Mock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(device_link, "time", clock)  # leave asyncio's own clock alone
    row, task, general, say = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    second = asyncio.Event()

    async def transcribe(pcm):
        if len(pcm) == device_link.MAX_PTT_BYTES:
            await second.wait()
            clock.monotonic.return_value = 31  # 15 seconds speaking and another 16 transcribing
            return "The first reply"
        second.set()
        return "The next reply"

    link = DeviceLink(on_tap=_nothing, on_utterance=general, say=say, transcribe=transcribe,
                      on_row_text=row, on_task_text=task)
    first = [{"type": "ptt_start", "turn": 1}, bytes(device_link.MAX_PTT_BYTES), {"type": "ptt_end", "turn": 1}]
    asyncio.run(_serve(link, [selection, *first, {"type": "row_target", "key": "codex:b"}, *_hold(2)]))
    row.assert_any_await("codex:b", "The next reply")
    if "key" in selection:
        row.assert_any_await("codex:a", "The first reply")
        task.assert_not_awaited()
    else:
        task.assert_awaited_once_with("devin", "The first reply")
    assert row.await_count + task.await_count == 2
    general.assert_not_awaited()
    say.assert_not_awaited()


@pytest.mark.parametrize("selection", [{"type": "row_target", "key": "codex:a"}, {"type": "task_agent", "agent": "devin"}])
def test_an_expired_selection_reports_the_failure_and_consumes_only_that_hold(monkeypatch, selection):
    import device_link
    from unittest.mock import AsyncMock, Mock

    clock = Mock()
    clock.monotonic.side_effect = [0, device_link.ROW_TARGET_SECONDS]
    monkeypatch.setattr(device_link, "time", clock)
    target, general, say = AsyncMock(), AsyncMock(), AsyncMock()
    transcribe = AsyncMock(return_value="The next reply")
    link = DeviceLink(on_tap=_nothing, on_utterance=general, say=say, transcribe=transcribe,
                      on_row_text=target, on_task_text=target)
    asyncio.run(_serve(link, [selection, *_hold(1), *_hold(2)]))
    target.assert_not_awaited()
    say.assert_awaited_once()
    assert "expired" in say.await_args.args[0]
    transcribe.assert_awaited_once()
    general.assert_awaited_once()


@pytest.mark.parametrize("ordering", [False, True])
def test_an_unavailable_chat_never_falls_back_to_a_waiting_chat(ordering):
    from unittest.mock import AsyncMock

    async def transcribe(pcm):
        if ordering:  # DevinDash took the screen while the reply was being transcribed
            link._dash_starting.update(link._clients)
        return "Yes"

    row, general, say = AsyncMock(), AsyncMock(), AsyncMock()
    link = DeviceLink(on_tap=_nothing, on_utterance=general, say=say, transcribe=transcribe,
                      on_row_text=row if ordering else None)
    asyncio.run(_serve(link, [{"type": "row_target", "key": "codex:a"}, *_hold(1)]))
    say.assert_awaited_once()
    assert "Nothing sent" in say.await_args.args[0]
    row.assert_not_awaited()
    general.assert_not_awaited()


def test_a_hold_on_an_agent_of_the_new_task_screen_is_a_task_for_that_agent_and_nothing_else():
    """The firmware says which agent before it records, like a row's Hold to reply says its chat: those words go to the
    task manager for that agent (never to a waiting chat, the router or DevinDash). The next hold is back to normal, a
    cancelled hold forgets the agent, and an agent the lab does not know is ignored."""
    tasks, utterances = [], []

    async def on_task_text(agent, text):
        tasks.append((agent, text))

    async def on_utterance(text, voice):
        utterances.append(text)

    async def transcribe(pcm):
        return "Investigate why signup emails bounce"

    async def scenario(frames, **kwargs):
        link = DeviceLink(on_tap=_nothing, on_utterance=on_utterance, say=_nothing, transcribe=transcribe, **kwargs)
        await _serve(link, frames)

    asyncio.run(scenario(_hold(1, "devin") + _hold(2), on_task_text=on_task_text))
    assert tasks == [("devin", "Investigate why signup emails bounce")]
    assert utterances == ["Investigate why signup emails bounce"]  # the second hold had no agent: the usual way
    tasks.clear(), utterances.clear()
    cancelled = [{"type": "task_agent", "agent": "codex"}, {"type": "ptt_start", "turn": 1},
                 {"type": "ptt_cancel", "turn": 1}, *_hold(2)]
    asyncio.run(scenario(cancelled + _hold(3, "cursor"), on_task_text=on_task_text))
    assert tasks == [] and len(utterances) == 2
    said = []

    async def say(text, alert=False):
        said.append(text)

    async def off():  # voice tasks off: the words go nowhere, and the beaver says so
        await _serve(DeviceLink(on_tap=_nothing, on_utterance=on_utterance, say=say, transcribe=transcribe), _hold(1, "claude"))

    utterances.clear()
    asyncio.run(off())
    assert said == ["Voice tasks are off. Nothing started."] and utterances == []


def test_words_said_over_the_new_task_card_are_its_redo():
    """Redo on the confirmation card: a hold that began while the task start card was on this beaver replaces the
    task (for the same agent, in the task manager). Over a commit or yes card, or once the card has gone, the words
    take the usual way."""
    redone, utterances = [], []

    async def on_task_redo(card_id, text):
        redone.append((card_id, text))

    async def on_utterance(text, voice):
        utterances.append(text)

    async def scenario(card, frames, then=None):
        async def transcribe(pcm):
            if then is not None:  # the card changed while the words were written down
                link._task_card = then
            return "Report on why signup emails bounce"

        link = DeviceLink(on_tap=_nothing, on_utterance=on_utterance, say=_nothing, transcribe=transcribe,
                          on_task_redo=on_task_redo, on_task_text=_nothing)
        link._task_card = card
        await _serve(link, frames)

    start = {"type": "card", "id": "start-1-1", "kind": "start"}
    asyncio.run(scenario(start, _hold(1)))
    assert redone == [("start-1-1", "Report on why signup emails bounce")] and utterances == []
    redone.clear()
    asyncio.run(scenario({**start, "kind": "commit", "id": "commit-1-2"}, _hold(1)))
    asyncio.run(scenario(start, _hold(1), then={**start, "id": "start-2-3"}))  # another card took its place
    assert redone == [] and len(utterances) == 2


# ---- the DevinDash page and the background load (Dec 15)

_HELLO = {"type": "hello", "stream": True, "board": True}
_FREE = {"type": "state", "mood": "idle", "caption": ""}
_ORDERS = {**_FREE, "options": ["Pho Lantern"], "option_items": ["Chicken pho"], "options_at": 200_000}


@pytest.fixture
def dash(monkeypatch):
    """Keep the real frame and exit callbacks, with no DevinDash server or speech."""
    from unittest.mock import AsyncMock
    from devindash import DevinDashSession

    sessions, say = [], AsyncMock()

    async def connected(session):
        sessions.append(session)
        session.first_state = AsyncMock(return_value=_FREE)
        await session._send_device([_FREE])
        return True

    monkeypatch.setattr(DevinDashSession, "open", connected)
    monkeypatch.setattr(DevinDashSession, "say", say)
    return sessions, say


def test_devindash_hides_the_board_between_the_clock_sample_and_the_order(dash):
    from unittest.mock import AsyncMock
    from device_link import HIDE_BOARD, device_board
    from idle_views import IdleFeed

    async def scenario():
        sessions, _ = dash
        feed = IdleFeed(clock=lambda: 86390, local=time.gmtime, v1=True)
        board = device_board({"sessions": [], "idle": feed.board({}, None)})
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, devindash_url="unused",
                          voice=AsyncMock(return_value=b"audio"))
        beaver = _Beaver()
        link._clients[beaver] = asyncio.Lock()
        link._boards.add(beaver)
        await link._send(beaver, [board])
        await link._start_dash(beaver, 1, "My usual")
        ordered = {**_FREE, "mood": "ordered", "dry_run": False, "eta": "35 min"}
        await sessions[0]._send_device([ordered])
        assert beaver.sent[0]["idle"]["clock"] == 86390
        assert [f for f in beaver.sent if f["type"] == "board"] == [board, HIDE_BOARD]
        assert beaver.sent.index(HIDE_BOARD) < beaver.sent.index(ordered)
        await sessions[0].close()

    asyncio.run(scenario())


@pytest.mark.parametrize("replace", [False, True])
def test_a_food_hold_only_drafts_for_its_own_presented_menu(dash, replace):
    from unittest.mock import AsyncMock

    async def scenario():
        async def transcribe(pcm):
            if replace:
                food.frames([_FREE])
                food.frames([_ORDERS])
            return "The pho"

        say = AsyncMock()
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=say, transcribe=transcribe, devindash_url="unused")
        beaver = _Beaver()
        link._clients[beaver] = asyncio.Lock()
        session, food = await link._open_dash(beaver, "My usual")
        food.frames([_ORDERS])
        card = food.card["id"]
        press = await link._start_turn(beaver, {"origin": "card", "card_id": card, "turn": 1}, None)
        await link._heard(beaver, 1, bytes(16000), press)
        if replace:
            assert food.card["id"] != card and food.draft is None
            say.assert_awaited_once()
        else:
            assert food.draft["question"] == "The pho"
            say.assert_not_awaited()
        await session.close()

    asyncio.run(scenario())


def test_only_a_real_order_marks_the_saved_list_stale_and_an_eta_change_does_not(tmp_path):
    from food_options import DoorDashMemory, menu_from_state

    path = tmp_path / "doordash.json"
    memory, beaver = DoorDashMemory(path), object()
    menu = menu_from_state(_ORDERS)
    memory.orders(menu, 200_000)
    link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, doordash=memory)
    real = {"type": "state", "mood": "ordered", "dry_run": False}
    link._placed(beaver, [{**real, "dry_run": True}, _FREE])
    assert not memory.page(200_001)["stale"]
    link._placed(beaver, [real])
    assert DoorDashMemory(path).page(200_001)["stale"] and memory.saved() == (menu.options, 200_000)
    memory.orders(menu, 200_002)
    link._placed(beaver, [real, {**real, "eta": "20 min"}])
    assert not memory.page(200_003)["stale"]


@pytest.mark.parametrize("mode", ["live", "old", "placed", "fresh", "signed_out", "replay", "off", "failed"])
def test_first_beaver_loads_only_missing_or_stale_live_orders_once_without_taking_the_screen(tmp_path, dash, mode):
    from unittest.mock import AsyncMock
    from food_options import DoorDashMemory, LIST_WORDS, menu_from_state
    from idle_views import IdleFeed
    from watch_serve import create_watch_app

    async def scenario():
        sessions, say = dash
        path = tmp_path / "doordash.json"
        memory = DoorDashMemory(path)
        if mode in ("old", "placed", "fresh"):
            memory.orders(menu_from_state(_ORDERS), 100_000 if mode == "old" else 199_999)
        if mode == "placed":
            memory.mark_stale()
        if mode == "signed_out":
            memory.signed_out()
        app = create_watch_app("test", usage_file=None, clock=lambda: 200_000,
                               devindash_url=None if mode == "off" else "ws://unused",
                               doordash_file=None if mode in ("off", "replay") else path)
        link = app.state.device
        link._voice = AsyncMock(return_value=b"audio")
        link._say = AsyncMock()
        feed = IdleFeed(clock=lambda: 200_000, v1=True, doordash=memory)
        link._state = {"type": "state", "mood": "idle"}
        link._board = {"type": "board", "show": True, "idle": feed.board({}, None)}
        assert not sessions
        waiting, leave = asyncio.Event(), asyncio.Event()

        class Beaver(_Socket):
            async def receive(self):
                if not self.frames:
                    waiting.set()
                    await leave.wait()
                return await super().receive()

        beaver = Beaver([_HELLO, _HELLO])
        connected = asyncio.create_task(link.serve(beaver, {}))
        await asyncio.wait_for(waiting.wait(), 1)
        await asyncio.gather(*link._tasks)
        assert beaver.sent == [link._state, link._card] + [link._state, link._card, link._board] * 2
        assert not link.ordering()
        if mode in ("fresh", "signed_out", "replay", "off"):
            assert not sessions
            leave.set()
            await connected
            return
        assert len(sessions) == 1 and link._fetch.listing
        link._voice.assert_awaited_once_with(LIST_WORDS)
        say.assert_awaited_once()
        beaver.sent.clear()
        await sessions[0]._send_device([{"type": "state", "mood": "thinking"}, {"type": "speak", "id": 7}, b"audio"])
        await sessions[0]._send_device([_FREE if mode == "failed" else _ORDERS])
        assert sessions[0]._closed and not link._fetch.listing and not beaver.sent
        link._say.assert_not_called()
        leave.set()
        await connected
        if mode == "failed":
            assert memory.saved() is None
        else:
            assert memory.saved() == (menu_from_state(_ORDERS).options, 200_000)
            idle = feed.board({}, None)
            assert feed.moved(idle) and idle["hungry"]["orders"][0]["restaurant"] == "Pho Lantern"
            assert not idle["hungry"]["stale"]
            memory.mark_stale()
        await link.serve(_Socket([_HELLO]), {})  # even after a failure or another order
        assert len(sessions) == 1

    asyncio.run(scenario())


def test_start_waits_for_a_conversation_and_refresh_joins_even_before_devindash_says_busy(tmp_path, dash):
    from food_options import DoorDashMemory, LIST_WORDS

    async def scenario():
        sessions, say = dash
        voicing, ready = asyncio.Event(), asyncio.Event()

        async def voice(words):
            assert words == LIST_WORDS
            voicing.set()
            await ready.wait()
            return b"audio"

        memory = DoorDashMemory(tmp_path / "doordash.json")
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, devindash_url="ws://unused",
                          doordash=memory, voice=voice, wall=lambda: 200_000)
        beaver = _Beaver()
        link._clients[beaver] = asyncio.Lock()
        conversation, _ = await link._open_dash(beaver, "My usual")
        link._boards.add(beaver)
        link._maybe_load_orders()
        assert sessions == [conversation] and not link._tasks
        await conversation.close()
        await asyncio.wait_for(voicing.wait(), 1)
        assert len(sessions) == 2 and not link.ordering()
        await asyncio.wait_for(link._food_page(beaver, tap=True, refresh=True), 1)
        assert any(f.get("phase") == "listing" for f in beaver.sent)
        ready.set()
        await asyncio.gather(*link._tasks)
        say.assert_awaited_once()
        for session in sessions[1:]:
            await session._send_device([_ORDERS])
        assert not link._fetch.listing and link._food[beaver].card["options"] == ["Pho Lantern", "Not now"]
        await link._dash[beaver].close()

    asyncio.run(scenario())


@pytest.mark.parametrize("age,refresh,fetch", [
    (86401, False, False), (86401, True, True), (86401, None, True), (60, None, False),
    (None, True, True), (None, False, True), (None, None, True),
])
def test_refresh_a_tap_elsewhere_and_old_firmware(tmp_path, dash, age, refresh, fetch):
    from unittest.mock import AsyncMock
    from food_options import DoorDashMemory, LIST_WORDS, menu_from_state

    async def scenario():
        sessions, say = dash
        memory = DoorDashMemory(tmp_path / "doordash.json")
        if age is not None:
            memory.orders(menu_from_state(_ORDERS), 200_000 - age)
        voice = AsyncMock(return_value=b"audio")
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, devindash_url="ws://unused",
                          doordash=memory, voice=voice, wall=lambda: 200_000)
        tap = {"type": "food_page", "tap": True}
        if refresh is not None:
            tap["refresh"] = refresh
        beaver = _Socket([_HELLO, {"type": "food_page", "tap": False, "refresh": False}, tap])
        link._load_pending = False  # the startup check already ran
        link._board, link._state = {"type": "board", "show": True}, _FREE
        await link.serve(beaver, {})
        assert len(sessions) == 1  # the swipe opened nothing
        if fetch:
            voice.assert_awaited_once_with(LIST_WORDS)
            say.assert_awaited_once()
            assert any(f.get("phase") == "listing" for f in beaver.sent)
        else:
            assert any(f.get("options") == ["Pho Lantern", "Not now"] and not f["loading"] for f in beaver.sent)
            voice.assert_not_called()
            say.assert_not_called()

    asyncio.run(scenario())


def test_the_page_coming_up_or_a_tap_on_it_and_old_firmwares_food_open_all_open_the_page():
    opened = []

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing)

        async def food_page(ws, tap, refresh):
            opened.append((tap, refresh))

        link._food_page = food_page
        await _serve(link, [{"type": "food_page", "tap": False}, {"type": "food_page", "tap": True},
                            {"type": "food_open"}, {"type": "food_page"},
                            {"type": "food_page", "tap": True, "refresh": False},
                            {"type": "food_page", "tap": True, "refresh": True}])

    asyncio.run(scenario())
    assert opened == [(False, None), (True, None), (True, None), (False, None), (True, False), (True, True)]


def test_a_swipe_asks_nothing_while_doordash_is_signed_out_or_after_a_try_that_failed_but_a_tap_does(tmp_path):
    from food_options import DoorDashMemory

    async def voice(text):
        return b"\x01\x00" * 400

    async def scenario(tap, signed_out=False, failed=None):
        tried = []
        memory = DoorDashMemory(tmp_path / f"{tap}-{signed_out}-{failed}.json")
        if signed_out:
            memory.signed_out()
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, devindash_url="ws://unused",
                          voice=voice, doordash=memory)
        link._fetch.failed = failed

        async def open_dash(ws, shown, page=False, quiet=False):
            tried.append((shown, page, quiet))
            return None

        link._open_dash = open_dash
        beaver = object()
        link._clients[beaver] = asyncio.Lock()
        await link._food_page(beaver, tap)
        return tried

    assert asyncio.run(scenario(False)) == [("Your past orders", True, True)]  # a swipe: quiet if DevinDash is off
    assert asyncio.run(scenario(False, signed_out=True)) == []
    assert asyncio.run(scenario(False, failed=time.monotonic())) == []
    assert asyncio.run(scenario(False, failed=time.monotonic() - 61)) != []
    assert asyncio.run(scenario(True, signed_out=True, failed=time.monotonic())) == [("Your past orders", True, False)]


def test_close_while_past_orders_load_only_leaves_and_never_discards():
    """Close on "Getting your past orders": nothing to discard, and the list lands in DevinDash for the next open.
    Anywhere else Close is still a cancel (Dec 4)."""
    from types import SimpleNamespace

    class Session:
        def __init__(self):
            self.got, self.closed = [], False

        async def from_device(self, frame):
            self.got.append(frame)

        async def close(self):
            self.closed = True

    async def scenario(loading, menu=None):
        link, beaver, session = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing), object(), Session()
        link._dash[beaver], link._food[beaver] = session, SimpleNamespace(loading=loading, menu=menu)
        await link._food_close(beaver)
        return session

    loading = asyncio.run(scenario(True))
    assert loading.got == [] and loading.closed
    # The list landed as the Close was on its way (Sol, Dec 9): the card has no Close, so it was the loading screen's.
    landed = asyncio.run(scenario(False, menu=object()))
    assert landed.got == [] and landed.closed
    assert asyncio.run(scenario(False)).got == [{"type": "cancel"}]


def _stand_in_devindash(first: dict | None):
    """A DevinDash server as the lab sees it: sends `first` (its state) on connect, keeps what it gets."""
    import json
    import socket

    got, sockets = [], []

    async def serve(ws):
        sockets.append(ws)
        if first is not None:
            await ws.send(json.dumps(first))
        async for msg in ws:
            got.append(json.loads(msg)["type"] if isinstance(msg, str) else "sound")

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return port, serve, got, sockets


class _Beaver:
    client = None

    def __init__(self):
        self.sent = []

    async def send_json(self, frame):
        self.sent.append(frame)

    async def send_bytes(self, frame):
        self.sent.append(frame)


def test_devindash_relay_tags_only_the_device_side_and_checks_before_forwarding(monkeypatch):
    import hmac
    import json
    from devindash import DevinDashSession

    key = bytes(range(32))
    audio = b"\x01\x00" * 1600
    speech = (7).to_bytes(4, "little") + audio
    turn = [{"type": "ptt_start", "turn": 1}, audio, {"type": "ptt_end", "turn": 1}]
    tap = {"type": "tap"}

    def tag(prefix, count, data):
        return hmac.digest(key, prefix + count.to_bytes(8, "big") + data, "sha256")[:16]

    async def scenario(path):
        child = []

        class Child:
            async def send(self, data):
                child.append(json.loads(data) if isinstance(data, str) else data)

            close = _nothing

        async def open_child(session):
            session._ws = Child()
            return True

        monkeypatch.setattr(DevinDashSession, "open", open_child)
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing)
        link._state, link._board = {"type": "state", "mood": "idle"}, {"type": "board", "show": True}
        incoming = []
        for count, msg in enumerate([*turn, tap]):
            if isinstance(msg, bytes):
                incoming.append({"bytes": tag(b"db", count, msg) + msg})
            else:
                text = json.dumps(msg)
                incoming.append({"text": tag(b"dt", count, text.encode()).hex() + text})
        # Even on WSS, ignored mic data must authenticate before it is discarded.
        incoming.append({"bytes": tag(b"db", len(incoming), audio) + audio[:-1] + b"\x01"})

        class Beaver(_Beaver):
            closed = None

            async def send_text(self, wire):
                self.sent.append(wire)

            async def receive(self):
                if self not in link._dash:
                    session, _ = await link._open_dash(self, "Dinner")
                    await session._send_device([{"type": "speak", "id": 7, "text": "Café"}, speech])
                return {"type": "websocket.receive", **incoming.pop(0)}

            async def close(self, code):
                self.closed = code

        beaver = Beaver()
        await link.serve(beaver, {}, DeviceLink.Session(key, path))
        assert beaver.closed == 4401 and not incoming
        assert child == ([*turn, tap] if path == "lan" else [tap])
        assert len(beaver.sent) == 4
        for count, wire in enumerate(beaver.sent[:3]):
            assert wire[:32] == tag(b"st", count, wire[32:].encode()).hex()
        assert json.loads(beaver.sent[2][32:])["text"] == "Café"
        assert beaver.sent[3] == tag(b"sb", 3, speech) + speech

    asyncio.run(scenario("lan"))
    asyncio.run(scenario("wss"))


def test_a_swipe_can_show_cached_orders_but_never_asks_for_them_even_after_a_discard():
    from unittest.mock import AsyncMock
    from food_options import FoodChoices, LIST_WORDS

    free = {"type": "state", "mood": "idle", "caption": ""}

    async def scenario(state, tap=False):
        voice, say = AsyncMock(return_value=b"audio"), AsyncMock()
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, voice=voice, devindash_url="ws://unused")
        beaver = _Beaver()
        link._clients[beaver] = asyncio.Lock()
        link._boards.add(beaver)
        food = FoodChoices(lambda frames: link._send(beaver, frames), say, voice, None, page=True)
        food.frames([state])
        session = AsyncMock()
        session.first_state.return_value = state
        link._open_dash = AsyncMock(return_value=(session, food))
        await link._food_page(beaver, tap=tap)
        if state.get("relay_busy"):
            food.frames([free])  # a "wait" plan can ask when DevinDash finishes discarding a cart
            await asyncio.gather(*food._tasks)
        if tap:
            voice.assert_awaited_once_with(LIST_WORDS)
            say.assert_awaited_once()
        else:
            voice.assert_not_called()
            say.assert_not_called()
            if state.get("options"):
                assert food.card["options"] == ["Pho Lantern", "Not now"] and not food.card["loading"]
            else:
                session.close.assert_awaited_once()
                assert not beaver.sent

    for state in (free, {**free, "relay_busy": True}):
        asyncio.run(scenario(state))
        asyncio.run(scenario(state, tap=True))
    asyncio.run(scenario({**free, "options": ["Pho Lantern"], "option_items": ["Chicken pho"],
                          "options_at": int(time.time())}))


def test_the_page_asks_devin_once_on_tap_and_the_list_it_sends_is_the_card():
    import json
    import websockets

    free = {"type": "state", "mood": "idle", "caption": "", "items_count": 0, "total": None, "eta": None, "store": None,
            "items": [], "dry_run": True, "relay_busy": False}

    async def voice(text):
        return text.encode() * 20

    async def scenario():
        port, serve, got, sockets = _stand_in_devindash(free)
        async with websockets.serve(serve, "127.0.0.1", port):
            link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, voice=voice,
                              devindash_url=f"ws://127.0.0.1:{port}")
            beaver = _Beaver()
            link._clients[beaver] = asyncio.Lock()
            link._boards.add(beaver)
            await link._food_page(beaver, tap=False)
            assert got == ["hello"] and beaver not in link._dash
            assert {"type": "board", "show": False} not in beaver.sent
            await link._food_page(beaver, tap=True)
            await asyncio.sleep(0.2)
            frames = [f for f in beaver.sent if isinstance(f, dict)]
            hidden = frames.index({"type": "board", "show": False})
            listing = next(f for f in frames[hidden:] if f["type"] == "food")
            assert listing["phase"] == "listing" and listing["asked"] == "Your past orders"
            assert got[0] == "hello" and got.count("ptt_start") == 1 and got[-1] == "ptt_end"
            await sockets[-1].send(json.dumps({**free, "options": ["Pho Lantern"], "option_items": ["Chicken pho"],
                                              "prices": ["$15.75"], "option_dates": ["Nov 2"],
                                              "option_methods": ["pickup"], "options_at": int(time.time())}))
            await asyncio.sleep(0.2)
            card = [f for f in beaver.sent if isinstance(f, dict) and f.get("type") == "choice"][-1]
            assert card["style"] == "reorder" and card["methods"] == ["pickup", ""] and card["loading"] is False
            assert got.count("ptt_start") == 1 and beaver in link._dash
            await link._dash[beaver].close()

    asyncio.run(scenario())


def test_no_state_from_devindash_leaves_the_page_as_it_was(monkeypatch):
    import websockets
    import device_link

    monkeypatch.setattr(device_link, "FIRST_STATE_SECONDS", 0.3)

    async def voice(text):
        return b"\x01\x00" * 400

    async def scenario():
        port, serve, got, _ = _stand_in_devindash(None)
        async with websockets.serve(serve, "127.0.0.1", port):
            link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, voice=voice,
                              devindash_url=f"ws://127.0.0.1:{port}")
            beaver = _Beaver()
            link._clients[beaver] = asyncio.Lock()
            link._boards.add(beaver)
            await link._food_page(beaver, tap=False)
            await asyncio.sleep(0.1)
            assert beaver not in link._dash and {"type": "board", "show": False} not in beaver.sent
            assert "ptt_start" not in got and link._fetch.resting(time.monotonic())

    asyncio.run(scenario())


def test_a_slow_yes_keeps_the_request_held_when_its_own_hold_began():
    """Sol, Dec 15: a "yes" still being transcribed must not answer whatever a later press found held. Each turn
    carries the request and card of its own press."""
    held = iter(["request-A", "request-B"])
    said = []

    async def transcribe(pcm):
        if not said and not hasattr(transcribe, "first"):
            transcribe.first = True
            await asyncio.sleep(0.3)  # the first hold's words come back after the second hold began
            return "yes"
        return "what time is it"

    async def on_utterance(text, voice):
        said.append((text, voice["held_at_press"]))

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=on_utterance, say=_nothing, transcribe=transcribe,
                          held_id=lambda: next(held))
        await _serve(link, _hold(1) + _hold(2))
        await asyncio.sleep(0.4)

    asyncio.run(scenario())
    assert sorted(said) == [("what time is it", "request-B"), ("yes", "request-A")]


def _tagged(key, frames):
    """Frames as a proved beaver sends them: each tagged under the session key with its own counter."""
    import hmac
    import json

    wire = []
    for count, frame in enumerate(frames):
        text = json.dumps(frame)
        mac = hmac.digest(key, b"dt" + count.to_bytes(8, "big") + text.encode(), "sha256")[:16]
        wire.append({"type": "websocket.receive", "text": mac.hex() + text})
    return wire


@pytest.mark.parametrize("path,allowed", [("lan", False), ("wss", False), ("wss", True)])
def test_a_task_card_answers_from_the_public_path_only_when_allowed(path, allowed):
    """Sol, Dec 15: without BEAVER_TASKS_LAN, a beaver on the public path never answers a task card, even one made
    before away mode was on. On the LAN the start-up rule already decided."""
    from device_link import TASK_CHOICE

    key, answered = bytes(range(32)), []

    async def on_card(kind, msg, played):
        answered.append(kind)

    class Beaver(_Beaver):
        async def send_text(self, wire):
            self.sent.append(wire)

        async def receive(self):
            await asyncio.sleep(0.01)
            return frames.pop(0) if frames else {"type": "websocket.disconnect"}

    frames = _tagged(key, [{"type": "choose", "id": f"{TASK_CHOICE}t1", "index": 0}, {"type": "confirm_hold", "id": 1}])

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, on_card=on_card)
        link.remote_tasks = allowed
        link._state, link._board = {"type": "state", "mood": "idle"}, {"type": "board", "show": True}
        link._task_card = {"id": "t1", "kind": "start"}
        await link.serve(Beaver(), {}, DeviceLink.Session(key, path))
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert answered == ([] if path == "wss" and not allowed else ["confirm_hold", "confirm_hold"])


@pytest.mark.parametrize("real", [False, True])
def test_with_real_orders_only_the_beaver_itself_confirms_an_order(monkeypatch, real):
    """Sol, Dec 15: the browser stand-in orders right after its hold, with no undo. With real orders on, its Order
    never reaches DevinDash. In a dry run it still does, so the page stays useful for trying the flow."""
    import json

    from devindash import DevinDashSession

    child, said = [], []

    class Child:
        async def send(self, data):
            child.append(json.loads(data))

        close = _nothing

    async def open_child(session):
        session._ws = Child()
        return True

    async def say(text, *args, **kwargs):
        said.append(text)

    async def from_device(session, msg):
        child.append(msg)  # what the relay hands DevinDash; its own checks come after

    monkeypatch.setattr(DevinDashSession, "open", open_child)
    monkeypatch.setattr(DevinDashSession, "from_device", from_device)
    frames = [{"type": "websocket.receive", "text": json.dumps({"type": "confirm_hold", "id": 1, "total": "$9.00"})}]

    class Browser(_Beaver):
        async def accept(self):
            pass

        async def receive(self):
            if self not in links[0]._dash:
                await links[0]._open_dash(self, "Dinner")
            await asyncio.sleep(0.01)
            return frames.pop(0) if frames else {"type": "websocket.disconnect"}

    links = []

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=say, devindash_url="ws://127.0.0.1:1/ws?token=t",
                          voice=_nothing)
        links.append(link)
        link.real_orders = real
        link._state, link._board = {"type": "state", "mood": "idle"}, {"type": "board", "show": True}
        await link.serve(Browser(), {})
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert [m["type"] for m in child if m.get("type") == "confirm_hold"] == ([] if real else ["confirm_hold"])
    assert any("only from the beaver" in s for s in said) is real


def test_a_beaver_holds_cards_until_it_lets_go_or_leaves_and_card_away_names_its_card():
    held, away = [], []

    async def on_hold(on):
        held.append(on)

    async def on_away(card_id):
        away.append(card_id)

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, on_card_hold=on_hold, on_card_away=on_away)
        await _serve(link, [{"type": "card_hold", "on": True}, {"type": "card_hold", "on": True},
                            {"type": "card_away", "id": 7}, {"type": "card_hold", "on": "yes"}])
        assert held == [True, False] and away == [7]  # the second hold changes nothing, leaving lets go
        await _serve(link, [{"type": "card_hold", "on": True}, {"type": "card_hold", "on": False}])
        assert held == [True, False, True, False]

    asyncio.run(scenario())


def test_a_hold_past_its_time_limit_lets_go_and_a_fresh_hold_still_counts(monkeypatch):
    import device_link
    monkeypatch.setattr(device_link, "HOLD_SECONDS", 0.03)
    held = []

    async def on_hold(on):
        held.append(on)

    async def scenario():
        link = DeviceLink(on_tap=_nothing, on_utterance=_nothing, say=_nothing, on_card_hold=on_hold)
        idle = [{"type": "noop"}] * 8  # about 80 ms connected: the first hold runs out meanwhile
        await _serve(link, [{"type": "card_hold", "on": True}, *idle, {"type": "card_hold", "on": True}])
        assert held == [True, False, True, False]

    asyncio.run(scenario())
