import asyncio
import math
import struct
import wave
from array import array
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from speech import SpeechToText, TextToSpeech, _device_samples, _louder, _speech_wav, _wav


def test_openai_transcription_wraps_pcm_and_sets_english():
    create = AsyncMock(return_value=SimpleNamespace(text="One burrito."))
    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))
    pcm = struct.pack("<3h", -2000, 0, 2000)

    assert asyncio.run(SpeechToText(client).transcribe(pcm)) == "One burrito."

    request = create.await_args.kwargs
    assert request["model"] == "gpt-transcribe"
    assert request["language"] == "en"
    assert "cancel" in request["prompt"]
    name, data, media_type = request["file"]
    assert (name, media_type) == ("recording.wav", "audio/wav")
    with wave.open(BytesIO(data)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
        assert wav.readframes(wav.getnframes()) == pcm


@pytest.mark.parametrize("channels", [1, 2])
def test_openai_speech_resamples_to_device_wav(channels):
    source = BytesIO()
    with wave.open(source, "wb") as wav:
        wav.setparams((channels, 2, 24000, 0, "NONE", "not compressed"))
        samples = [0, 2000, 4000, 6000, 8000, 10000]
        if channels == 2:
            samples = [sample + offset for sample in samples for offset in (-100, 100)]
        wav.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    response = SimpleNamespace(aread=AsyncMock(return_value=source.getvalue()))
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(audio=SimpleNamespace(speech=SimpleNamespace(create=create)))

    data = asyncio.run(TextToSpeech(client).synthesize("Cart ready."))

    create.assert_awaited_once_with(
        model="tts-1", voice="alloy", input="Cart ready.", response_format="wav"
    )
    with wave.open(BytesIO(data)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
        assert wav.getnframes() == 4
    assert tuple(_device_samples(source.getvalue())) == (0, 3000, 6000, 9000)


def _rms(samples):
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


def test_speech_is_made_louder_without_clipping():
    quiet = array("h", (round(2000 * math.sin(index / 8)) for index in range(16000)))
    spiky = array("h", [0] * 999 + [20000])
    loud = array("h", (32767 if index % 2 else -32767 for index in range(1000)))

    assert _rms(_louder(quiet)) > 3.5 * _rms(quiet)
    assert 16383 < max(map(abs, _louder(spiky))) <= 32767
    assert _louder(loud) == loud
    assert _louder(array("h", [0, 0])) == array("h", [0, 0])


def test_config_reads_speech_env_overrides(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv("STT_MODEL", "stt-override")
    monkeypatch.setenv("TTS_MODEL", "tts-override")
    monkeypatch.setenv("TTS_VOICE", "voice-override")
    monkeypatch.setenv("MAX_ORDER_TOTAL", "40")
    monkeypatch.setenv("PORT", "8787")
    monkeypatch.setenv("POLL_SECONDS", "1")

    cfg = config.load()

    assert (cfg.stt_model, cfg.tts_model, cfg.tts_voice) == (
        "stt-override", "tts-override", "voice-override"
    )


def test_speech_cache_keys_by_voice_and_text_and_evicts_least_recently_used():
    async def check():
        alloy = _wav(b"\x01\x00")
        nova = _wav(b"\x02\x00")
        loud_alloy, loud_nova = _speech_wav(alloy), _speech_wav(nova)

        async def respond(*, voice, **kwargs):
            return SimpleNamespace(aread=AsyncMock(return_value=alloy if voice == "alloy" else nova))

        create = AsyncMock(side_effect=respond)
        client = SimpleNamespace(audio=SimpleNamespace(speech=SimpleNamespace(create=create)))
        tts = TextToSpeech(client)
        line = "Hold the button to order, or say cancel."

        assert await tts.synthesize(line) == loud_alloy
        assert await tts.synthesize(line) == loud_alloy
        assert create.await_count == 1
        tts._voice = "nova"
        assert await tts.synthesize(line) == loud_nova
        assert create.await_count == 2
        tts._voice = "alloy"
        for index in range(62):
            await tts.synthesize(f"Other line {index}")
        assert create.await_count == 64

        assert await tts.synthesize(line) == loud_alloy
        await tts.synthesize("New line")
        assert await tts.synthesize(line) == loud_alloy
        assert create.await_count == 65
        tts._voice = "nova"
        assert await tts.synthesize(line) == loud_nova
        assert create.await_count == 66

    asyncio.run(check())
