"""What the user says to the beaver (typed in the browser, or held and spoken on the device) and where it goes.

    "yes" / "no"                  answer the permission request the beaver is holding (approvals mode)
    "say that again"              repeat the last announcement
    "what did I miss"             the brief
    "new task: fix the login"     propose a voice task, or say that voice tasks are off
    anything else                 the answer to the session that has waited longest

With voice tasks on (BEAVER_TASKS), a task line ("new task", "task for", "dispatch", or an agent's name with a mode
verb in its first four words) becomes a card to hold, and these work too:
    "tasks" / "what are my tasks"  the brief, with the tasks
    "stop task" / "stop task 7"    stop the one running task, or task 7
    "read the result"              the last finished task's line again
A spoken or typed yes never accepts a card: only a hold on the beaver, or Start on this Mac's Watcher page.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

from approvals import MIN_SPOKEN_MS, NO, YES, Approvals
from task_parser import is_task_start
from watch import Watcher

log = logging.getLogger("beaver.watch")

_REPEAT = re.compile(r"^\W*(repeat|again|say (that|it) again|what was (that|the question))\W*$", re.I)
_BRIEF = re.compile(
    # People say it many ways: "what did I miss", "what I did miss", "what have I missed", "what happened".
    r"\b(status|brief( me)?|what (did|have) i miss(ed)?|what i (did |have )?miss(ed)?|"
    r"what(('?s| is| has)? (up|new|happening|happened|going on))|anything new|roll ?call|how'?s it going|catch me up)\b",
    re.I,
)
# Focus mode: only what needs you is spoken. "focus off" is checked first.
_MUTE_OFF = re.compile(r"^\W*(unmute|sound on|(turn )?(silence|meeting mode) off|stop (the )?(silence|meeting mode))\W*$", re.I)
_MUTE_ON = re.compile(r"^\W*(mute|silence|be quiet|meeting mode( on)?|(turn on|start) (the )?(silence|meeting mode))\W*$", re.I)
_FOCUS_OFF = re.compile(r"^\W*(focus( mode)? off|(turn off|stop|end) (the )?focus( mode)?|quiet mode off)\W*$", re.I)
_FOCUS_ON = re.compile(r"^\W*(focus( mode)?( on)?|(turn on|start) (the )?focus( mode)?|quiet mode( on)?)\W*$", re.I)
_DISPATCH = re.compile(
    r"^\W*(?:new (?:task|session)|start (?:a )?(?:new )?(?:task|session)|dispatch)\b\W*(.*)$", re.I | re.S,
)
_TASKS = re.compile(r"^\W*(?:(?:what are )?my tasks|tasks|list (?:my |the )?tasks)\W*$", re.I)
_NUMBERS = {w: n for n, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                       "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
_STOP_TASK = re.compile(rf"^\W*stop (?:the )?task(?: (?:number )?(\d+|{'|'.join(_NUMBERS)}))?\W*$", re.I)
_READ_RESULT = re.compile(r"^\W*(?:read|say|repeat) (?:me )?the (?:last )?result\W*$", re.I)
# The questions the beaver answers itself ("Ask me", a tap on an empty spot).
_TIME = re.compile(r"\b(what time is it|what'?s the time)\b", re.I)
_LIMITS = re.compile(r"\b(how much is left|(?:my )?limits?|usage)\b", re.I)
_WHO = re.compile(r"\b(who needs me|who'?s waiting)\b", re.I)
_RUNNING = re.compile(r"\b(what'?s running|what is running)\b", re.I)


class Commands:
    def __init__(self, watcher: Watcher, devin=None, *, allow_dispatch: bool = False, approvals: Approvals | None = None,
                 allow_answers: bool = True, on_announced=None, tasks=None):
        """`tasks`: the lab's TaskManager when voice tasks are on, else None.
        Dec 15: keep allow_dispatch for existing callers. Only TaskSettings.allow_devin enables paid starts.
        """
        self._on_announced = on_announced  # told when a held request is read out again, so devices count it as heard
        self._watcher = watcher
        self._devin = devin
        self._allow_answers = allow_answers
        self._approvals = approvals
        self._tasks = tasks

    def is_command(self, text: str) -> bool:
        """A short command the beaver handles itself (yes, no, repeat, brief, new task): no routing needed."""
        text = " ".join(text.split())
        tasks = self._tasks is not None and bool(
            is_task_start(text) or _TASKS.match(text) or _STOP_TASK.match(text) or _READ_RESULT.match(text))
        return bool(YES.match(text) or NO.match(text) or _REPEAT.match(text) or _DISPATCH.match(text)
                    or _FOCUS_OFF.match(text) or _FOCUS_ON.match(text) or _MUTE_ON.match(text) or _MUTE_OFF.match(text)
                    or tasks
                    or (len(text.split()) <= 6 and _BRIEF.search(text)))

    async def decide(self, request_id: str | None, decision: str) -> str:
        """Answer a held permission request. Returns 'allow', 'deny' or 'none' if there was nothing to answer."""
        pending = self._approvals.decide(request_id, decision) if self._approvals else None
        if pending is None:
            await self._watcher.say("That request is gone. Answer it on your Mac.")
            return "none"
        await self._watcher.say(f"{'Approved' if decision == 'allow' else 'Denied'}: {pending.what}.")
        return decision

    async def handle(self, text: str, voice: dict | None = None) -> str:
        """Act on one utterance. Returns what it was taken as: repeat, brief, dispatch, answer, allow, deny or none.

        `voice` comes with speech from a device: {'held_at_press': request id held when the beaver was pressed,
        'heard': whether that beaver read the request out, 'ms': how long the recording was}. Typed text from the
        lab page has none: the page shows the request.
        """
        text = " ".join(text.split())
        if not text:
            await self._watcher.say("Sorry, I did not catch that.")
            return "none"
        card_open = getattr(self, "card_open", None)  # set by watch_serve: a decision or draft card is on the beaver
        answer_claude = getattr(self, "answer_claude", None)
        if voice is not None and card_open is not None and card_open() and voice.get("card_now") is not None \
                and voice.get("card_at_press") != voice.get("card_now"):
            # You began speaking to one card (or none) and another is on screen now: these words were not for it.
            await self._watcher.say("The question changed while you spoke. Nothing was sent.")
            return "none"
        dispatch = _DISPATCH.match(text)
        if dispatch and self._tasks is None:
            await self._watcher.say("New tasks need voice tasks turned on.")
            return "dispatch"
        if voice is not None and card_open is not None and card_open() and answer_claude is not None \
                and answer_claude("", text):
            return "answered"  # "yes, raise the limit" answers the card; it is not a question about limits
        if _REPEAT.match(text):
            await self._watcher.repeat()
            return "repeat"
        if _MUTE_OFF.match(text) or _MUTE_ON.match(text):
            on = not _MUTE_OFF.match(text)
            await self._watcher.set_muted(on)  # muting is silent: the MUTED tag on the screen is the answer
            if not on:
                await self._watcher.say("Sound on.")
            return "mute"
        if not dispatch and len(text.split()) <= 8 and await self._ask(text):
            return "ask"
        if _FOCUS_OFF.match(text) or _FOCUS_ON.match(text):
            on = not _FOCUS_OFF.match(text)
            await self._watcher.set_focus(on)
            await self._watcher.say("Focus on. I'll only speak when something needs you." if on
                                    else "Focus off. I'll tell you when agents finish, too.")
            return "focus"
        held = self._approvals.oldest() if self._approvals else None
        if held is not None:
            # While a permission request is held, only a clear yes or no answers it; anything else asks again.
            # Voice answers only a single request whose spoken line is the whole command, and only the one this
            # beaver read out and that was held when it was pressed (see Approvals.voice_target).
            if voice is None:
                target, why = self._approvals.voice_target(held.id, True)
            elif voice.get("ms", 0) < MIN_SPOKEN_MS:
                target, why = None, "Hold the beaver a little longer and say yes or no."
            else:
                target, why = self._approvals.voice_target(voice.get("held_at_press"), bool(voice.get("heard")))
            if target is None:
                await self._watcher.say(why)
                if why.startswith("Claude Code is waiting") and self._on_announced:
                    self._on_announced(held.id)
                return "none"
            if YES.match(text):
                return await self.decide(target.id, "allow")
            if NO.match(text):
                return await self.decide(target.id, "deny")
            await self._watcher.say(f"Say yes or no. Claude Code wants to {target.what}.")
            return "none"
        if self._tasks is not None:
            # Older "start a session" lines go through the same card and caps as "new task" (Dec 15).
            if dispatch and not is_task_start(text):
                text = f"new task: {dispatch.group(1)}"
            taken = await self._task_command(text)
            if taken:
                return taken
        # A long sentence that happens to contain "status" is an answer, not a request for the brief.
        if len(text.split()) <= 6 and _BRIEF.search(text):
            await self._watcher.brief()
            return "brief"
        return await self._answer(text)

    async def _ask(self, text: str) -> bool:
        """A question the beaver answers itself: the time, the limits, who needs you, what is running."""
        if _TIME.search(text):
            await self._watcher.say(f"It's {datetime.now().strftime('%-I:%M %p')}.")
        elif _WHO.search(text):
            waiting = self._watcher.waiting()
            await self._watcher.say("Nothing is waiting on you." if not waiting else
                                    " ".join(f"{s.agent} on {s.name} needs you." for s in waiting[:3]))
        elif _RUNNING.search(text):
            await self._watcher.brief()
        elif _LIMITS.search(text):
            limits_text = getattr(self, "limits_text", None)  # set by watch_serve
            await self._watcher.say(limits_text() if limits_text else "I don't have your limits right now.")
        else:
            return False
        return True

    async def _task_command(self, text: str) -> str:
        """A voice-task line, or '' to let the usual paths take it."""
        card = self._tasks.card
        if card is not None and (YES.match(text) or NO.match(text)):
            await self._watcher.say("Hold the bar to start." if card.kind == "start" else "Hold the bar for yes.")
            return "none"
        if is_task_start(text):
            await self._tasks.heard(text)
            return "task"
        stop = _STOP_TASK.match(text)
        if stop:
            number = stop.group(1)
            await self._tasks.stop(None if number is None else
                                   int(number) if number.isdigit() else _NUMBERS[number.lower()])
            return "stop"
        if _READ_RESULT.match(text):
            await self._tasks.read_result()
            return "result"
        if _TASKS.match(text):
            await self._watcher.brief(self._tasks.summary())
            return "brief"
        return ""

    async def _answer(self, text: str) -> str:
        waiting = self._watcher.waiting()
        answer_claude = getattr(self, "answer_claude", None)  # set by watch_serve: the hook that waits for you
        delivered = answer_claude("", text) if answer_claude is not None else False
        if delivered:  # a card is on the screen: it gets the words (a draft shows them; a decision gets a review card)
            return "answered"
        if not waiting:
            await self._watcher.say("Nothing is waiting on you.")
            return "none"
        target = waiting[0]
        reply_to = getattr(self, "reply_to", None)  # set by watch_serve: your words as a draft, then to that chat
        if reply_to is not None and not target.sid.startswith("task-"):
            # Spoken words never go out unread (a v1 rule): a draft first, then Send, whatever the agent (round-2
            # user test, Dec 3: Devin used to get them directly).
            await reply_to(f"{target.source}:{target.sid}", text)
            return "answer"
        if answer_claude is not None and answer_claude(target.sid, text):  # Claude Code or Codex, waiting in its hook
            await self._watcher.say(f"Sent to {target.agent} on {target.name}.")
            return "answered"
        if target.source != "devin" or target.sid.startswith("task-"):  # a task's question waits on the Mac
            await self._watcher.say(f"I can't answer {target.agent} on {target.name} from here yet. Open it on your Mac.")
            return "none"
        if self._devin is None:
            await self._watcher.say("Devin is not connected.")
            return "none"
        if not self._allow_answers:
            await self._watcher.say("Answering Devin from the beaver is turned off. Open it on your Mac.")
            return "none"
        if (YES.match(text) or NO.match(text)) and self._watcher.now() - target.since > 120:
            # A bare yes or no only answers a question the beaver read out in the last two minutes.
            await self._watcher.say(f"Devin on {target.name} asked a while ago. Say a few more words, or answer on your Mac.")
            return "none"
        try:
            await self._devin.send_message(target.sid, text)
        except Exception as exc:
            log.warning("Devin send failed (%s)", type(exc).__name__)
            await self._watcher.say("I could not reach Devin. Nothing was sent.")
            return "none"
        await self._watcher.say(f"Sent to {target.agent} on {target.name}.")
        return "answer"
