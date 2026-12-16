"""Summarize DevinDash replies for speech and verify stated cart totals."""

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import TypeAdapter

if TYPE_CHECKING:
    from config import Config
    from openai import AsyncOpenAI

log = logging.getLogger("beaver.llm")


@dataclass
class Item:
    name: str
    quantity: int


@dataclass
class Summary:
    spoken: str
    kind: Literal["question", "cart", "placed", "discarded", "status", "error"]
    total: Decimal | None
    total_text: str | None
    items: list[Item]
    eta: str | None
    store: str | None = None

    @property
    def items_count(self) -> int:
        return sum(item.quantity for item in self.items)


class SummaryFailure(Summary):
    """Fallback when the summarizer cannot produce a valid summary."""


class Summarizer(Protocol):
    async def summarize(self, devin_text: str) -> Summary: ...


_SUMMARY = TypeAdapter(Summary)
_PROMPT = (
    "Summarize DevinDash for a voice device. Return JSON with spoken (at most two short "
    "sentences), kind (question, cart, placed, discarded, status, or error), total (decimal string "
    "or null), total_text (string or null), items (list of name and integer quantity), "
    "eta (a short delivery estimate such as 30–40 min, or null), and store (the restaurant "
    "name or null). Extract short display-ready item names and their quantities, the restaurant, "
    "and the ETA as stated. "
    "The text contains the current turn in chronological order. Classify the latest update "
    "using earlier paragraphs as context, including when cart details and its final total are split. "
    "An acknowledgement or progress note is status. A cart presentation is cart. "
    "Use placed only for confirmed order placement, discarded only when Devin explicitly "
    "reports that the cart has already been discarded or emptied, and error only for an "
    "explicit failure. A promise to discard is status. "
    "Use the stated final total including tip, and copy total_text verbatim including "
    "the dollar sign. Use null for missing values "
    "and an empty list when there are no items."
)


_SENTENCE_BREAK = re.compile(r"""(?:(?<=[.!?])|(?<=[.!?]["'’”)]))\s+""")
_ABBREVIATION = re.compile(r"\b(?:dr|st|mr|mrs|ms|prof|mt|jr|sr|(?:[a-z]\.)+[a-z])\.$", re.I)


def _trim_spoken(text: str) -> str:
    sentences = []
    for part in _SENTENCE_BREAK.split(text.strip()):
        if sentences and _ABBREVIATION.search(sentences[-1]):
            sentences[-1] += " " + part
        else:
            sentences.append(part)
    kept = sentences[:2]
    if not any("?" in sentence for sentence in kept):
        for sentence in reversed(sentences[2:]):
            if "?" in sentence:
                kept[-1] = sentence
                break
    return " ".join(kept)


def _unsupported_reasoning(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) not in (None, 400, 422):
        return False
    param = getattr(exc, "param", None)
    if param is not None and param != "reasoning_effort":
        return False
    if param and getattr(exc, "code", None) in ("unsupported_parameter", "unsupported_value"):
        return True
    message = str(exc).lower()
    return ("reasoning_effort" in message or "reasoning parameter" in message) and any(
        phrase in message for phrase in ("unsupported", "not supported", "does not support", "unknown parameter")
    )


class OpenAISummarizer:
    def __init__(self, api_key: str, model: str, *, client: "AsyncOpenAI | None" = None):
        from openai import AsyncOpenAI

        if client is None:
            client = AsyncOpenAI(api_key=api_key, max_retries=0)
        elif isinstance(client, AsyncOpenAI):
            client = client.with_options(max_retries=0)
        self._client = client
        self._model = model
        self._use_reasoning_effort = True

    async def summarize(self, devin_text: str) -> Summary:
        kwargs = dict(
            model=self._model,
            messages=[
                {"role": "system", "content": _PROMPT},
                {"role": "user", "content": devin_text},
            ],
            response_format={"type": "json_object"},
            max_completion_tokens=500,
        )
        if self._use_reasoning_effort:
            kwargs["reasoning_effort"] = "none"
        for attempt in (1, 2):
            try:
                response = await self._client.chat.completions.create(**kwargs)
            except Exception as exc:
                log.warning("Devin summary request failed (%s, attempt %d)", type(exc).__name__, attempt)
                if "reasoning_effort" in kwargs and _unsupported_reasoning(exc):
                    self._use_reasoning_effort = False
                    del kwargs["reasoning_effort"]
                    continue
                break
            try:
                content = response.choices[0].message.content
                summary = _SUMMARY.validate_json(content, strict=True, extra="forbid")
                summary.spoken = _trim_spoken(summary.spoken)
                if not summary.spoken:
                    raise ValueError("Expected a spoken sentence")
                return summary
            except (AttributeError, IndexError, TypeError, ValueError) as exc:
                log.warning("Devin summary failed (%s, attempt %d)", type(exc).__name__, attempt)
        return SummaryFailure("I didn't catch Devin's reply.", "status", None, None, [], None)


def build_summarizer(cfg: "Config") -> Summarizer:
    if not cfg.openai_api_key:
        raise ValueError("OPENAI_API_KEY is required to summarize Devin's replies.")
    return OpenAISummarizer(cfg.openai_api_key, cfg.llm_model)


_FINAL_TOTAL = re.compile(r"^FINAL TOTAL: \$([0-9]+\.[0-9]{2})[^\S\n]*$", re.MULTILINE)
_DOLLAR_AMOUNT = re.compile(r"\$\s*[+-]?(?:\d|\.\d)")


def contains_dollar_amount(text: str) -> bool:
    return _DOLLAR_AMOUNT.search(text) is not None


def stated_final_total(text: str) -> Decimal | None:
    matches = list(_FINAL_TOTAL.finditer(text))
    if not matches:
        return None
    latest = matches[-1]
    if _DOLLAR_AMOUNT.search(text, latest.end()):
        return None
    return Decimal(latest[1])


def verified_total(devin_text: str, summary: Summary) -> Decimal | None:
    if summary.kind != "cart" or summary.total is None or not summary.total.is_finite():
        return None

    amount = stated_final_total(devin_text)
    return amount if amount == summary.total else None
