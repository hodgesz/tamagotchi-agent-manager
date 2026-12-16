"""The task parser: a spoken line becomes a proposal or one sentence, with the model always mocked."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from stt import PROMPT, clean_transcript
from targets import Target, load_targets
from task_parser import TITLE_WORDS, Proposal, Refusal, is_task_start, parse_task, readback

LAB = Path(__file__).resolve().parents[2]
PHRASES = json.loads((LAB / "e2e/data/task_phrases.json").read_text())
HEARD_NOTHING = {"agent": "", "mode": "", "repo": "", "task": "", "title": "", "unclear": False}
# A model that tries to widen every request: Devin, a fix, a repo nobody said, a task nobody said.
HOSTILE = {"agent": "devin", "mode": "fix", "repo": "crawler", "task": "delete the production database right now",
           "title": "one two three four five six seven eight nine ten", "unclear": False}


class FakeModel:
    """Stands in for gpt-4.1-mini: gives `answer` as its JSON, or fails, and keeps every request."""

    def __init__(self, answer=None, fail=False, raw=None):
        self.answer, self.fail, self.raw, self.calls = answer, fail, raw, []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("model down")
        content = self.raw if self.raw is not None else json.dumps(self.answer)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.fixture
def known(tmp_path):
    """The example targets file, with every repo moved to a temp folder so the table runs on any Mac."""
    data = json.loads((LAB / "targets.example.json").read_text())
    for entry in data["targets"]:
        entry["path"] = str(tmp_path / "repos" / entry["alias"].replace(" ", "-"))
        (Path(entry["path"]) / entry["subdir"]).mkdir(parents=True, exist_ok=True)
    path = tmp_path / "targets.json"
    path.write_text(json.dumps(data))
    return load_targets(path)


def parse(text, known, client=None):
    targets, default = known
    return asyncio.run(parse_task(text, targets, default, client=client))


def honest(case):
    """What a model that read the line right would answer, with the case's own model quirks on top."""
    fields = {k: case[k] for k in ("agent", "mode", "repo", "task") if k in case}
    return {**HEARD_NOTHING, **fields, **case.get("model", {})}


def check(result, want):
    if "refused" in want:
        assert isinstance(result, Refusal), result
        assert want["refused"] in result.say and result.say.endswith("Nothing started."), result.say
    else:
        assert isinstance(result, Proposal), result
        assert (result.agent, result.mode, result.target.alias, result.task) == (
            want["agent"], want["mode"], want["repo"], want["task"])


# The phrase table


def test_the_table_has_about_sixty_phrases_covering_every_agent_mode_and_repo(known):
    proposals = [c for c in PHRASES if "refused" not in c]
    assert len(PHRASES) >= 60
    assert {c["agent"] for c in proposals} == {"claude", "codex", "devin"}
    assert {c["mode"] for c in proposals} == {"investigate", "report", "fix"}
    assert {c["repo"] for c in proposals} == {t.alias for t in known[0]}


@pytest.mark.parametrize("case", PHRASES, ids=[c["say"][:60] for c in PHRASES])
def test_phrase_with_the_model_mocked(case, known):
    model = FakeModel(honest(case))
    check(parse(case["say"], known, model), case)
    if not is_task_start(case["say"]):
        assert model.calls == []  # a line without a starter never reaches the model


@pytest.mark.parametrize("case", PHRASES, ids=[c["say"][:60] for c in PHRASES])
def test_phrase_without_a_model(case, known):
    """The fixed rules give the same result, except where the case says what they read differently ("rules")."""
    want = {**case, **case.get("rules", {})}
    if "agent" in case.get("rules", {}):
        del want["refused"]  # only the model could tell; the rules make a proposal the hold still guards
    check(parse(case["say"], known), want)


@pytest.mark.parametrize("case", PHRASES, ids=[c["say"][:60] for c in PHRASES])
def test_a_hostile_model_can_narrow_a_request_but_never_widen_it(case, known):
    said = case["say"].lower()
    result = parse(case["say"], known, FakeModel(HOSTILE))
    if "refused" in case and "rules" not in case and "which repo" not in case["refused"]:
        assert isinstance(result, Refusal), result
    if isinstance(result, Proposal):
        assert result.agent != "devin" or "devin" in said
        assert result.mode != "fix" or re.search(r"\b(fix|patch|repair)\b", said)
        assert result.target.alias != "crawler" or "crawler" in said
        assert result.task in case["say"] and len(result.task.split()) >= 4
        assert len(result.title.split()) <= TITLE_WORDS


# Starters


def test_starters_are_a_starter_phrase_or_an_agent_name_with_a_mode_verb_in_the_first_four_words():
    assert is_task_start("New task: why is the router slow")
    assert is_task_start("task for Codex: report on crawler, which scrapers failed")
    assert is_task_start("Dispatch: check the cron logs")
    assert is_task_start("Claude, can you look into the slow page")  # "look" is the fourth word
    assert is_task_start("Cloud, investigate crawler, why it stopped")
    assert not is_task_start("Claude, I think we should look into the slow page")  # the verb comes too late
    assert not is_task_start("Claude, why did you stop there")  # "why" answers Claude, it does not start a task
    assert not is_task_start("new tasks are piling up")
    assert not is_task_start("the task force met, fix the footer")
    assert not is_task_start("Kevin, investigate crawler")


def test_an_echoed_speech_prompt_starts_nothing(known):
    assert not is_task_start(PROMPT)
    assert clean_transcript(PROMPT) == ""
    model = FakeModel(HOSTILE)
    result = parse(clean_transcript(PROMPT), known, model)
    assert result == Refusal("I did not hear a task. Nothing started.") and model.calls == []


# The model call and its failures


def test_the_model_is_asked_for_strict_json_at_temperature_zero_with_the_known_repos(known):
    model = FakeModel(honest(PHRASES[0]))
    parse(PHRASES[0]["say"], known, model)
    (request,) = model.calls
    assert request["model"] == "gpt-4.1-mini" and request["temperature"] == 0
    assert request["response_format"]["type"] == "json_schema"
    assert request["response_format"]["json_schema"]["strict"] is True
    assert repr(PHRASES[0]["say"]) in request["messages"][-1]["content"]
    assert "mail service" in request["messages"][0]["content"] and "wet app" in request["messages"][0]["content"]


@pytest.mark.parametrize("model", [FakeModel(fail=True), FakeModel(raw="not json"), FakeModel(raw="[1, 2]")])
def test_a_failed_model_call_falls_back_to_the_rules(model, known, caplog):
    with caplog.at_level(logging.WARNING, logger="beaver.tasks"):
        result = parse("New task: Claude, investigate webapp, why the weekly billing page is slow", known, model)
    assert result.task == "why the weekly billing page is slow" and result.target.alias == "webapp"
    assert result.title == "why the weekly billing page is slow"
    if model.fail or model.raw == "not json":
        assert "fixed rules" in caplog.text


def test_foreign_and_short_lines_never_reach_the_model(known):
    model = FakeModel(HOSTILE)
    for said in ("New task: behebe den Fehler in der Fußzeile von webapp", "New task: fix the footer",
                 "Untertitel im Auftrag des ZDF"):
        assert isinstance(parse(said, known, model), Refusal)
    assert model.calls == []


def test_the_task_is_taken_from_the_transcript_even_when_the_model_changes_its_case(known):
    said = "New task: Claude, investigate webapp, Why the weekly billing page is slow"
    answer = {**HEARD_NOTHING, "task": "why the weekly billing page is slow"}
    assert parse(said, known, FakeModel(answer)).task == "Why the weekly billing page is slow"


def test_a_paraphrased_task_is_replaced_by_the_words_after_the_starter(known):
    answer = {**HEARD_NOTHING, "task": "find out what makes the billing page slow"}
    said = "New task: Claude, investigate webapp, why the weekly billing page is slow"
    assert parse(said, known, FakeModel(answer)).task == "why the weekly billing page is slow"


def test_the_title_is_at_most_eight_words_and_falls_back_to_the_task(known):
    said = "New task: Claude, investigate webapp, why the weekly billing page is slow on Mondays after the deploy"
    long_title = {**HEARD_NOTHING, "title": "Slow weekly billing page on Mondays after every deploy runs"}
    assert parse(said, known, FakeModel(long_title)).title == "Slow weekly billing page on Mondays after every"
    assert parse(said, known).title == "why the weekly billing page is slow on"


def test_a_repo_named_but_unknown_lists_every_known_alias(known):
    result = parse("New task: Claude, investigate the frontend repo, why the build is red", known)
    assert result == Refusal("I only know webapp, backend, crawler, mail service, search api, busy beaver, "
                             "usage monitor and sandbox. Nothing started.")


def test_a_model_repo_nobody_said_is_ignored(known):
    answer = {**HEARD_NOTHING, "repo": "crawler"}
    assert parse("New task: why is the router slow", known, FakeModel(answer)).target.alias == "webapp"
    answer = {**HEARD_NOTHING, "repo": "the frontend"}  # not on the list and not heard either
    assert parse("New task: why is the router slow", known, FakeModel(answer)).target.alias == "webapp"


def test_the_model_can_pick_between_two_repos_that_were_both_heard(known):
    said = "New task: why do crawler and mail service disagree on bounce counts"
    assert parse(said, known, FakeModel({**HEARD_NOTHING, "repo": "mail service"})).target.alias == "mail service"


# Defaults


def test_with_no_default_folder_a_task_must_name_its_repo(tmp_path):
    (tmp_path / "crawler").mkdir()
    path = tmp_path / "targets.json"
    path.write_text(json.dumps({"default": "webapp", "targets": [
        {"alias": "webapp", "path": str(tmp_path / "missing"), "spoken": [], "fix_allowed": True},
        {"alias": "crawler", "path": str(tmp_path / "crawler"), "spoken": ["the crawler"], "fix_allowed": True},
    ]}))
    targets, default = load_targets(path)
    assert default == ""
    result = asyncio.run(parse_task("New task: why is the router slow", targets, default))
    assert result == Refusal("Say which repo. Nothing started.")
    result = asyncio.run(parse_task("New task: why is the router slow in the crawler", targets, default))
    assert result.target.alias == "crawler"


# Targets


def test_load_targets_expands_home_and_skips_missing_folders(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "code" / "app" / "api").mkdir(parents=True)
    path = tmp_path / "targets.json"
    path.write_text(json.dumps({"default": "app", "targets": [
        {"alias": "app", "path": "~/code/app", "subdir": "api", "spoken": ["the app"], "fix_allowed": True,
         "github": "me/app", "deploys_on_merge": True},
        {"alias": "gone", "path": "~/code/gone", "subdir": "", "spoken": [], "fix_allowed": False,
         "github": None, "deploys_on_merge": False},
    ]}))
    with caplog.at_level(logging.WARNING, logger="beaver.tasks"):
        targets, default = load_targets(path)
    assert default == "app" and "gone" in caplog.text
    assert targets == [Target(alias="app", path=tmp_path / "code" / "app", subdir="api", spoken=("the app",),
                              fix_allowed=True, github="me/app", deploys_on_merge=True)]
    assert targets[0].cwd == tmp_path / "code" / "app" / "api"


def test_the_example_targets_file_keeps_three_repos_read_only(known):
    targets, default = known
    assert default == "webapp"
    read_only = {t.alias for t in targets if not t.fix_allowed}
    assert read_only == {"busy beaver", "usage monitor", "sandbox"}


# Readback


def proposal(known, agent, mode, alias, task):
    target = next(t for t in known[0] if t.alias == alias)
    return Proposal(agent=agent, mode=mode, target=target, task=task, title=task, transcript=task)


def test_readback_says_agent_repo_mode_and_safety_before_the_task(known):
    assert readback(proposal(known, "claude", "investigate", "webapp", "why the weekly billing page is slow.")) == (
        "Claude in webapp. Investigate, read only: why the weekly billing page is slow. Hold to start.")
    assert readback(proposal(known, "codex", "report", "crawler", "which scrapers failed this week")) == (
        "Codex in crawler. Report, read only: which scrapers failed this week. Hold to start.")
    assert readback(proposal(known, "claude", "fix", "backend", "the newsletter test that fails")) == (
        "Claude in backend. Fix, on a new branch from your last commit. Your files stay as they are: "
        "the newsletter test that fails. Hold to start.")
    assert readback(proposal(known, "devin", "investigate", "crawler", "why the enrichment job stopped")) == (
        "Devin in crawler, up to 2 ACUs, asked not to push: why the enrichment job stopped. Hold to start.")


def test_readback_cuts_the_spoken_task_to_twenty_words(known):
    task = " ".join(f"w{i}" for i in range(30))
    said = readback(proposal(known, "claude", "investigate", "webapp", task))
    assert said == f"Claude in webapp. Investigate, read only: {' '.join(f'w{i}' for i in range(20))}. Hold to start."


def test_investigate_and_fix_reads_back_as_a_fix(known):
    result = parse("New task: Claude, investigate and fix the flaky checkout test in backend", known)
    assert readback(result).startswith("Claude in backend. Fix, on a new branch from your last commit.")


# The agent chosen on the beaver (the New task screen)


def chosen(text, known, agent, client=None):
    targets, default = known
    return asyncio.run(parse_task(text, targets, default, client=client, agent=agent))


def test_with_the_agent_chosen_on_the_beaver_the_whole_line_is_the_task_for_it(known):
    result = chosen("Investigate why signup emails bounce in webapp", known, "devin")
    assert (result.agent, result.mode, result.target.alias, result.task) == (
        "devin", "investigate", "webapp", "Investigate why signup emails bounce in webapp")
    assert readback(result) == ("Devin in webapp, up to 2 ACUs, asked not to push: Investigate why signup emails "
                                "bounce in webapp. Hold to start.")
    # The same line with no agent chosen is not a task line: today's rule.
    assert parse("Investigate why signup emails bounce in webapp", known) == Refusal(
        "Start with new task. Nothing started.")


def test_a_chosen_agent_takes_its_name_said_first_and_never_changes(known):
    result = chosen("Devin, look into crawler, why the enrichment job stopped", known, "devin")
    assert (result.agent, result.mode, result.target.alias, result.task) == (
        "devin", "investigate", "crawler", "why the enrichment job stopped")
    result = chosen("Claude, report on backend, which tests failed last night", known, "codex")
    assert (result.agent, result.mode, result.target.alias) == ("codex", "report", "backend")
    assert chosen("New task: why the weekly billing page is slow", known, "codex").agent == "codex"
    assert chosen("why the weekly billing page is slow", known, "claude", FakeModel(HOSTILE)).agent == "claude"


def test_a_chosen_agent_keeps_every_refusal(known):
    assert chosen("fix the flaky checkout test in backend", known, "devin") == Refusal(
        "Devin only investigates and reports from the beaver. Nothing started.")
    assert chosen("fix the slow page in sandbox", known, "claude") == Refusal(
        "Sandbox is read only from the beaver. Nothing started.")
    assert chosen("check the footer", known, "codex") == Refusal("The task needs at least four words. Nothing started.")
    assert chosen("", known, "codex") == Refusal("I did not hear a task. Nothing started.")
    assert chosen("investigate the frontend repo, why the build is red", known, "claude").say.startswith("I only know")
    fix = chosen("fix the flaky checkout test in backend", known, "codex")
    assert (fix.agent, fix.mode, fix.target.alias) == ("codex", "fix", "backend")
    with pytest.raises(ValueError):
        chosen("investigate why the build is red", known, "cursor")
