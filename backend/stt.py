"""Speech to text for the lab (OpenAI), with guards against the model's two known failure modes on short or unclear
clips: echoing its own prompt back as if you had said it, and answering in another script altogether.

The repo's SpeechToText is built for DoorDash orders (its prompt names DoorDash); the beaver now mostly hears agent
commands, so the lab uses its own prompt with the words it needs to recognize. Language: BEAVER_STT_LANGUAGE
(default "en"; empty lets the model detect it).
"""
from __future__ import annotations

import logging
import re
import sys
import unicodedata
from array import array

from speech import _wav  # the repo's 16 kHz mono WAV wrapper, unchanged

log = logging.getLogger("beaver.watch")

# The agents come first: a prompt that began with a task starter would itself read as a task if it were echoed.
# Voice tasks add the mode verbs and the repo aliases of targets.json.
PROMPT = ("Claude Code, Codex, Devin. Yes. No. Repeat. Focus on. Focus off. Mute. Unmute. What did I miss? New task: investigate, "
          "report, fix. Stop task. webapp, backend, crawler, mail service, search API, busy beaver, usage monitor, "
          "sandbox. Reorder my usual lunch. Reorder food. DevinDash. Not now.")  # "Reorder" was heard as
# "Here are" (Dec 4): the food words the beaver uses now replace the old burrito line.


ECHO_WORDS = 8  # every spoken command is shorter than this


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _spans_prompt_sentences(said: list[str], prompt: str) -> bool:
    """Whether the words are a contiguous run of the prompt that crosses a sentence end."""
    if len(said) < 2:
        return False
    words, sentence = [], []
    for n, part in enumerate(re.split(r"[.?!]", prompt)):
        for w in _words(part):
            words.append(w)
            sentence.append(n)
    size = len(said)
    for i in range(len(words) - size + 1):
        if words[i:i + size] == said and sentence[i] != sentence[i + size - 1]:
            return True
    return False


def clean_transcript(text: str, prompt: str = PROMPT, language: str = "en") -> str:
    """The transcript, or "" when it is the prompt echoed back or, for English, mostly another script."""
    text = " ".join((text or "").split())
    if not text:
        return ""
    said, hint = _words(text), set(_words(prompt))
    # An echo is a long stretch of the prompt. A command is short and may be one of the prompt's own phrases
    # ("What did I miss?", "I want a burrito", "New task: fix the backend"), so it must get through.
    if len(said) >= ECHO_WORDS and sum(w in hint for w in said) / len(said) >= 0.8:
        return ""  # the prompt, or most of it, came back instead of speech
    if _spans_prompt_sentences(said, prompt):
        return ""  # a run of the prompt across two or more of its sentences: "Yes. No. Repeat." is not a command
    if language == "en":
        letters = [c for c in text if c.isalpha()]
        latin = sum("LATIN" in unicodedata.name(c, "") for c in letters)
        if letters and latin / len(letters) < 0.8:
            return ""  # Cyrillic, CJK and the like: the model misheard, it is not an English command
    return text


class LabSpeechToText:
    def __init__(self, client, model: str = "gpt-transcribe", language: str = "en", prompt: str = PROMPT):
        self._client = client
        self._model = model
        self._language = language
        self._prompt = prompt

    async def transcribe(self, pcm: bytes) -> str:
        if sys.byteorder == "big":
            samples = array("h", pcm)
            samples.byteswap()
            pcm = samples.tobytes()
        extra = {"language": self._language} if self._language else {}
        result = await self._client.audio.transcriptions.create(
            file=("recording.wav", _wav(pcm), "audio/wav"), model=self._model, prompt=self._prompt, **extra)
        cleaned = clean_transcript(result.text, self._prompt, self._language)
        if result.text and not cleaned:
            log.info("speech-to-text dropped %r", result.text[:120])  # local log only: why a hold came back empty
        return cleaned
