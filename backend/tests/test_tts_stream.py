import asyncio
import math
import struct
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tts_stream import clauses, stream_speech


async def pieces(*values):
    for value in values:
        yield value


async def collect(stream):
    return [chunk async for chunk in stream]


def test_clauses_join_deltas_and_flush_at_punctuation_or_eof():
    deltas = pieces("  Hi", "! Yes? Short, but", " long; Here's more:", " next.", "  tail   ")
    assert asyncio.run(collect(clauses(deltas, min_chars=12))) == [
        "Hi!", "Yes?", "Short, but long;", "Here's more:", "next.", "tail",
    ]
    assert asyncio.run(collect(clauses(pieces("   ", "")))) == []


def test_clauses_keep_decimal_prices_together_across_deltas():
    deltas = pieces("It costs 12.", "50 dollars. Count to 3.", " Then stop.")
    assert asyncio.run(collect(clauses(deltas))) == [
        "It costs 12.50 dollars.", "Count to 3.", "Then stop.",
    ]


def fake_client(chunks):
    @asynccontextmanager
    async def response():
        yield SimpleNamespace(iter_bytes=lambda: chunks)

    create = Mock(return_value=response())
    client = SimpleNamespace(audio=SimpleNamespace(speech=SimpleNamespace(
        with_streaming_response=SimpleNamespace(create=create),
    )))
    return client, create


def test_stream_speech_converts_fragmented_pcm_with_fixed_gain_and_soft_limiter():
    samples = [1000, -30000, -20000] * 801 + [0]
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    client, create = fake_client(pieces(pcm[:3], b"", pcm[3:4799], pcm[4799:]))
    chunks = asyncio.run(collect(stream_speech(client, "Hello", model="tts", voice="nova")))

    create.assert_called_once_with(
        model="tts", voice="nova", input="Hello", response_format="pcm", stream_format="audio",
    )
    assert [len(chunk) for chunk in chunks] == [3200, 6]
    gain = 10 ** (7 / 20)
    knee = 32767 / 2
    limited = -int(knee + knee * math.tanh((25000 * gain - knee) / knee))
    assert struct.unpack("<1603h", b"".join(chunks)) == (int(1000 * gain), limited) * 801 + (0,)


def test_stream_speech_yields_before_requesting_more_audio():
    async def check():
        got_first = False

        async def incoming():
            yield bytes(4800)
            assert got_first
            yield bytes(2)

        client, _ = fake_client(incoming())
        audio = stream_speech(client, "Hi", model="tts", voice="nova")
        assert await anext(audio) == bytes(3200)
        got_first = True
        assert await collect(audio) == [bytes(2)]

    asyncio.run(check())


def test_stream_speech_rejects_truncated_sample():
    client, _ = fake_client(pieces(bytes(3)))
    with pytest.raises(ValueError, match="Truncated"):
        asyncio.run(collect(stream_speech(client, "Hi", model="tts", voice="nova")))
