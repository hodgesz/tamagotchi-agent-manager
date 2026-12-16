"""Queue and The dam from GitHub (github_watch.py), with recorded answers: no network, no gh."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from datetime import datetime, timezone

import github_watch
from github_watch import (GitHubWatch, ago, classify, dam_view, gh_args, parse_mentions, parse_search, queue_view,
                          week_start)

# Wednesday Dec 2 2026, 3 PM local: the week started Monday Nov 30 at midnight.
NOW = time.mktime((2026, 12, 2, 15, 0, 0, 0, 0, -1))
MONDAY = time.mktime((2026, 11, 30, 0, 0, 0, 0, 0, -1))
DAY = 86400


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(number, title, repo, *, updated, ci="SUCCESS", decision=None, mergeable="MERGEABLE", draft=False):
    return {"number": number, "title": title, "isDraft": draft, "reviewDecision": decision, "mergeable": mergeable,
            "updatedAt": iso(updated), "repository": {"name": repo},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": ci} if ci else None}}]}}


def merged(number, title, repo, at):
    return {"number": number, "title": title, "mergedAt": iso(at), "repository": {"name": repo}}


def answer(now=NOW, *, merges=True):
    mine = [
        pr(431, "Fix the login redirect", "webapp", updated=now - 720, ci="FAILURE"),
        pr(12, "An old PR whose CI broke", "webapp", updated=now - 30 * DAY, ci="ERROR"),     # old, but CI failed
        pr(57, "Speed up the event list", "search-api", updated=now - 3600, decision="APPROVED"),
        pr(60, "A draft idea", "search-api", updated=now - 60, draft=True),                       # drafts never show
        pr(61, "Waiting on Alice", "admin", updated=now - 7200),
        pr(62, "Forgotten", "admin", updated=now - 20 * DAY),                                 # quiet for 20 days
        pr(63, "Tests still running", "admin", updated=now - 60, ci="PENDING", decision="APPROVED"),
        pr(64, "Rename the column", "admin", updated=now - 5000, decision="CHANGES_REQUESTED"),
        pr(65, "Approved but behind", "admin", updated=now - 9000, decision="APPROVED", mergeable="CONFLICTING"),
        {"__typename": "Issue"},                                                                  # not a PR: ignored
    ]
    review = [pr(88, "Dedupe the organizers", "crawler-api", updated=now - 1800, ci="FAILURE", decision="REVIEW_REQUIRED")]
    this_week = [merged(6, "Idle screens", "busy-beaver", now - 7200), merged(5, "Old one", "busy-beaver", MONDAY - 3600)]
    latest = [merged(743, "Awards vote", "admin", time.mktime((2026, 11, 18, 10, 0, 0, 0, 0, -1)))]
    return {"data": {
        "mine": {"issueCount": 12, "nodes": mine},
        "review": {"issueCount": 1, "nodes": review},
        "merged": {"issueCount": 2, "nodes": this_week if merges else []},
        "latest": {"nodes": (this_week if merges else []) + latest},
    }}


NOTES = [
    {"reason": "mention", "updated_at": iso(NOW - 2 * DAY), "repository": {"name": "webapp"},
     "subject": {"title": "Fix the login redirect", "url": "https://api.github.com/repos/acme/webapp/pulls/431",
                 "type": "PullRequest"}},
    {"reason": "review_requested", "updated_at": iso(NOW - 600), "repository": {"name": "crawler-api"},
     "subject": {"title": "Dedupe", "url": "https://api.github.com/repos/x/crawler-api/pulls/88"}},
    {"reason": "mention", "updated_at": iso(NOW - 10 * DAY), "repository": {"name": "old"}, "subject": {}},
]


def test_the_week_starts_monday_at_local_midnight_and_the_search_asks_from_then():
    assert week_start(NOW) == MONDAY and week_start(MONDAY) == MONDAY and week_start(MONDAY - 1) == MONDAY - 7 * DAY
    query, notes = gh_args(MONDAY)
    assert query[:2] == ["api", "graphql"] and "mutation" not in " ".join(query).lower()
    since = datetime.fromtimestamp(MONDAY, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    assert f"merged=is:pr is:merged author:@me merged:>={since} sort:updated-desc" in query
    assert "mine=is:pr is:open author:@me archived:false sort:updated-desc" in query
    assert "review=is:pr is:open review-requested:@me archived:false sort:updated-desc" in query
    assert notes == ["api", "--method", "GET", "notifications?participating=true"]


def test_each_pr_gets_one_icon_and_reason():
    prs = {p["number"]: p for p in parse_search(answer(), MONDAY)["open"]}
    review = parse_search(answer(), MONDAY)["review"][0]
    assert classify(prs[431]) == ("fail", "CI failed")
    assert classify(prs[12]) == ("fail", "CI failed")
    assert classify(prs[57]) == ("ready", "approved, ready")
    assert classify(prs[61]) == ("wait", "waiting for review")
    assert classify(prs[63]) == ("run", "CI running")  # approved, but its checks are still going
    assert classify(prs[64]) == ("you", "changes requested")
    assert classify(prs[65]) == ("wait", "has conflicts")
    assert classify(review) == ("you", "review requested")  # someone else's CI is not yours to fix


def test_queue_orders_fail_you_ready_run_wait_then_newest_and_skips_drafts_and_quiet_prs(monkeypatch):
    prs = parse_search(answer(), MONDAY)
    monkeypatch.setattr(github_watch, "QUEUE_ROWS", 20)
    rows = queue_view(prs, NOW)["rows"]
    assert [(r["icon"], r["where"]) for r in rows] == [
        ("fail", "webapp #431 - CI failed"), ("fail", "webapp #12 - CI failed"),
        ("you", "crawler-api #88 - review requested"), ("you", "admin #64 - changes requested"),
        ("ready", "search-api #57 - approved, ready"), ("run", "admin #63 - CI running"),
        ("wait", "admin #61 - waiting for review"), ("wait", "admin #65 - has conflicts")]
    assert rows[0] == {"icon": "fail", "title": "Fix the login redirect", "where": "webapp #431 - CI failed", "age": 720}
    monkeypatch.setattr(github_watch, "QUEUE_ROWS", 3)
    queue = queue_view(prs, NOW)
    assert [r["title"] for r in queue["rows"]] == ["Fix the login redirect", "An old PR whose CI broke", "Dedupe the organizers"]
    assert queue["footer"] == "12 open PRs - 1 to review"
    assert (queue["title"], queue["sub"], queue["empty"]) == (
        "Waiting on people", "Your pull requests, outside the agents", "Nothing on GitHub needs you.")


def test_queue_rows_fit_the_screen_and_an_empty_queue_says_so():
    long = pr(9, "A very long pull request title that goes on and on about the change", "a-very-long-repository-name-here",
              updated=NOW - 60, ci="FAILURE")
    prs = parse_search({"data": {"mine": {"issueCount": 1, "nodes": [long]}, "review": {"issueCount": 0, "nodes": []},
                                 "merged": {"nodes": []}, "latest": {"nodes": []}}}, MONDAY)
    row = queue_view(prs, NOW)["rows"][0]
    assert len(row["title"]) <= 40 and row["title"].endswith("...")
    assert len(row["where"]) <= 40 and row["where"].endswith(" #9 - CI failed") and "..." in row["where"]
    assert queue_view(prs, NOW)["footer"] == "1 open PR - 0 to review"
    empty = parse_search({"data": {"mine": {"issueCount": 0, "nodes": []}, "review": {"issueCount": 0, "nodes": []},
                                   "merged": {"nodes": []}, "latest": {"nodes": []}}}, MONDAY)
    assert queue_view(empty, NOW)["rows"] == []


def test_the_dam_counts_this_weeks_merges_and_says_the_latest():
    prs = parse_search(answer(), MONDAY)
    dam = dam_view(prs, parse_mentions(NOTES, NOW), NOW)
    assert dam == {"title": "This week's dam", "sub": "1 PR merged this week", "logs": 1,
                   "ticker": "PR #6 merged - busy-beaver - 2h ago",
                   "empty": "No logs yet. Last merge: busy-beaver #6, Dec 2."}  # the long form is over 52


def test_with_no_merges_the_dam_shows_a_mention_and_the_last_merge_ever():
    prs = parse_search(answer(merges=False), MONDAY)
    mentions = parse_mentions(NOTES, NOW)
    assert mentions == [{"repo": "webapp", "number": 431, "title": "Fix the login redirect", "at": NOW - 2 * DAY}]
    dam = dam_view(prs, mentions, NOW)
    assert (dam["logs"], dam["sub"]) == (0, "0 PRs merged this week")
    assert dam["ticker"] == "You were mentioned in webapp #431 - 2d ago"
    assert dam["empty"] == "No logs yet. Last merge: admin #743, Nov 18."  # the long form is over 52 characters
    assert dam_view(prs, [], NOW)["ticker"] == ""
    nothing = parse_search({"data": {"mine": {"nodes": []}, "review": {"nodes": []}, "merged": {"nodes": []},
                                     "latest": {"nodes": []}}}, MONDAY)
    assert dam_view(nothing, [], NOW)["empty"] == "No logs yet this week."
    assert dam_view(prs, mentions, NOW + 6 * DAY)["ticker"] == ""  # that mention is over a week old by Tuesday


def test_ago_reads_short():
    assert [ago(s) for s in (5, 59, 60, 3599, 3600, 86399, 86400 * 3)] == [
        "just now", "just now", "1m ago", "59m ago", "1h ago", "23h ago", "3d ago"]


class FakeGh:
    """Stands in for `gh`: records every call and answers from a script."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, args):
        self.calls.append(args)
        reply = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


def test_refresh_reads_with_two_read_only_calls_and_a_failure_keeps_the_last_view_marked_stale():
    gh = FakeGh(answer(), NOTES, subprocess.CalledProcessError(1, "gh"), "not json", answer(), RuntimeError("no scope"))
    watch = GitHubWatch("gh", clock=lambda: NOW, runner=gh)
    assert watch.view() is None  # never read yet
    assert watch.refresh() is True
    first = watch.view()
    assert first["stale"] is False and first["queue"]["rows"][0]["title"] == "Fix the login redirect"
    assert first["dam"]["logs"] == 1
    assert all(call[0] == "api" for call in gh.calls) and gh.calls[0][1] == "graphql" and gh.calls[1][2] == "GET"
    assert watch.refresh() is False  # gh failed (signed out, offline)
    assert watch.view() == {**first, "stale": True}
    assert watch.refresh() is False  # an answer that is not JSON
    assert watch.view()["queue"] == first["queue"]
    assert watch.refresh() is False  # the PRs came back but the notifications failed: PRs update, still stale
    assert watch.view()["queue"] == first["queue"] and watch.view()["stale"] is True
    assert all("mutation" not in " ".join(call).lower() for call in gh.calls)


def test_without_gh_there_is_no_view_and_nothing_runs():
    gh = FakeGh(answer())
    watch = GitHubWatch(None, clock=lambda: NOW, runner=gh)
    assert watch.refresh() is False and watch.view() is None and gh.calls == []
    asyncio.run(asyncio.wait_for(watch.run(lambda: None), 1))  # returns at once
    assert GitHubWatch(None).view() is None


def test_a_never_successful_read_has_no_view():
    watch = GitHubWatch("gh", clock=lambda: NOW, runner=FakeGh(subprocess.TimeoutExpired("gh", 20)))
    assert watch.refresh() is False and watch.view() is None


def test_run_refreshes_on_a_timer_and_calls_on_change_only_when_the_reading_changed(monkeypatch):
    monkeypatch.setattr(github_watch, "REFRESH_SECONDS", 0.01)
    changed_answer = answer()
    changed_answer["data"]["review"] = {"issueCount": 0, "nodes": []}
    gh = FakeGh(answer(), NOTES, answer(), NOTES, changed_answer, NOTES)
    watch = GitHubWatch("gh", clock=lambda: NOW, runner=gh)
    changes: list[int] = []

    async def scenario():
        async def on_change():
            changes.append(len(gh.calls))

        task = asyncio.create_task(watch.run(on_change))
        while len(gh.calls) < 8:
            await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(scenario())
    assert changes[:2] == [2, 6]  # the first reading, then the third one (the second was the same)
    assert watch.view()["queue"]["footer"] == "12 open PRs - 0 to review"
