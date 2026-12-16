"""Your pull requests on the idle screens (Queue and The dam), read from GitHub with the gh tool signed in on this Mac.

Read-only, every five minutes: one `gh api graphql` query made only of searches (never a mutation) and one GET of
`gh api notifications` for mentions. Nothing is written to GitHub. A failed read keeps the last view and marks it stale.
The parsing and the screen text are plain functions, tested with recorded answers.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone

from idle_views import LINE, ROW, first_fit, fit, named

log = logging.getLogger("beaver.watch")

REFRESH_SECONDS = 300.0
TIMEOUT_SECONDS = 20.0
QUIET_DAYS = 14     # a PR not updated for this long leaves the queue, unless its CI failed
MENTION_DAYS = 7
QUEUE_ROWS = 3
RANK = {"fail": 0, "you": 1, "ready": 2, "run": 3, "wait": 4}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Searches only. Your open PRs, open PRs asking for your review, yours merged this week, and your latest merges.
QUERY = """query($mine: String!, $review: String!, $merged: String!, $latest: String!) {
  mine: search(query: $mine, type: ISSUE, first: 30) {
    issueCount
    nodes { ... on PullRequest { number title isDraft reviewDecision mergeable updatedAt
      repository { name }
      commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } } }
  }
  review: search(query: $review, type: ISSUE, first: 20) {
    issueCount
    nodes { ... on PullRequest { number title isDraft updatedAt repository { name }
      commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } } }
  }
  merged: search(query: $merged, type: ISSUE, first: 50) {
    issueCount
    nodes { ... on PullRequest { number title mergedAt repository { name } } }
  }
  latest: search(query: $latest, type: ISSUE, first: 10) {
    nodes { ... on PullRequest { number title mergedAt repository { name } } }
  }
}"""
NOTIFICATIONS = "notifications?participating=true"


def week_start(now: float) -> float:
    """Monday 00:00 local time of the week `now` is in."""
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday - t.tm_wday, 0, 0, 0, 0, 0, -1))


def searches(since: float) -> dict[str, str]:
    """The search strings for QUERY; `since` is when this week started."""
    week = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    return {
        "mine": "is:pr is:open author:@me archived:false sort:updated-desc",
        "review": "is:pr is:open review-requested:@me archived:false sort:updated-desc",
        "merged": f"is:pr is:merged author:@me merged:>={week} sort:updated-desc",
        "latest": "is:pr is:merged author:@me sort:updated-desc",
    }


def gh_args(since: float) -> list[list[str]]:
    """The two gh calls a refresh makes: the search query, then the notifications (a GET)."""
    query = ["api", "graphql", "-f", f"query={QUERY}"]
    for name, text in searches(since).items():
        query += ["-f", f"{name}={text}"]
    return [query, ["api", "--method", "GET", NOTIFICATIONS]]


def _epoch(stamp: object) -> float | None:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _nodes(block: object) -> list:
    nodes = block.get("nodes") if isinstance(block, dict) else None
    return [n for n in nodes if isinstance(n, dict) and isinstance(n.get("number"), int)] if isinstance(nodes, list) else []


def _repo(node: dict) -> str:
    repo = node.get("repository")
    return str(repo.get("name") or "") if isinstance(repo, dict) else ""


def _ci(node: dict) -> str | None:
    """The last commit's combined check state: SUCCESS, FAILURE, ERROR, PENDING, EXPECTED, or None."""
    try:
        return node["commits"]["nodes"][-1]["commit"]["statusCheckRollup"]["state"]
    except (KeyError, IndexError, TypeError):
        return None


def _open_pr(node: dict, mine: bool) -> dict:
    return {"repo": _repo(node), "number": node["number"], "title": str(node.get("title") or ""),
            "draft": node.get("isDraft") is True, "updated": _epoch(node.get("updatedAt")), "ci": _ci(node),
            "decision": node.get("reviewDecision"), "mergeable": node.get("mergeable"), "mine": mine}


def _merged(node: dict) -> dict | None:
    at = _epoch(node.get("mergedAt"))
    return {"repo": _repo(node), "number": node["number"], "title": str(node.get("title") or ""), "at": at} if at else None


def parse_search(answer: object, since: float) -> dict:
    """What the screens use from a QUERY answer. ValueError when the answer is not one."""
    try:
        data = answer["data"]
        blocks = {name: data[name] for name in ("mine", "review", "merged", "latest")}
    except (KeyError, TypeError) as exc:
        raise ValueError("not a search answer") from exc
    open_prs = [_open_pr(n, True) for n in _nodes(blocks["mine"])]
    review = [_open_pr(n, False) for n in _nodes(blocks["review"])]
    merged = [m for m in map(_merged, _nodes(blocks["merged"]) + _nodes(blocks["latest"])) if m]
    this_week = {(m["repo"], m["number"]): m for m in merged if m["at"] >= since}

    def count(block: dict, shown: int) -> int:
        return block["issueCount"] if isinstance(block.get("issueCount"), int) else shown

    return {
        "open": open_prs, "open_count": count(blocks["mine"], len(open_prs)),
        "review": review, "review_count": count(blocks["review"], len(review)),
        "merged": sorted(this_week.values(), key=lambda m: -m["at"]),
        "latest": max(merged, key=lambda m: m["at"], default=None),
    }


def parse_mentions(answer: object, now: float) -> list[dict]:
    """Notifications where you were mentioned in the last MENTION_DAYS, newest first."""
    out = []
    for n in answer if isinstance(answer, list) else []:
        if not isinstance(n, dict) or n.get("reason") != "mention":
            continue
        at = _epoch(n.get("updated_at"))
        if at is None or now - at > MENTION_DAYS * 86400:
            continue
        subject = n.get("subject") if isinstance(n.get("subject"), dict) else {}
        last = str(subject.get("url") or "").rstrip("/").rsplit("/", 1)[-1]
        out.append({"repo": _repo(n), "number": int(last) if last.isdigit() else None,
                    "title": str(subject.get("title") or ""), "at": at})
    return sorted(out, key=lambda m: -m["at"])


def classify(pr: dict) -> tuple[str, str]:
    """(icon, reason) for one open PR: fail, you, ready, run or wait."""
    if not pr["mine"]:
        return "you", "review requested"
    if pr["ci"] in ("FAILURE", "ERROR"):
        return "fail", "CI failed"
    if pr["decision"] == "CHANGES_REQUESTED":
        return "you", "changes requested"
    if pr["ci"] in ("PENDING", "EXPECTED"):
        return "run", "CI running"
    if pr["decision"] == "APPROVED" and pr["mergeable"] == "MERGEABLE":
        return "ready", "approved, ready"
    if pr["mergeable"] == "CONFLICTING":
        return "wait", "has conflicts"
    return "wait", "waiting for review"


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h ago" if s < 86400 else f"{s // 86400}d ago"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def queue_view(prs: dict, now: float) -> dict:
    """Up to three PRs waiting on people: failed CI, then yours to answer, ready, running, waiting; newest first."""
    ranked, seen = [], set()
    for pr in prs["open"] + prs["review"]:
        key = (pr["repo"], pr["number"])
        if key in seen or pr["draft"]:
            continue
        seen.add(key)
        icon, reason = classify(pr)
        updated = pr["updated"]
        if icon != "fail" and (updated is None or now - updated > QUIET_DAYS * 86400):
            continue
        ranked.append(((RANK[icon], -(updated or 0)), {
            "icon": icon, "title": fit(pr["title"], ROW, dots=True),
            "where": named("", pr["repo"], f" #{pr['number']} - {reason}", ROW),
            "age": max(0, int(now - updated)) if updated else 0,
        }))
    ranked.sort(key=lambda r: r[0])
    return {
        "title": "Waiting on people", "sub": "Your pull requests, outside the agents",
        "rows": [row for _, row in ranked[:QUEUE_ROWS]], "empty": "Nothing on GitHub needs you.",
        "footer": f"{_plural(prs['open_count'], 'open PR')} - {prs['review_count']} to review",
    }


def dam_view(prs: dict, mentions: list[dict], now: float) -> dict:
    """One log per PR of yours merged since Monday; the latest merge (or mention) on the bottom line."""
    since = week_start(now)
    merged = [m for m in prs["merged"] if m["at"] >= since]
    recent = [m for m in mentions if now - m["at"] <= MENTION_DAYS * 86400]
    if merged:
        m = merged[0]
        ticker = named(f"PR #{m['number']} merged - ", m["repo"], f" - {ago(now - m['at'])}", LINE)
    elif recent:
        m = recent[0]
        ticker = named("You were mentioned in ", m["repo"],
                       (f" #{m['number']}" if m["number"] else "") + f" - {ago(now - m['at'])}", LINE)
    else:
        ticker = ""
    latest = prs.get("latest")
    if latest:
        t = time.localtime(latest["at"])
        last = f"{latest['repo']} #{latest['number']}, {MONTHS[t.tm_mon - 1]} {t.tm_mday}."
        empty = first_fit(LINE, f"No logs yet this week. Last merge: {last}", f"No logs yet. Last merge: {last}")
    else:
        empty = "No logs yet this week."
    return {"title": "This week's dam", "sub": f"{_plural(len(merged), 'PR')} merged this week", "logs": len(merged),
            "ticker": ticker, "empty": empty}


class GitHubWatch:
    def __init__(self, gh: str | None = shutil.which("gh"), clock: Callable[[], float] = time.time,
                 runner: Callable[[list[str]], str] | None = None):
        """`runner(args)` runs `gh <args>` and returns its output (tests pass a fake; nothing else runs gh)."""
        self._gh = gh
        self._clock = clock
        self._runner = runner or self._run
        self._prs: dict | None = None        # the last good read of the searches
        self._mentions: list[dict] = []
        self.stale = False

    def _run(self, args: list[str]) -> str:
        done = subprocess.run([self._gh, *args], capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
                              stdin=subprocess.DEVNULL, check=True)
        return done.stdout

    def refresh(self) -> bool:
        """Read GitHub once (blocking: run it in a thread). False on any failure, which keeps the last view, stale."""
        if self._gh is None:
            return False
        now = self._clock()
        query, notifications = gh_args(week_start(now))
        try:
            prs = parse_search(json.loads(self._runner(query)), week_start(now))
        except Exception as exc:  # signed out, offline, a timeout, an answer with errors
            log.warning("GitHub: could not read pull requests (%s); keeping the last view", type(exc).__name__)
            self.stale = True
            return False
        try:
            mentions = parse_mentions(json.loads(self._runner(notifications)), now)
        except Exception as exc:
            log.warning("GitHub: could not read notifications (%s); keeping the last mentions", type(exc).__name__)
            self._prs, self.stale = prs, True
            return False
        self._prs, self._mentions, self.stale = prs, mentions, False
        return True

    def view(self) -> dict | None:
        """{"queue": {...}, "dam": {...}, "stale": bool} for the idle screens, or None before any good read."""
        if self._gh is None or self._prs is None:
            return None
        now = self._clock()
        return {"queue": queue_view(self._prs, now), "dam": dam_view(self._prs, self._mentions, now), "stale": self.stale}

    async def run(self, on_change: Callable[[], Awaitable[None]]) -> None:
        """Read now and every five minutes, in a thread; on_change() when what was read changed."""
        if self._gh is None:
            return
        while True:
            before = (self._prs, self._mentions, self.stale)
            with suppress(Exception):
                await asyncio.to_thread(self.refresh)
            if (self._prs, self._mentions, self.stale) != before:
                with suppress(Exception):
                    await on_change()
            await asyncio.sleep(REFRESH_SECONDS)
