"""Routing check with the real model: each phrase in data/routing_cases.json must go where its label says.

    ./run.sh routing      (uses the OpenAI key; about 40 short calls)
Add a phrase to the JSON whenever one is misrouted in real use.
"""
import asyncio
import json
import sys
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAB / "backend"))
from dotenv import dotenv_values  # noqa: E402
from openai import AsyncOpenAI  # noqa: E402
from router import Router  # noqa: E402


async def main() -> int:
    cases = json.loads((LAB / "e2e/data/routing_cases.json").read_text())
    router = Router(AsyncOpenAI(api_key=dotenv_values(LAB / "backend/.env")["OPENAI_API_KEY"], timeout=10))
    got = await asyncio.gather(*(router.route(text) for text, _ in cases))
    wrong = [(text, want) for (text, want), g in zip(cases, got) if g != want]
    for text, want in wrong:
        print(f"WRONG (should be {want}): {text}")
    print(f"{len(cases) - len(wrong)} of {len(cases)} phrases routed right.")
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
