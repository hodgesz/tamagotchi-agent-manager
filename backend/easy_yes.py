"""Easy yes: which agent questions the beaver may answer "Yes." with a press and hold.

Two gates, and a question must pass both. First a fixed filter: one short yes/no question, in English, with no
deny word anywhere in the agent's last message (push, deploy, delete, send, Stripe, secret and the rest). Then a
small model sorts the question into a short list of local, undoable actions. Every other outcome is "not easy":
a refusal, another category, low confidence, a slow answer, any error. Such a question keeps today's path,
"Open it on your Mac."
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass

from watch_sources import EYES

log = logging.getLogger("beaver.easy_yes")

MODEL = "gpt-4.1-mini"
MAX_QUESTION_CHARS = 200
CONTEXT_CHARS = 600  # how much of the end of the message the model sees
MIN_CONFIDENCE = 0.8
CATEGORIES = (
    "proceed_with_plan",
    "run_tests",
    "local_commit_non_main",
    "create_local_branch",
    "apply_shown_edit",
    "write_file_in_session_folder",
    "show_file_or_diff",
)
DENY_WORDS = (
    "push", "merge", "deploy", "release", "publish",
    "delete", "remove", "rm", "drop", "truncate",
    "reset", "force", "rebase", "revert",
    "migrate", "migration", "alembic",
    "prod", "production", "Render",
    "Stripe", "charge", "payment", "refund", "invoice",
    "send", "email", "message", "Slack", "post", "blast", "schedule", "Beehiiv",
    "Eventbrite", "invite", "approve", "decline",
    "secret", "token", "key", ".env", "credential",
    "sudo", "install", "close PR",
)


def _deny_pattern(word: str) -> str:
    """A deny word as a whole word. Lowercase words also match their usual endings, to fail closed: pushed,
    pushing, deployment, merging, deletion, removal, dropped. Names (Render, Stripe) match as written."""
    if word == ".env":
        return r"\.env"
    if word == "close PR":
        return r"\bclos(?:e[sd]?|ing)\s+(?:the\s+|this\s+|that\s+)?PRs?\b"
    if word[0].isupper():
        return rf"\b{word}\b"
    if word.endswith("e"):
        return rf"\b{word[:-1]}(?:e[sdr]?|ers|ing|ions?|ations?|al|ements?)\b"
    return rf"\b{word}(?:{word[-1]}?(?:e[sdr]s?|ing)|s|ments?|ations?)?\b"


_DENY = re.compile("|".join(_deny_pattern(w) for w in DENY_WORDS), re.I)
_OPEN_WORDS = re.compile(r"\b(?:which|what|how|where|who|when)\b", re.I)
_OR = re.compile(r"\bor\b", re.I)
_CHOICES = re.compile(
    r"\b(?:options?|choices?|approach(?:es)?|variants?)\s+(?:#?\d+|[a-d])\b"  # option 2, approach B
    r"|\(\s*(?:\d+|[a-d])\s*\)"  # (2), (b)
    r"|\bwith\s+#?\d+\s*\?",  # go with 1?
    re.I,
)
_QUESTION_MARK = re.compile(r"\?(?=[\s)\"'*_`”’]|$)")  # a "?" that ends a sentence, not one inside a URL
_CODE = re.compile(r"```.*?```", re.S)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_KEY_LIKE = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|github_pat|xox[abprs]|whsec)[-_][\w-]{8,}"  # known key prefixes
    r"|\bAKIA[0-9A-Z]{16}\b"  # AWS access key id
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+"  # a JWT
    r"|\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}"  # any long run of letters and digits
)
_PROMPT = (
    "A coding agent ended its turn with a yes/no question. Decide if a developer can answer 'Yes.' from a desk "
    "device with one press, without reading the screen. That is easy only when the yes does one of these local, "
    "undoable things:\n"
    "- proceed_with_plan: go ahead with the plan the agent just described\n"
    "- run_tests: run tests or a linter locally\n"
    "- local_commit_non_main: make a local git commit on a branch that is not main or master\n"
    "- create_local_branch: create a local git branch\n"
    "- apply_shown_edit: apply the edit the agent just showed\n"
    "- write_file_in_session_folder: write a file inside the session's own folder\n"
    "- show_file_or_diff: show a file or a diff\n"
    "Anything else is category other and easy false: anything that leaves this machine, touches main, spends "
    "money, changes data, deletes, needs a choice between options, or is not in English. confidence is how sure "
    "you are, from 0 to 1. When unsure, easy is false."
)
_ANSWER_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "easy_yes",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "easy": {"type": "boolean"},
                "category": {"type": "string", "enum": [*CATEGORIES, "other"]},
                "confidence": {"type": "number"},
            },
            "required": ["easy", "category", "confidence"],
            "additionalProperties": False,
        },
    },
}


@dataclass
class Verdict:
    """The answer for one question: easy or not, the model's category and confidence, and why."""

    easy: bool
    category: str
    confidence: float
    reason: str


def candidate(question: str, message: str) -> tuple[bool, str]:
    """Whether a question may go to the model at all, and why not when it may not.

    It must be one short yes/no question in English, and the whole message must be free of deny words.
    `question` is what question_in() found; `message` is the agent's whole last message.
    """
    text = message or question
    if question == EYES:
        return False, "too long"
    if not question or not question.rstrip(" )\"'”’").endswith("?"):
        return False, "no question"
    if message and not re.sub(r"[*_`#>]+", "", message).rstrip(" )\"'”’\n").endswith("?"):
        return False, "more follows the question"  # "May I apply it? I can also run the tests first." is no plain yes
    if len(question) > MAX_QUESTION_CHARS:
        return False, "too long"
    if len(_QUESTION_MARK.findall(_CODE.sub(" ", text))) > 1:
        return False, "more than one question"
    if _OR.search(question) or _CHOICES.search(question):
        return False, "asks for a choice"
    if _OPEN_WORDS.search(question):
        return False, "not a yes/no question"
    if any(ch.isalpha() and not ch.isascii() for ch in question):
        return False, "not in English"
    hit = _DENY.search(f"{question}\n{text}")
    if hit:
        return False, f'mentions "{hit.group(0).lower()}"'
    return True, ""


def redact(text: str) -> str:
    """The text with email addresses and key-like strings blanked out, before it leaves this Mac."""
    return _KEY_LIKE.sub("[key]", _EMAIL.sub("[email]", text))


def _read_answer(content: object) -> Verdict:
    """The model's JSON answer, checked strictly: any other shape is not easy."""
    try:
        answer = json.loads(content) if isinstance(content, str) else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or set(answer) != {"easy", "category", "confidence"}:
        return Verdict(False, "", 0.0, "the model's answer had the wrong shape")
    easy, category, confidence = answer["easy"], answer["category"], answer["confidence"]
    if not isinstance(easy, bool) or not isinstance(category, str) or isinstance(confidence, bool) \
            or not isinstance(confidence, (int, float)):
        return Verdict(False, "", 0.0, "the model's answer had the wrong shape")
    confidence = float(confidence)
    if not easy:
        return Verdict(False, category, confidence, "the model said not easy")
    if category not in CATEGORIES:
        return Verdict(False, category, confidence, f"{category} is not an easy category")
    if not MIN_CONFIDENCE <= confidence <= 1:
        return Verdict(False, category, confidence, f"confidence {confidence:.2f} is not between {MIN_CONFIDENCE} and 1")
    return Verdict(True, category, confidence, "easy")


async def classify(question: str, message: str, client, *, model: str = MODEL, timeout: float = 2.0) -> Verdict:
    """Whether the beaver may offer a yes to this question. Fails closed: any doubt or error means not easy.

    The model sees only the question and the last 600 characters of the message, with emails and keys removed.
    """
    ok, why = candidate(question, message)
    if not ok:
        return Verdict(False, "", 0.0, why)
    if client is None:
        return Verdict(False, "", 0.0, "no model")
    tail = redact(message or question)[-CONTEXT_CHARS:]
    said = f"The agent asks: {redact(question)}\n\nThe end of its message:\n{tail}"
    try:
        r = await asyncio.wait_for(client.chat.completions.create(
            model=model, temperature=0, max_tokens=40, response_format=_ANSWER_FORMAT,
            messages=[{"role": "system", "content": _PROMPT}, {"role": "user", "content": said}],
        ), timeout)
        content = r.choices[0].message.content
    except TimeoutError:
        return Verdict(False, "", 0.0, "the model was too slow")
    except Exception as exc:
        log.warning("Easy-yes check failed (%s): not easy", type(exc).__name__)
        return Verdict(False, "", 0.0, f"the model failed ({type(exc).__name__})")
    return _read_answer(content)


def log_line(question: str, verdict: Verdict, *, shown: bool, held: bool, sent: str, head: str,
             at: float | None = None) -> dict:
    """One line for run/easy_yes.jsonl: the question, the verdict, the card, the hold, what was sent, and the repo
    HEAD at the moment of the yes, so the Mac page can show how to undo it."""
    return {
        "ts": round(time.time() if at is None else at, 3),
        "question": question,
        "easy": verdict.easy,
        "category": verdict.category,
        "confidence": verdict.confidence,
        "reason": verdict.reason,
        "shown": shown,
        "held": held,
        "sent": sent,
        "head": head,
    }
