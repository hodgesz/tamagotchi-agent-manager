import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm import Item, OpenAISummarizer, Summary, build_summarizer, verified_total


@pytest.fixture(scope="module")
def transcript_cart():
    path = Path(__file__).resolve().parents[2] / "docs" / "devindash-transcript.md"
    prefix = "**Bot (cart):** "
    return next(
        line.removeprefix(prefix)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith(prefix)
    )


def cart(total_text="$21.39", total="21.39", kind="cart"):
    return Summary(
        "Your cart is ready.", kind, Decimal(total), total_text, [Item("Burrito", 1)], None
    )


def test_verified_total_requires_final_total_line_in_transcript_cart(transcript_cart):
    summary = cart(total_text="$19.25", total="19.25")
    assert "$19.25" in transcript_cart
    assert verified_total(transcript_cart, summary) is None
    assert verified_total(f"{transcript_cart}\nFINAL TOTAL: $19.25", summary) == Decimal("19.25")


def test_verified_total_rejects_conflicting_lines():
    assert verified_total("FINAL TOTAL: $21.39\nFINAL TOTAL: $22.00", cart()) is None


def test_verified_total_accepts_the_latest_final_line():
    text = "FINAL TOTAL: $21.39\nUpdated total $22.00\nFINAL TOTAL: $22.00"
    assert verified_total(text, cart(total_text="$22.00", total="22.00")) == Decimal("22.00")


def test_verified_zero_keeps_the_displayable_sign_from_the_final_line():
    total = verified_total("FINAL TOTAL: $0.00", cart(total_text="$0.00", total="-0.00"))
    assert f"${total:.2f}" == "$0.00"


@pytest.mark.parametrize("later_amount", ["$43.99", "$21.39", "$ 43", "$.99"])
def test_verified_total_rejects_any_later_dollar_amount(later_amount):
    assert verified_total(f"FINAL TOTAL: $21.39\nUpdated total {later_amount}", cart()) is None


def test_verified_total_requires_summary_amount_to_match():
    assert verified_total("FINAL TOTAL: $19.89", cart()) is None


@pytest.mark.parametrize("kind", ["question", "placed", "status", "error"])
def test_verified_total_requires_cart_kind(kind):
    assert verified_total("FINAL TOTAL: $21.39", cart(kind=kind)) is None


@pytest.mark.parametrize(
    "text",
    [
        "The total is $21.39. Total of $22.00.",
        "The total is $21.39 or $22.00, depending on the tip.",
        "Total before tip is $19.89. Total: $21.39.",
        "The total is $21.39 including tax and fees, before tip.",
        "Before tip, the cart total is $21.39.",
        "With a tip of $1.50, before tip the total is $21.39.",
        "Subtotal: $21.39. Tip: $1.50.",
        "Tip **total** is $21.39.",
        "Estimated total is $21.39.",
        "- Burrito x1\nBefore tip, the total is $21.39.",
    ],
)
def test_verified_total_rejects_conflicting_or_pre_tip_totals(text):
    assert verified_total(text, cart()) is None


def test_verified_total_ignores_later_onion_note():
    text = "FINAL TOTAL: $21.39\nThe burrito is prepared excluding onions."
    assert verified_total(text, cart()) == Decimal("21.39")


def test_verified_total_accepts_matching_lines_without_summary_total_text():
    text = "FINAL TOTAL: $21.39  \nBurrito x1\nFINAL TOTAL: $21.39"
    assert verified_total(text, cart(total_text=None)) == Decimal("21.39")


@pytest.mark.parametrize("text", [
    "Final Total: $21.39",
    "Burrito x1 FINAL TOTAL: $21.39",
    "FINAL TOTAL: $21.39 with tip",
])
def test_verified_total_requires_exact_line_format(text):
    assert verified_total(text, cart()) is None


@pytest.mark.parametrize(
    "text",
    [
        "The total is $21.39, with a $20.00 tip still to add.",
        "The total is $21.39 plus a $20.00 tip.",
        "The total is $21.39 plus an additional $20.00 tip.",
        "The total is $21.39, not including the delivery fee.",
        "Excluding a $20.00 tip, the total is $21.39.",
        "The total is $21.39; a $20.00 delivery fee is to be added.",
        "The total is $21.39 plus $20.00 for delivery.",
        "The total is $21.39,\nwith a $20.00 tip still to add.",
    ],
)
def test_verified_total_rejects_pending_charges_in_total_sentence(text):
    assert verified_total(text, cart()) is None


class FakeClient:
    def __init__(self, *outcomes):
        self.outcomes = iter(outcomes)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        message = SimpleNamespace(content=outcome)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


VALID_CART = {
    "spoken": "Your cart is ready. The total is $21.39.",
    "kind": "cart",
    "total": "21.39",
    "total_text": "$21.39",
    "items": [{"name": "Burrito", "quantity": 2}, {"name": "Chips", "quantity": 1}],
    "eta": "30–40 min",
    "store": "Demo Taqueria",
}


@pytest.mark.parametrize("reject_reasoning", [False, True])
def test_openai_summary_parses_json_and_falls_back_without_reasoning(reject_reasoning):
    errors = [ValueError("Unsupported reasoning parameter")] if reject_reasoning else []
    client = FakeClient(*errors, json.dumps(VALID_CART))
    summarizer = OpenAISummarizer("fake-key", "test-model", client=client)
    summary = asyncio.run(summarizer.summarize("Devin's cart text"))

    assert summary == Summary(
        VALID_CART["spoken"],
        "cart",
        Decimal("21.39"),
        "$21.39",
        [Item("Burrito", 2), Item("Chips", 1)],
        "30–40 min",
        "Demo Taqueria",
    )
    assert summary.items_count == 3
    request = client.requests[0]
    assert request["model"] == "test-model"
    assert request["response_format"] == {"type": "json_object"}
    assert request["messages"][-1] == {"role": "user", "content": "Devin's cart text"}
    assert request["reasoning_effort"] == "none"
    expected_requests = [request]
    if reject_reasoning:
        fallback = request.copy()
        del fallback["reasoning_effort"]
        expected_requests.append(fallback)
    assert client.requests == expected_requests


@pytest.mark.parametrize(
    "content",
    [
        "{invalid json",
        json.dumps({"kind": "cart"}),
        json.dumps({**VALID_CART, "kind": "unknown"}),
        json.dumps({**VALID_CART, "total": "not a decimal"}),
        json.dumps({**VALID_CART, "items": [{"name": "Chips", "quantity": "1"}]}),
    ],
)
def test_openai_summary_rejects_malformed_answers_after_one_retry(content):
    client = FakeClient(content, content)
    summarizer = OpenAISummarizer("fake-key", "test-model", client=client)

    summary = asyncio.run(summarizer.summarize("Devin's cart text"))

    assert summary.kind == "status"
    assert summary.spoken == "I didn't catch Devin's reply."
    assert summary.total is None
    assert [request.get("reasoning_effort") for request in client.requests] == ["none", "none"]


def test_malformed_answer_can_recover_with_the_same_options():
    client = FakeClient("{", json.dumps(VALID_CART))
    summary = asyncio.run(OpenAISummarizer("fake-key", "test-model", client=client).summarize("Cart"))
    assert summary.kind == "cart"
    assert len(client.requests) == 2 and client.requests[1] == client.requests[0]


def test_plain_fallback_uses_the_second_and_final_attempt():
    error = ValueError("Parameter rejected")
    error.param, error.code = "reasoning_effort", "unsupported_parameter"
    client = FakeClient(error, "{", json.dumps(VALID_CART))
    summary = asyncio.run(OpenAISummarizer("fake-key", "test-model", client=client).summarize("Cart"))
    assert summary.spoken == "I didn't catch Devin's reply."
    assert [request.get("reasoning_effort") for request in client.requests] == ["none", None]


def test_malformed_answer_retries_with_previously_working_plain_options():
    valid = json.dumps(VALID_CART)
    client = FakeClient(ValueError("Unsupported reasoning parameter"), valid, "{", valid)
    summarizer = OpenAISummarizer("fake-key", "test-model", client=client)
    assert asyncio.run(summarizer.summarize("First cart")).kind == "cart"
    assert asyncio.run(summarizer.summarize("Next cart")).kind == "cart"
    assert [request.get("reasoning_effort") for request in client.requests] == ["none", None, None, None]
    assert client.requests[-1] == client.requests[-2]


@pytest.mark.parametrize("error", [TimeoutError(), ValueError("Unsupported parameter: response_format")])
def test_other_api_failures_do_not_fall_back(error):
    client = FakeClient(error, json.dumps(VALID_CART))
    summary = asyncio.run(OpenAISummarizer("fake-key", "test-model", client=client).summarize("Cart"))
    assert summary.spoken == "I didn't catch Devin's reply."
    assert len(client.requests) == 1


@pytest.mark.parametrize(("spoken", "expected"), [
    ("One sentence. Another sentence. A third sentence.", "One sentence. Another sentence."),
    ("I found Dr. Pepper. Want that? Or tea?", "I found Dr. Pepper. Want that?"),
    ("St. Louis has two stores. Both are open. Pickup? Or delivery?", "St. Louis has two stores. Or delivery?"),
    ('First. Second. She asked, “Dr. Pepper?”', 'First. She asked, “Dr. Pepper?”'),
])
def test_openai_summary_trims_to_two_sentences_preserving_questions(spoken, expected):
    content = json.dumps({**VALID_CART, "spoken": spoken})
    summary = asyncio.run(OpenAISummarizer("fake-key", "test-model", client=FakeClient(content)).summarize("Devin's cart text"))
    assert summary.kind == "cart"
    assert summary.spoken == expected


def test_build_summarizer_requires_an_api_key():
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        build_summarizer(SimpleNamespace(openai_api_key=None, llm_model="test-model"))
