"""Approvals: a Claude Code permission request waits for your yes or no on the beaver.

Off unless the server is started with approvals enabled. Nothing here ever approves on its own: a request that gets
no answer in time falls back to the normal permission dialog on the Mac ("ask"). A device tap never approves.

What a spoken yes can approve is deliberately narrow, because the ear only gets one short line:
- a single held request, the one that was held when you pressed the beaver and that this beaver read out to you;
- a short shell command with nothing chained, piped, redirected or substituted, or an edit to a file inside the
  session's own folder that is not hidden (.env, .claude, .git and the like).
Anything else (web fetches, MCP tools, long commands, files elsewhere) is shown in full on the lab page, whose
hold-to-approve button works only on this Mac, or answered in Claude Code's own dialog.
The beaver's card follows the same line (Dec 3): Yes and No for a request whose whole text fits on its screen, only No
for anything else. Saying no is always safe from anywhere.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

WAIT_SECONDS = 35.0  # under the installed hook's 40 s, with room to walk to the beaver and touch Yes (Dec 3)
MIN_SPOKEN_MS = 400  # shorter recordings are taps or noise; speech-to-text likes to hear "Okay." in them
YES = re.compile(r"^\W*(yes|yeah|yep|approve[d]?|go ahead|do it)\W*(please)?\W*$", re.I)
NO = re.compile(r"^\W*(no|nope|deny|denied|don'?t|do not|stop|cancel|reject)\W*(it|that)?\W*$", re.I)
_EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SPOKEN_CHARS = 70
# A command the ear cannot judge: chained, piped, redirected, substituted or multi-line.
_COMPLEX = re.compile(r"[;&|<>`\n\r]|\$\(")
FULL_CHARS = 4000


def _edit_path(tool_input: dict, cwd: str) -> tuple[str, bool]:
    """(path as spoken, True when it is inside the session folder and not hidden)."""
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(path, str) or not path:
        return "a file", False
    if not cwd:
        return os.path.basename(path), False
    try:
        rel = os.path.relpath(os.path.realpath(path), os.path.realpath(cwd))
    except ValueError:
        return os.path.basename(path), False
    inside = not rel.startswith("..") and not os.path.isabs(rel)
    hidden = any(part.startswith(".") for part in rel.split(os.sep))
    return (rel if inside else path), inside and not hidden


def describe(tool: object, tool_input: object, cwd: str = "") -> str:
    """What the request would do, in one short spoken line: 'run git push origin main', 'edit src/app.py'."""
    tool = tool if isinstance(tool, str) and tool else "a tool"
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash" and isinstance(data.get("command"), str):
        command = " ".join(data["command"].split())
        return "run " + (command if len(command) <= SPOKEN_CHARS else command[:SPOKEN_CHARS - 3].rstrip() + "...")
    if tool in _EDITS:
        return f"edit {_edit_path(data, cwd)[0]}"
    if tool == "WebFetch" and isinstance(data.get("url"), str):
        host = re.sub(r"^https?://", "", data["url"]).split("/", 1)[0]
        return f"fetch {host}"
    if tool.startswith("mcp__"):
        parts = tool.split("__")
        return f"use {parts[-1]} on {parts[1]}" if len(parts) >= 3 else f"use {tool}"
    return f"use {tool}"


def full_text(tool: object, tool_input: object) -> str:
    """Everything the request would do, for the screen: the whole command, or the tool and all its arguments."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash" and isinstance(data.get("command"), str):
        return data["command"]
    text = f"{tool}\n{json.dumps(data, indent=2, ensure_ascii=False)}"
    return text if len(text) <= FULL_CHARS else text[:FULL_CHARS] + "\n... (more on your Mac)"


SCREEN_CHARS = 1200  # what the beaver pages through, four lines at a time; a longer request is approved on the Mac


def _visible(text: str) -> str:
    """Printable ASCII as is; anything the beaver could not draw as a visible escape, so what it shows maps one to one
    to what Yes approves (Codex, Dec 4: "rm café" showed as "rm cafe"). Runs of spaces read as one (layout)."""
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n ")
        elif ch == "\t":
            out.append("\\t")
        elif " " <= ch <= "~":
            out.append(ch)
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else f"\\U{ord(ch):08x}")
    return " ".join("".join(out).split())


def screen_text(tool: object, tool_input: object, cwd: str = "") -> str:
    """The whole request as the beaver shows it: the command, or the file and every change, on running lines.
    Empty when it cannot be shown exactly: then it is approved on the Mac."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash" and isinstance(data.get("command"), str):
        text = "Run: " + data["command"]
    elif tool in _EDITS:
        path = _edit_path(data, cwd)[0]
        if tool == "NotebookEdit":
            # The cell and what goes in it (Codex, Dec 4: it read as an empty replacement).
            text = (f"Edit notebook {path}: {data.get('edit_mode') or 'replace'} cell {data.get('cell_id') or ''} "
                    f"with \"{data.get('new_source', '')}\"")
        elif isinstance(data.get("content"), str):
            text = f"Write {path}: {data['content']}"
        else:
            edits = data["edits"] if isinstance(data.get("edits"), list) else [data]
            # "every occurrence" when it replaces them all (Codex, Dec 4: replace_all was not on the screen).
            text = f"Edit {path}: " + "; ".join(
                f'replace{" every" if e.get("replace_all") else ""} "{e.get("old_string", "")}" with '
                f'"{e.get("new_string", "")}"' for e in edits if isinstance(e, dict))
    else:
        text = describe(tool, tool_input, cwd).capitalize() + ": " + json.dumps(data, ensure_ascii=False)
    if tool == "Bash" and re.search(r"\S[ \t]{2,}\S", str(data.get("command") or "")):
        return ""  # doubled spaces inside a command line can matter ("a  b"): only the Mac shows them exactly
    return _visible(text)


def speakable(tool: object, tool_input: object, cwd: str = "") -> bool:
    """True when the spoken line is the whole request, so a spoken yes knows what it approves."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool == "Bash":
        command = data.get("command")
        return isinstance(command, str) and len(" ".join(command.split())) <= SPOKEN_CHARS and not _COMPLEX.search(command)
    if tool in _EDITS:
        return _edit_path(data, cwd)[1]
    return False


@dataclass
class Pending:
    id: str
    session: str
    what: str
    created: float
    future: asyncio.Future = field(repr=False)
    full: str = ""
    voice_ok: bool = True
    screen: str = ""  # screen_text(): what the beaver shows
    timed_out: bool = False  # the deadline passed with no answer (not one answered on the Mac, or dropped)
    wait: float | None = None  # its own, shorter time on the beaver (you are at the Mac); None: the gate's wait

    def expires_at(self, wait_seconds: float) -> float:
        """When the Mac's own dialog takes it over, on the clock `created` came from: the one deadline every screen
        counts down to."""
        return self.created + (wait_seconds if self.wait is None else min(self.wait, wait_seconds))


class Approvals:
    def __init__(
        self,
        *,
        enabled: bool = False,
        wait_seconds: float = WAIT_SECONDS,
        on_change: Callable[[], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.enabled = enabled
        self._wait = wait_seconds
        self._on_change = on_change
        self._clock = clock
        self._pending: dict[str, Pending] = {}
        self._ids = itertools.count(1)

    @property
    def wait_seconds(self) -> float:
        return self._wait

    def oldest(self) -> Pending | None:
        return min(self._pending.values(), key=lambda p: p.created, default=None)

    def view(self) -> dict | None:
        """The request the lab page shows its approve and deny buttons for."""
        p = self.oldest()
        if p is None:
            return None
        return {"id": p.id, "session": p.session, "what": p.what, "full": p.full, "voice_ok": p.voice_ok,
                "count": len(self._pending), "expires": p.expires_at(self._wait)}

    def open(self, session: str, tool: object, tool_input: object, cwd: str = "", wait: float | None = None) -> Pending:
        p = Pending(str(next(self._ids)), session, describe(tool, tool_input, cwd), self._clock(),
                    asyncio.get_running_loop().create_future(), full_text(tool, tool_input),
                    speakable(tool, tool_input, cwd), screen_text(tool, tool_input, cwd), wait=wait)
        self._pending[p.id] = p
        return p

    def discard(self, p: Pending) -> None:
        """Forget a request that could not be announced (the hook then gets no decision)."""
        self._pending.pop(p.id, None)
        if not p.future.done():
            p.future.set_result("ask")

    async def wait(self, p: Pending) -> str:
        """'allow', 'deny', or 'ask' when nobody answered in time (the Mac then shows its normal dialog).

        The clock started when the request arrived, not when this was called: speaking it out takes a few seconds.
        """
        await self._changed()
        try:
            left = max(0.0, p.expires_at(self._wait) - self._clock())
            return await asyncio.wait_for(asyncio.shield(p.future), left)
        except asyncio.TimeoutError:
            p.timed_out = True
            return "ask"
        finally:
            self._pending.pop(p.id, None)
            await self._changed()

    def voice_target(self, held_at_press: str | None = None, heard: bool = True) -> tuple[Pending | None, str]:
        """The request a spoken yes or no would answer, or why voice cannot answer it.

        `held_at_press` is the request that was held when the beaver was pressed; `heard` says whether that beaver
        read it out. A yes never lands on a request the person did not hear, or on a newer one.
        """
        if len(self._pending) > 1:
            return None, "Two requests are waiting. Answer them on your Mac."
        p = self.oldest()
        if p is None:
            return None, ""
        if not p.voice_ok:
            return None, "That one can't be approved by voice. Check it on your Mac."
        if held_at_press != p.id or not heard:
            return None, f"Claude Code is waiting. It wants to {p.what}. Hold the beaver and say yes or no."
        return p, ""

    def decide(self, request_id: str | None, decision: str) -> Pending | None:
        """Answer one request (the oldest when no id is given). Returns it, or None if it is gone or already answered."""
        if decision not in ("allow", "deny") or not self.enabled:  # switched off: the Mac's own dialog decides
            return None
        p = self._pending.get(request_id) if request_id else self.oldest()
        if p is None or p.future.done():
            return None
        if self._clock() >= p.expires_at(self._wait):  # past its deadline: too late, whatever the timeout task did
            return None
        p.future.set_result(decision)
        return p

    def holds(self, session: str) -> bool:
        """Whether a permission request of this session still waits for an answer on the beaver."""
        return any(p.session == session and not p.future.done() for p in self._pending.values())

    def disable(self) -> None:
        """Approvals off from now on (Dec 15, away mode): every request still waiting goes back to the Mac's dialog."""
        self.enabled = False
        for p in list(self._pending.values()):
            if not p.future.done():
                p.future.set_result("ask")

    def drop_session(self, session: str) -> None:
        """A session that ended or moved on no longer waits for an answer."""
        for p in list(self._pending.values()):
            if p.session == session and not p.future.done():
                p.future.set_result("ask")

    async def _changed(self) -> None:
        if self._on_change:
            await self._on_change()
