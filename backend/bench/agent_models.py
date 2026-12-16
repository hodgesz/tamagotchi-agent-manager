"""Compare front-agent routing and latency. Run with the backend virtualenv."""

import asyncio
import sys
from pathlib import Path
from statistics import median
from time import perf_counter

from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent import AskDevin, FrontAgent, Say, _FALLBACK
from config import load

MODELS = ("gpt-4.1-mini", "gpt-5.4-mini", "gpt-6-luna", "gpt-4.1-nano")
IDLE = "Mood: idle."
WORKING = "Mood: thinking. Last relay message: Checking the burrito menu."
CART = "Mood: confirm. Store: Taqueria. Items: 1× burrito."
# Each sample starts a fresh conversation with the indicated DoorDash state.
CASES = (
    ("can you hear me", IDLE, "Say"),
    ("tell me a joke", WORKING, "Say"),
    ("what's your name", IDLE, "Say"),
    ("hello there", IDLE, "Say"),
    ("what color are you", IDLE, "Say"),
    ("why do beavers build dams", IDLE, "Say"),
    ("what's two plus two", CART, "Say"),
    ("say something in Spanish", IDLE, "Say"),
    ("do you like swimming", IDLE, "Say"),
    ("good night", IDLE, "Say"),
    ("I want a burrito", IDLE, "AskDevin"),
    ("what's open near me", IDLE, "AskDevin"),
    ("make it two", CART, "AskDevin"),
    ("where is my order", IDLE, "AskDevin"),
    ("how much is it", IDLE, "AskDevin"),
    ("skip the onions", WORKING, "AskDevin"),
    ("what sides do they have", WORKING, "AskDevin"),
    ("can you deliver pizza", IDLE, "AskDevin"),
    ("any update yet", WORKING, "AskDevin"),
    ("remove the drink", CART, "AskDevin"),
)


def median_ms(values: list[float]) -> str:
    return f"{median(values):.0f}" if values else "—"


async def benchmark(client: AsyncOpenAI, model: str) -> None:
    first_times = []
    ask_times = []
    correct = 0
    errors = 0
    for words, status, expected in CASES:
        agent = FrontAgent(client, model)
        first = None
        actual = "error"
        started = perf_counter()
        async for event in agent.turn(words, status):
            elapsed = (perf_counter() - started) * 1000
            if first is None:
                first = elapsed
            if isinstance(event, AskDevin):
                ask_times.append(elapsed)
                actual = "AskDevin"
            elif isinstance(event, Say):
                actual = "error" if event.text == _FALLBACK else "Say"
        if actual == "error":
            errors += 1
        elif first is not None:
            first_times.append(first)
        if actual == expected:
            correct += 1
        else:
            print(f"{model} {words!r}: expected {expected}, got {actual}", file=sys.stderr)
    print(f"| {model} | {median_ms(first_times)} | {median_ms(ask_times)} "
          f"| {correct}/{len(CASES)} ({correct / len(CASES):.0%}) | {errors} |", flush=True)


async def main() -> None:
    key = load().openai_api_key
    if not key:
        raise SystemExit("OPENAI_API_KEY is required")
    print("| Model | Median first event (ms) | Median AskDevin (ms) | Routing accuracy | Errors |")
    print("| --- | ---: | ---: | ---: | ---: |")
    async with AsyncOpenAI(api_key=key, timeout=30, max_retries=0) as client:
        for model in MODELS:
            await benchmark(client, model)


if __name__ == "__main__":
    asyncio.run(main())
