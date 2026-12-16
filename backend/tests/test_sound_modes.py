"""Three sound modes (Dec 15): talk, chime only (a chime for done, another for needs you), silent."""
import asyncio
import json

from fastapi.testclient import TestClient

from test_watch import SECRET, WavSpeaker
from watch import Watcher
from watch_serve import NEXT_SOUND, SOUND_LABELS, create_watch_app


def test_chime_only_turns_announcements_into_chimes_and_keeps_what_you_ask_for_spoken():
    async def scenario():
        said, chimed, states = [], [], []

        async def on_say(text, alert):
            said.append(text)

        async def on_chime(state):
            chimed.append(state)

        async def on_state(snapshot):
            states.append(snapshot["sound"])

        watcher = Watcher(on_state, on_say, on_chime=on_chime)
        await watcher.update("claude", "a", name="tests", state="working")
        await watcher.update("claude", "a", name="tests", state="finished")
        assert said == ["Claude Code finished tests."] and chimed == []
        await watcher.set_sound("chime")
        assert (watcher.sound, states[-1]) == ("chime", "chime")
        await watcher.update("claude", "a", name="tests", state="waiting", detail="Commit?")
        await watcher.card_away(watcher.snapshot()["card"]["id"])  # a touch: the next card and its chime go up
        await watcher.update("codex", "b", name="lint", state="finished", fresh=True)
        assert chimed == ["waiting", "finished"] and len(said) == 1
        await watcher.repeat()
        assert said[-1] == "Codex finished lint."  # "repeat" says the last announcement in words
        await watcher.say("It's 4:10 PM.")  # an answer to you is still spoken
        assert said[-1] == "It's 4:10 PM."
        await watcher.set_muted(True)
        assert watcher.sound == "silent" and not watcher.chime_only
        await watcher.set_muted(False)
        assert watcher.sound == "talk"

    asyncio.run(scenario())


def test_the_control_center_tile_moves_talk_to_chime_to_silent_and_back():
    assert [NEXT_SOUND[m] for m in ("talk", "chime", "silent")] == ["chime", "silent", "talk"]
    assert set(SOUND_LABELS) == {"talk", "chime", "silent"}


def test_the_board_counts_each_chime_kind_and_the_mode_is_saved(tmp_path):
    state_file = tmp_path / "sessions.json"
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, transcripts=None,
                           codex_index=None, state_file=state_file)
    headers = {"X-Beaver-Token": SECRET}

    def board(dev):
        while True:
            frame = dev.receive()
            if frame.get("text") and json.loads(frame["text"]).get("type") == "board":
                return json.loads(frame["text"])

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as dev:
            dev.send_json({"type": "hello", "stream": True, "board": True})
            assert board(dev)["sound"] == "talk"
            asyncio.run(app.state.watcher.set_sound("chime"))
            note = {"session_id": "c1", "cwd": "/tmp/app", "hook_event_name": "Notification",
                    "message": "Claude needs your permission to use Bash"}
            assert client.post("/hook/claude", json=note, headers=headers).status_code == 200
            seen = board(dev)
            while seen["chime2"] == 0:
                seen = board(dev)
            assert (seen["sound"], seen["chime"], seen["chime2"]) == ("chime", 0, 1)
    assert json.loads(state_file.read_text())["chime_only"] is True
    again = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcripts=None, codex_index=None,
                             state_file=state_file)
    assert again.state.watcher.sound == "chime"


def test_the_control_center_stays_open_on_the_sound_tile_and_home_goes_to_the_beavers_screen(tmp_path):
    """Sahar, Dec 15: the sound tile changed the mode and then closed the control center; it stays open now and closes
    on a touch outside. Home, first and top left, takes the beaver back to its own screen."""
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, transcripts=None,
                           codex_index=None)

    def next_of(dev, kind):
        while True:
            frame = dev.receive()
            if frame.get("text") and json.loads(frame["text"]).get("type") == kind:
                return json.loads(frame["text"])

    with TestClient(app) as client, client.websocket_connect(f"/ws?token={SECRET}") as dev:
        dev.send_json({"type": "hello", "stream": True, "board": True})
        dev.send_json({"type": "menu"})
        menu = next_of(dev, "choice")
        assert menu["options"] == ["Home", "Sound: Talk", "Volume: High", "Usage", "DevinDash"]
        dev.send_json({"type": "choose", "id": menu["id"], "index": 1})
        again = next_of(dev, "choice")  # the same card, refreshed in place: it never closes in between
        assert again["id"] == menu["id"] and again["options"] == ["Home", "Sound: Chime", "Volume: High", "Usage", "DevinDash"]
        assert app.state.watcher.sound == "chime"
        dev.send_json({"type": "choose", "id": again["id"], "index": 0})
        assert next_of(dev, "goto") == {"type": "goto", "view": "home"}


def test_the_volume_tile_steps_high_mid_low_and_back_and_is_saved(tmp_path):
    """Sahar, Dec 15: sometimes too loud, sometimes a meeting. One tile, like the sound tile: it stays open, the board
    carries the level for the beaver's speaker, and a restart keeps it."""
    state_file = tmp_path / "sessions.json"
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, transcripts=None,
                           codex_index=None, state_file=state_file)

    levels = []  # every level a board carried, in order

    def next_of(dev, kind):
        while True:
            frame = dev.receive()
            msg = json.loads(frame["text"]) if frame.get("text") else {}
            if msg.get("type") == "board":
                levels.append(msg["volume"])
            if msg.get("type") == kind:
                return msg

    with TestClient(app) as client, client.websocket_connect(f"/ws?token={SECRET}") as dev:
        dev.send_json({"type": "hello", "stream": True, "board": True})
        assert next_of(dev, "board")["volume"] == "high"
        dev.send_json({"type": "menu"})
        card = next_of(dev, "choice")
        for label in ("Volume: Mid", "Volume: Low", "Volume: High", "Volume: Mid"):
            dev.send_json({"type": "choose", "id": card["id"], "index": 2})
            card = next_of(dev, "choice")
            assert card["options"][2] == label
    assert app.state.watcher.volume == "mid" and levels[-1] == "mid" and "low" in levels
    assert json.loads(state_file.read_text())["volume"] == "mid"
    again = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), transcripts=None, codex_index=None,
                             state_file=state_file)
    assert again.state.watcher.volume == "mid"
