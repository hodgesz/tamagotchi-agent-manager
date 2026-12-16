"""Where an utterance goes: DevinDash (ordering food or drinks) or the agents (everything else).

A small model decides, because keywords cannot tell "get me some pad thai" (food) from "the burger menu on mobile is
broken, investigate" (code). Two fixed rules come first, and any failure routes to the agents: a misrouted coding
request costs nothing, a misrouted one in DevinDash's live mode would message the DevinDash Bot.
"""
from __future__ import annotations

import json
import logging
import re

from easy_yes import redact

log = logging.getLogger("beaver.router")

MODEL = "gpt-4.1-mini"  # the model the DevinDash front agent routes with in the repo
_TASK = re.compile(r"^\W*(new task|start (a )?(new )?(task|session)|dispatch)\b", re.I)
_PROMPT = (
    "You route what a developer says to a desk device. Answer JSON {\"route\": \"food\"} only when they want food or "
    "drinks ordered, delivered or found for them to eat or drink now (a meal, a dish, a snack, coffee, boba), "
    "including 'order my usual'. Everything else is {\"route\": \"agents\"}: answers to coding agents (yes, no, go "
    "ahead, option A), coding tasks, questions about code or services, and anything about software that happens to "
    "mention food words (a pizza field, a burger menu, a DoorDash webhook, a food delivery PR, sorting or ordering "
    "results, delivering a report). When unsure, answer agents."
)


class Router:
    def __init__(self, client=None, model: str = MODEL):
        self._client = client
        self._model = model

    async def route(self, text: str, *, approval_pending: bool = False, waiting: str = "") -> str:
        """'food' or 'agents'. `waiting` is the question an agent is waiting on, if any, as context."""
        if approval_pending or _TASK.match(text) or not text.strip() or self._client is None:
            return "agents"
        context = f"An agent is waiting on this question: {redact(waiting)!r}\n" if waiting else ""
        try:
            r = await self._client.chat.completions.create(
                model=self._model, temperature=0, max_tokens=12, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": _PROMPT}, {"role": "user", "content": f"{context}They said: {text!r}"}],
            )
            route = json.loads(r.choices[0].message.content).get("route")
        except Exception as exc:
            log.warning("Routing failed (%s): the agents take it", type(exc).__name__)
            return "agents"
        return "food" if route == "food" else "agents"
