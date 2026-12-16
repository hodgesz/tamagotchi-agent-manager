import asyncio
import logging
import re
from unittest.mock import AsyncMock, Mock, patch

import pytest

from speech import SpeechToText
from stt_stream import StreamingTranscriber


PCM = b"\x01\x00\x02\x00\x03\x00"


@pytest.fixture
def batch():
    speech = Mock(spec=SpeechToText)
    speech.transcribe.return_value = "File transcript."
    return speech


def test_finish_transcribes_buffered_feeds_and_logs_timing(batch, caplog):
    async def check():
        stream = StreamingTranscriber("test-key", fallback=batch)
        stream.feed(PCM[:2])
        await stream.start()
        stream.feed(PCM[2:4])
        stream.feed(PCM[4:])
        batch.transcribe.assert_not_called()

        assert await stream.finish() == "File transcript."
        batch.transcribe.assert_awaited_once_with(PCM)

    with caplog.at_level(logging.INFO, logger="beaver.timing"):
        asyncio.run(check())
    timing = [record.getMessage() for record in caplog.records if record.name == "beaver.timing"]
    assert len(timing) == 1
    assert re.fullmatch(r"\[timing\] stt_stream elapsed_ms=\d+\.\d mode=batch", timing[0])


def test_finish_uses_key_and_model_without_injected_transcriber():
    async def check():
        stream = StreamingTranscriber("test-key", model="custom-model")
        await stream.start()
        stream.feed(PCM)
        assert await stream.finish() == "One burrito."

    with patch("stt_stream.AsyncOpenAI") as openai:
        create = AsyncMock(return_value=Mock(text="One burrito."))
        client = openai.return_value.__aenter__.return_value
        client.audio.transcriptions.create = create
        asyncio.run(check())
        openai.assert_called_once()
        assert openai.call_args.kwargs["api_key"] == "test-key"
        create.assert_awaited_once()
        assert create.await_args.kwargs["model"] == "custom-model"


def test_empty_buffer_skips_transcription(batch):
    async def check():
        stream = StreamingTranscriber("test-key", fallback=batch)
        await stream.start()
        assert await stream.finish() == ""

    asyncio.run(check())
    batch.transcribe.assert_not_called()


def test_deadline_returns_empty_for_stalled_transcription(batch):
    async def stall(_pcm):
        await asyncio.Future()

    batch.transcribe.side_effect = stall

    async def check():
        stream = StreamingTranscriber("test-key", fallback=batch, deadline=0.01)
        await stream.start()
        stream.feed(PCM)
        assert await asyncio.wait_for(stream.finish(), timeout=1) == ""

    asyncio.run(check())
    batch.transcribe.assert_awaited_once_with(PCM)


def test_api_error_returns_empty(batch):
    batch.transcribe.side_effect = ConnectionError("offline")

    async def check():
        stream = StreamingTranscriber("test-key", fallback=batch)
        await stream.start()
        stream.feed(PCM)
        assert await stream.finish() == ""

    asyncio.run(check())
    batch.transcribe.assert_awaited_once_with(PCM)


def test_abort_drops_audio(batch):
    async def check():
        stream = StreamingTranscriber("test-key", fallback=batch)
        await stream.start()
        stream.feed(PCM)
        await stream.abort()
        stream.feed(PCM)
        assert await stream.finish() == ""

    asyncio.run(check())
    batch.transcribe.assert_not_called()
