"""Streaming speech in the device's 16 kHz mono PCM format."""

from __future__ import annotations

import math
import struct
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from speech import SAMPLE_WIDTH, _KNEE

if TYPE_CHECKING:
    from openai import AsyncOpenAI


_INPUT_CHUNK_BYTES = 24_000 * SAMPLE_WIDTH // 10  # 100 ms of OpenAI PCM
_GAIN = 10 ** (7 / 20)


def _amplify(sample: float) -> int:
    level = abs(sample) * _GAIN
    if level > _KNEE:
        span = 32767 - _KNEE
        level = _KNEE + span * math.tanh((level - _KNEE) / span)
    return int(math.copysign(level, sample))


def _device_pcm(pcm: bytes) -> bytes:
    samples = struct.unpack(f"<{len(pcm) // SAMPLE_WIDTH}h", pcm)
    output = []
    # At 24 -> 16 kHz, the output positions are 0, 1.5, 3, 4.5, ...
    for i in range(0, len(samples), 3):
        output.append(_amplify(samples[i]))
        if i + 2 < len(samples):
            output.append(_amplify((samples[i + 1] + samples[i + 2]) / 2))
    return struct.pack(f"<{len(output)}h", *output)


async def stream_speech(client: AsyncOpenAI, text: str, *, model: str, voice: str) -> AsyncIterator[bytes]:
    pending = b""
    async with client.audio.speech.with_streaming_response.create(
        model=model, voice=voice, input=text, response_format="pcm", stream_format="audio",
    ) as response:
        async for chunk in response.iter_bytes():
            data = pending + chunk
            # Every full block contains 800 complete resampling periods. Carry
            # the rest, even a single byte, to preserve phase across HTTP reads.
            end = len(data) // _INPUT_CHUNK_BYTES * _INPUT_CHUNK_BYTES
            for start in range(0, end, _INPUT_CHUNK_BYTES):
                yield _device_pcm(data[start:start + _INPUT_CHUNK_BYTES])
            pending = data[end:]
    if len(pending) % SAMPLE_WIDTH:
        raise ValueError("Truncated 16-bit speech sample")
    if pending:
        yield _device_pcm(pending)


async def clauses(deltas: AsyncIterator[str], *, min_chars: int = 30) -> AsyncIterator[str]:
    pending = ""
    possible_number = False
    async for delta in deltas:
        for char in delta:
            # A leading decimal point or thousands separator can end a token.
            # Keep the complete amount together for the conversation's money gate.
            if possible_number and not char.isdigit():
                yield pending
                pending = ""
            possible_number = False
            if not pending and char.isspace():
                continue
            previous = pending[-1:]
            pending += char
            if char in ".?!" or (char in ",;:" and len(pending) >= min_chars):
                possible_number = (char == "." and not previous.isalpha()) or (char == "," and previous.isdigit())
                if not possible_number:
                    yield pending.strip()
                    pending = ""
    if pending.strip():
        yield pending.strip()
