import asyncio
from types import SimpleNamespace

import pytest

from agent import AskDevin, FrontAgent, Say, money_safe


def chunk(text=None, *, name=None, arguments=None, finish_reason=None):
    tools = None
    if name is not None or arguments is not None:
        function = SimpleNamespace(name=name, arguments=arguments)
        tools = [SimpleNamespace(index=0, type="function", function=function, id="call_1")]
    delta = SimpleNamespace(content=text, tool_calls=tools)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])


class FakeStream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.consumed = 0
        self.closed = False

    async def __aiter__(self):
        for item in self.chunks:
            self.consumed += 1
            if isinstance(item, Exception):
                raise item
            yield item

    async def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, *chunks, error=None):
        self.chunks = chunks
        self.error = error
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        if self.error:
            raise self.error
        self.stream = FakeStream(self.chunks)
        return self.stream


async def turn(agent, words, status="idle"):
    return [event async for event in agent.turn(words, status)]


def test_chitchat_streams_each_delta_as_it_arrives():
    client = FakeClient(chunk("I can"), chunk(" hear you!"))
    agent = FrontAgent(client, "test-model")

    async def listen():
        events = agent.turn("Can you hear me?", "mood=idle")
        assert await anext(events) == Say("I can")
        assert client.stream.consumed == 1
        assert [event async for event in events] == [Say(" hear you!")]

    asyncio.run(listen())
    request, = client.requests
    assert request["model"] == "test-model"
    assert request["stream"] is True
    tool, = request["tools"]
    assert tool["type"] == "function"
    function = tool["function"]
    assert function["name"] == "ask_devindash"
    params = function["parameters"]
    assert params["properties"]["request"]["type"] == "string"
    assert params["required"] == ["request"]
    assert "mood=idle" in " ".join(msg["content"] for msg in request["messages"])


def test_tool_preserves_user_words_after_preceding_speech_and_stops():
    words = "Make it TWO burritos, please!"
    client = FakeClient(
        chunk("Okay. "),
        chunk("I'll order it.", name="ask_devindash", arguments='{"request":'),
        chunk(arguments='"a paraphrase"}'),
        chunk(finish_reason="tool_calls"),
        chunk("Ignore this trailing text."),
    )
    assert asyncio.run(turn(FrontAgent(client, "test-model"), words)) == [
        Say("Okay. "), AskDevin(words),
    ]
    assert client.stream.closed


@pytest.mark.parametrize("client", [
    FakeClient(error=OSError("offline")),
    FakeClient(OSError("stream interrupted")),
])
def test_api_error_yields_fallback(client):
    assert asyncio.run(turn(FrontAgent(client, "test-model"), "Hello")) == [
        Say("Sorry, I didn't catch that. Try again?"),
    ]


@pytest.mark.parametrize("relay_sentence", [
    "$17.52 total.",
    "The total, including tax, is twelve.",
    "It is priced, after tax, at 18.",
    "It comes to twenty-five.",
    "It comes to 25.",
    "I bought your lunch.",
    '"It costs 2.50."',
])
def test_last_eight_turns_are_available_and_relay_sentences_are_filtered(relay_sentence):
    client = FakeClient(chunk("I'm listening."))
    agent = FrontAgent(client, "test-model")
    fields = "mood=ordered | store=Demo Burgers | items=2× Half Price Burger | ETA=25 min"

    async def chat():
        for index in range(10):
            await turn(agent, f"Message {index}.")
        await turn(agent, "What do you remember?")
        agent.note_doordash(f"Burrito from Taqueria. {relay_sentence} Still cooking!")
        await turn(agent, "Any news?", f"{fields} | last=Sandwich ready. {relay_sentence} Enjoy!")

    asyncio.run(chat())
    messages = " ".join(msg["content"] for msg in client.requests[-2]["messages"])
    for index in range(2):
        assert f"Message {index}." not in messages
    for index in range(2, 10):
        assert f"Message {index}." in messages
    assert "I'm listening." in messages
    messages = [msg["content"] for msg in client.requests[-1]["messages"]]
    assert messages[-3] == "[DoorDash said: Burrito from Taqueria. Still cooking!]"
    assert messages[-2] == f"[DoorDash status: {fields} | last=Sandwich ready. Enjoy!]"


def test_status_without_last_field_preserves_item_names_and_filters_prose():
    client = FakeClient()
    fields = "Mood: confirm. Store: Demo Burgers. Items: 1× burger."
    asyncio.run(turn(FrontAgent(client, "test-model"), "Hello", f"{fields} It comes to twenty."))
    status = client.requests[0]["messages"][-2]["content"]
    assert status == f"[DoorDash status: {fields}]"


@pytest.mark.parametrize("text", [
    "It is $12.", "A dollar each.", "That is twenty cents.", "It comes to 12.49.",
    "Here is your TOTAL.", "Order placed!", "I ordered it.", "Ready for checkout.",
    "Please confirm   order.", "Your cart is ready.", "Hold the button to order.",
    "Your order's been placed.", "The order was successfully placed.",
    "Your order went through.", "It is priced at 18.",
    "It'll be twenty for that sandwich.", "That’ll be twenty-five for the sandwich.",
    "I just bought your lunch.", "I'll buy it.", "I purchased lunch.", "You paid.",
    "I'll pay.", "Can I charge you?", "It was charged.", "What is the cost?",
    "It costs twenty.", "What's the price?", "There's a fee.", "Add a tip.", "Ten bucks.",
])
def test_money_gate_rejects_price_and_checkout_language(text):
    assert not money_safe(text)


@pytest.mark.parametrize("text", [
    "I can hear you!", "Beavers have 4 front teeth.", "Two plus two is four.", "I feel happy.",
])
def test_money_gate_allows_ordinary_speech(text):
    assert money_safe(text)
