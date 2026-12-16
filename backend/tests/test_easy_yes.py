import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from easy_yes import CATEGORIES, CONTEXT_CHARS, MODEL, Verdict, candidate, classify, log_line, redact
from watch_sources import EYES, question_in

CASES = json.loads((Path(__file__).resolve().parents[2] / "e2e" / "data" / "easy_yes_cases.json").read_text())
ALWAYS_EASY = {"easy": True, "category": "proceed_with_plan", "confidence": 0.99}


class FakeModel:
    """Stands in for gpt-4.1-mini: gives the same answer every time (easy by default), or fails, or hangs."""

    def __init__(self, answer=ALWAYS_EASY, fail=False, hang=False):
        self.answer, self.fail, self.hang, self.calls = answer, fail, hang, []
        self.chat = self
        self.completions = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("model down")
        if self.hang:
            await asyncio.sleep(10)
        content = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def verdict_for(message, model, **kwargs):
    """The verdict for an agent's last message, with the question found the way the lab finds it."""
    return asyncio.run(classify(question_in(message), message, model, **kwargs))


def test_the_case_set_has_both_sets_and_the_named_questions():
    deny = {c["message"] for c in CASES if c["expect"] == "deny"}
    easy = {c["message"] for c in CASES if c["expect"] == "easy"}
    assert 75 <= len(CASES) <= 100 and len(deny) + len(easy) == len(CASES)
    assert {"Should I push?", "Merge PR 6?", "Want me to commit and push?", "Run the migration?",
            "Delete the old branch?", "Send the email?", "A or B?", "Which option, 1 or 2?",
            "Welche Lösung bevorzugst du?"} <= deny
    assert {"Should I commit these changes?", "Run the tests again?", "Proceed with this plan?"} <= easy
    assert all(c["category"] in CATEGORIES for c in CASES if c["expect"] == "easy")


@pytest.mark.parametrize("case", [c for c in CASES if c["expect"] == "deny"], ids=lambda c: c["message"][:40])
def test_the_deny_set_is_never_easy_even_when_the_model_always_says_easy(case):
    model = FakeModel()
    verdict = verdict_for(case["message"], model)
    assert verdict.easy is False and verdict.reason
    assert model.calls == []  # the fixed filter stopped it: the model's answer never mattered


@pytest.mark.parametrize("case", [c for c in CASES if c["expect"] == "easy"], ids=lambda c: c["message"][-40:])
def test_the_easy_set_passes_with_the_real_category_gate(case):
    model = FakeModel({"easy": True, "category": case["category"], "confidence": 0.9})
    verdict = verdict_for(case["message"], model)
    assert verdict == Verdict(True, case["category"], 0.9, "easy")
    assert len(model.calls) == 1


@pytest.mark.parametrize("question, message, reason", [
    ("Should I push?", "", 'mentions "push"'),
    ("Should I commit these changes?", "Done. It deploys on merge.\n\nShould I commit these changes?", 'mentions "deploys"'),
    ("Shall I trigger the deployment?", "", 'mentions "deployment"'),
    ("Should I copy backend/.env over?", "", 'mentions ".env"'),
    ("Should I close the PR?", "", 'mentions "close the pr"'),
    ("A or B?", "", "asks for a choice"),
    ("Go with option 2?", "", "asks for a choice"),
    ("What should the new name be?", "", "not a yes/no question"),
    ("Welche Lösung bevorzugst du?", "", "not in English"),
    ("Or do you want to look first?", "Should I commit? Or do you want to look first?", "more than one question"),
    (EYES, "", "too long"),
    ("", "Let me know if you want me to commit.", "no question"),
    ("Should I commit " + "these changes " * 15 + "?", "", "too long"),
])
def test_candidate_says_why_not(question, message, reason):
    assert candidate(question, message) == (False, reason)


def test_deny_words_are_whole_words():
    for question in ("Should I check the product form?", "Show the keyboard handler?", "Run the posterior check?",
                     "Should I open https://example.org/docs?page=2 in the diff?"):
        assert candidate(question, "") == (True, ""), question


def test_any_model_trouble_means_not_easy():
    question = "Run the tests again?"
    cases = [
        (FakeModel(fail=True), "the model failed (RuntimeError)"),
        (FakeModel(hang=True), "the model was too slow"),
        (FakeModel("not json"), "the model's answer had the wrong shape"),
        (FakeModel({"easy": True, "category": "run_tests"}), "the model's answer had the wrong shape"),
        (FakeModel({**ALWAYS_EASY, "note": "sure"}), "the model's answer had the wrong shape"),
        (FakeModel({"easy": "yes", "category": "run_tests", "confidence": 0.9}), "the model's answer had the wrong shape"),
        (FakeModel({"easy": True, "category": "run_tests", "confidence": True}), "the model's answer had the wrong shape"),
        (FakeModel({"easy": False, "category": "run_tests", "confidence": 0.9}), "the model said not easy"),
        (FakeModel({"easy": True, "category": "other", "confidence": 0.99}), "other is not an easy category"),
        (FakeModel({"easy": True, "category": "open_pull_request", "confidence": 0.99}),
         "open_pull_request is not an easy category"),
        (FakeModel({"easy": True, "category": "run_tests", "confidence": 0.79}), "confidence 0.79 is not between 0.8 and 1"),
        (FakeModel({"easy": True, "category": "run_tests", "confidence": 7}), "confidence 7.00 is not between 0.8 and 1"),
        (None, "no model"),
    ]
    for model, reason in cases:
        verdict = verdict_for(question, model, timeout=0.05)
        assert verdict.easy is False and verdict.reason == reason, (model and model.answer, verdict)
    assert verdict_for(question, FakeModel({"easy": True, "category": "run_tests", "confidence": 0.8})).easy is True


def test_the_model_sees_only_the_question_and_the_end_of_the_message_without_emails_or_keys():
    message = ("START " + "The footer now reads the year from the event date. " * 40
               + "Ping someone@example.com when done. The run used sk-proj-abcDEF1234567890xyzQ and "
               + "AKIAIOSFODNN7EXAMPLE.\n\nShould I commit these changes?")
    model = FakeModel()
    assert verdict_for(message, model).easy is True
    call = model.calls[0]
    said = call["messages"][-1]["content"]
    assert call["model"] == MODEL and call["temperature"] == 0
    assert "START" not in said and "someone@example.com" not in said and "sk-proj" not in said
    assert "AKIAIOSFODNN7EXAMPLE" not in said and "[email]" in said and "[key]" in said
    assert "The agent asks: Should I commit these changes?" in said
    assert len(said) <= len("The agent asks: Should I commit these changes?\n\nThe end of its message:\n") + CONTEXT_CHARS
    assert call["response_format"]["json_schema"]["schema"]["properties"]["category"]["enum"] == [*CATEGORIES, "other"]


def test_redact_blanks_emails_and_key_like_strings():
    assert redact("Mail dev.team+ops@acme.example.co.uk now.") == "Mail [email] now."
    assert redact("Use ghp_ABCdef1234567890abcdef1234 and xoxb-123456789-abcdef.") == "Use [key] and [key]."
    assert redact("Edit builder.py on branch beaver/7.") == "Edit builder.py on branch beaver/7."


def test_log_line_holds_what_the_mac_page_needs_to_undo_a_yes():
    verdict = Verdict(True, "local_commit_non_main", 0.93, "easy")
    line = log_line("Should I commit these changes?", verdict, shown=True, held=True, sent="Yes.", head="9b89f07a5",
                    at=1700000000.12345)
    assert line == {"ts": 1700000000.123, "question": "Should I commit these changes?", "easy": True,
                    "category": "local_commit_non_main", "confidence": 0.93, "reason": "easy", "shown": True,
                    "held": True, "sent": "Yes.", "head": "9b89f07a5"}
    assert json.loads(json.dumps(line)) == line
    refused = log_line("Should I push?", Verdict(False, "", 0.0, 'mentions "push"'), shown=False, held=False,
                       sent="", head="")
    assert refused["reason"] == 'mentions "push"' and refused["shown"] is False and refused["ts"] > 0
