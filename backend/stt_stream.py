"""Buffer one push-to-talk turn and transcribe its 16 kHz PCM on release."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from openai import AsyncOpenAI

from speech import SpeechToText


_timing = logging.getLogger("beaver.timing")


class StreamingTranscriber:
    def __init__(
        self, api_key: str, *, model: str = "gpt-transcribe",
        fallback: SpeechToText | None = None, deadline: float = 8.0,
        connect: Callable[..., Awaitable[object]] | None = None,
    ):
        # Older callers may still pass the unused connect keyword.
        self._api_key = api_key
        self._model = model
        self._transcriber = fallback
        self._deadline = deadline
        self._buffer: bytearray | None = bytearray()

    async def start(self) -> None:
        """Buffering is ready as soon as the turn is constructed."""

    def feed(self, pcm16k: bytes) -> None:
        if self._buffer is not None:
            self._buffer.extend(pcm16k)

    async def finish(self) -> str:
        loop = asyncio.get_running_loop()
        started = loop.time()
        pcm = self._buffer
        self._buffer = None
        try:
            if not pcm:
                return ""
            async with asyncio.timeout_at(started + self._deadline):
                if self._transcriber is not None:
                    return await self._transcriber.transcribe(bytes(pcm))
                async with AsyncOpenAI(api_key=self._api_key, max_retries=0) as client:
                    return await SpeechToText(client, self._model).transcribe(bytes(pcm))
        except Exception:
            return ""
        finally:
            _timing.info("[timing] stt_stream elapsed_ms=%.1f mode=batch", (loop.time() - started) * 1000)

    async def abort(self) -> None:
        self._buffer = None
