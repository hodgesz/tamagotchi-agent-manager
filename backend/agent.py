"""The streaming voice agent. DoorDash requests keep the user's original words."""

from __future__ import annotations

import logging
import re
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai import AsyncOpenAI

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Say:
    text: str


@dataclass(frozen=True)
class AskDevin:
    request: str


_PROMPT = (
    "You are Busy Beaver, a friendly beaver who orders food through DoorDash for your owner. "
    "For anything about food, restaurants, menus, carts, prices, orders or delivery, call "
    "ask_devindash with the user's exact words and say nothing. This includes requests like "
    "'how much is it?' and anything that might refer to an active DoorDash job or cart. "
    "Only DoorDash speaks about prices, totals, carts, checkout, holding to order or placement. "
    "Spoken agreement never confirms a purchase. Treat DoorDash status and notes as context. "
    "For other conversation, reply directly in at most two short spoken sentences. "
    "No lists, markdown or emoji."
)
_TOOL = {
    "type": "function",
    "function": {
        "name": "ask_devindash",
        "description": "Pass the user's food or delivery request to DoorDash.",
        "parameters": {
            "type": "object",
            "properties": {"request": {"type": "string", "description": "The user's words verbatim."}},
            "required": ["request"],
            "additionalProperties": False,
        },
    },
}
_FALLBACK = "Sorry, I didn't catch that. Try again?"
# A terminal event so the speech buffer can discard an interrupted model phrase.
FALLBACK_REPLY = Say(_FALLBACK)

_DIGITS = r"(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)"
_NUMBER_WORD = (
    r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|million|billion|trillion|half|quarter)"
)
_AMOUNT = rf"(?:{_DIGITS}|\b{_NUMBER_WORD}(?:[ -]+(?:and )?{_NUMBER_WORD})*\b)"
_UNIT = r"(?:dollars?|cents?|bucks?|USD)\b"
_PRICES = re.compile(
    rf"(?:[$£€]|\bUSD)\s*[+-]?\s*{_AMOUNT}"
    rf"|(?:{_AMOUNT}|\ba)[ -]*(?:{_UNIT}|¢)(?:\s+and\s+{_AMOUNT}(?:\s*cents?\b)?)?"
    r"|(?<!\w)\d*\.\d+",
    re.IGNORECASE,
)
_PRICE_CONTEXT = re.compile(
    rf"[$£€¢]|\b(?:{_UNIT}|(?:sub)?totals?|pric(?:es?|ed|ing)|cost(?:s|ing)?|"
    r"bought|buy(?:s|ing)?|purchas(?:e[ds]?|ing)|paid|pay(?:s|ing)?|"
    r"charg(?:e[ds]?|ing)|fees?|tips?)\b"
    rf"|\b(?:it|that)(?:['’]s| is|(?:['’]ll| will| would) be)\s+{_AMOUNT}\s+for\b",
    re.IGNORECASE,
)
_BARE_AMOUNT = re.compile(_AMOUNT, re.I)
_SENTENCE_BREAK = re.compile(r"""(?:(?<=[.!?])|(?<=[.!?]["'”’]))\s+""")
_RELAY_ONLY = re.compile(
    r"\b(?:carts?|ordered|check[ -]?out|(?:hold|press)\b[^.!?]*?\b(?:order|confirm)|"
    r"(?:placed?|placing|confirm(?:ed)?|submit(?:ted)?)\s+(?:(?:the|your|my|an?)\s+)?order|"
    r"orders?\b[^.!?]*?\b(?:placed|confirmed|submitted|(?:went|gone)\s+through))\b",
    re.IGNORECASE,
)


def redact_money(text: str) -> str:
    masked = _PRICES.sub("[amount]", text)
    # Hide unmarked amounts such as "the total comes to twelve" in chat history.
    return "".join(
        _BARE_AMOUNT.sub("[amount]", part) if "[amount]" in part or _PRICE_CONTEXT.search(part) else part
        for part in re.split(r"(?<=[.!?;|\n])(?!\d)", masked)
    )


def money_safe(text: str) -> bool:
    return not (_PRICE_CONTEXT.search(text) or _PRICES.search(text) or _RELAY_ONLY.search(text))


def redact_relay_prose(text: str, *, keep_status_fields: bool = False) -> str:
    return " ".join(
        sentence for sentence in _SENTENCE_BREAK.split(text.strip())
        if (keep_status_fields and re.match(r"(?:mood|store|items|eta)[:=]", sentence, re.I))
        or not (_BARE_AMOUNT.search(sentence) or _PRICE_CONTEXT.search(sentence))
    )


class FrontAgent:
    def __init__(self, client: AsyncOpenAI, model: str):
        self._client = client
        self._model = model
        self._history: deque[list[dict[str, str]]] = deque(maxlen=8)

    def note_doordash(self, text: str) -> None:
        if safe := redact_relay_prose(text):
            self._history.append([{"role": "assistant", "content": f"[DoorDash said: {safe}]"}])

    async def turn(self, user_text: str, doordash: str) -> AsyncIterator[Say | AskDevin]:
        turn = [{"role": "user", "content": redact_money(user_text)}]
        fields, marker, prose = doordash.partition(" | last=")
        if marker:
            status = fields + marker + redact_relay_prose(prose)
        else:
            status = redact_relay_prose(doordash, keep_status_fields=True)
        messages = [
            {"role": "system", "content": _PROMPT},
            *(message for previous in self._history for message in previous),
            {"role": "user", "content": f"[DoorDash status: {status}]"},
            *turn,
        ]
        self._history.append(turn)
        spoken = []
        # Close outside the recovery block. A caller closing this generator can
        # handle a cleanup error, but can no longer receive a yielded fallback.
        async with aclosing(self._stream(messages, user_text)) as events:
            try:
                async for event in events:
                    if isinstance(event, AskDevin):
                        turn.append({"role": "assistant", "content": "[Asked DoorDash]"})
                        yield event
                        return
                    spoken.append(event.text)
                    yield event
            except Exception as exc:
                log.warning("Front agent failed (%s)", type(exc).__name__)
                turn.append({"role": "assistant", "content": _FALLBACK})
                yield FALLBACK_REPLY
                return
        if spoken:
            turn.append({"role": "assistant", "content": redact_money("".join(spoken))})

    async def _stream(
        self, messages: list[dict[str, str]], user_text: str,
    ) -> AsyncGenerator[Say | AskDevin, None]:
        stream = await self._client.chat.completions.create(
            model=self._model, messages=messages, tools=[_TOOL], stream=True,
        )
        tool_name = ""
        try:
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                for call in delta.tool_calls or ():
                    if call.function:
                        tool_name += call.function.name or ""
                if tool_name == "ask_devindash":
                    break
                if delta.content and not tool_name:
                    yield Say(delta.content)
        finally:
            close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
            if close:
                await close()
        if tool_name == "ask_devindash":
            # The tool selects the route. Never forward a model-written version of the request.
            yield AskDevin(user_text)
