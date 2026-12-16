"""OpenAI speech adapters for the device's 16 kHz mono PCM format."""

from __future__ import annotations

import asyncio
import math
import sys
import wave
from array import array
from collections import OrderedDict
from io import BytesIO
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai import AsyncOpenAI


SAMPLE_RATE = 16_000
SAMPLE_WIDTH = 2
_TTS_CACHE_SIZE = 64
# Very short clips ("Cancel.") were sometimes transcribed in another language; the prompt anchors them.
_STT_PROMPT = "Busy Beaver, a voice assistant that orders food on DoorDash. Short commands: cancel, stop, yes, repeat."
_TARGET_RMS = 0.2 * 32767  # about -14 dBFS
_MAX_GAIN = 4.0  # +12 dB
_KNEE = 0.5 * 32767  # the soft limiter starts at -6 dBFS


def _wav(pcm: bytes) -> bytes:
    """Wrap native-endian PCM in a WAV file."""
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return output.getvalue()


def _louder(samples: array) -> array:
    """Raise quiet TTS speech for the device's small speaker.

    OpenAI speech averages about -21 dBFS. Gain brings the average to about -14 dBFS (at most +12 dB),
    and a soft limiter rounds off peaks above half scale instead of clipping them.
    """
    if not samples:
        return samples
    rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
    gain = min(_MAX_GAIN, _TARGET_RMS / rms) if rms else 1.0
    if gain <= 1.0:
        return samples
    span = 32767 - _KNEE
    louder = array("h")
    for sample in samples:
        level = abs(sample * gain)
        if level > _KNEE:
            level = _KNEE + span * math.tanh((level - _KNEE) / span)
        louder.append(int(math.copysign(level, sample)))
    return louder


def _speech_wav(data: bytes) -> bytes:
    """Turn a TTS WAV into the device's 16 kHz mono WAV, made louder for its speaker."""
    return _wav(_louder(_device_samples(data)).tobytes())


def _device_samples(data: bytes) -> array:
    with wave.open(BytesIO(data), "rb") as wav:
        rate = wav.getframerate()
        channels = wav.getnchannels()
        if wav.getsampwidth() != SAMPLE_WIDTH or channels not in (1, 2):
            raise ValueError("Expected 16-bit mono or stereo PCM from TTS")
        pcm = wav.readframes(wav.getnframes())
        if not pcm or len(pcm) % (SAMPLE_WIDTH * channels):
            raise ValueError("TTS WAV contains invalid PCM frames")

    samples = array("h", pcm)
    if rate == SAMPLE_RATE and channels == 1:
        return samples
    if channels == 2:
        samples = array(
            "h", ((left + right) // 2 for left, right in zip(samples[::2], samples[1::2]))
        )

    count = max(1, round(len(samples) * SAMPLE_RATE / rate))
    output = array("h")
    for index in range(count):
        left, fraction = divmod(index * rate, SAMPLE_RATE)
        right = min(left + 1, len(samples) - 1)
        sample = samples[left] + (samples[right] - samples[left]) * fraction / SAMPLE_RATE
        output.append(round(sample))
    return output


class SpeechToText:
    def __init__(self, client: AsyncOpenAI, model: str = "gpt-transcribe"):
        self._client = client
        self._model = model

    async def transcribe(self, pcm: bytes) -> str:
        if sys.byteorder == "big":
            samples = array("h", pcm)
            samples.byteswap()
            pcm = samples.tobytes()
        result = await self._client.audio.transcriptions.create(
            file=("recording.wav", _wav(pcm), "audio/wav"),
            model=self._model,
            language="en",
            prompt=_STT_PROMPT,
        )
        return result.text


class TextToSpeech:
    def __init__(self, client: AsyncOpenAI, model: str = "tts-1", voice: str = "alloy"):
        self._client = client
        self._model = model
        self._voice = voice
        self._cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()

    async def synthesize(self, text: str) -> bytes:
        key = (self._voice, text)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached

        response = await self._client.audio.speech.create(
            input=text,
            model=self._model,
            voice=key[0],
            response_format="wav",
        )
        audio = await asyncio.to_thread(_speech_wav, await response.aread())
        self._cache[key] = audio
        self._cache.move_to_end(key)
        if len(self._cache) > _TTS_CACHE_SIZE:
            self._cache.popitem(last=False)
        return audio
