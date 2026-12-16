"""Benchmark the Busy Beaver voice stages. Run with the backend virtualenv."""

import argparse
import asyncio
import base64
import json
import re
import sys
import wave
from array import array
from dataclasses import asdict
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from statistics import median
from time import perf_counter

from openai import AsyncOpenAI
from websockets.asyncio.client import connect

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
from config import load
from llm import _PROMPT, _SUMMARY
from speech import TextToSpeech

RUNS = 3
TIMEOUT = 30
RESULTS = BACKEND / "bench" / "results"
RECORDINGS = BACKEND.parent / "run" / "recordings"  # Dec 15: keep local samples out of git.
REALTIME = "wss://api.openai.com/v1/realtime"
FILE_STT = ("gpt-4o-mini-transcribe", "gpt-transcribe")
LIVE_STT = ("gpt-live-transcribe", "gpt-realtime-whisper")
SUMMARY_MODELS = ("gpt-6-luna", "gpt-5.4-nano", "gpt-5.4-mini", "gpt-4.1-mini")
TTS_MODELS = ("gpt-4o-mini-tts", "tts-1")
REALTIME_MODELS = ("gpt-realtime-2.1-mini", "gpt-realtime-mini")
REALTIME_ASR = FILE_STT[0]
PCM_RATE = 24_000
PCM_FORMAT = {"type": "audio/pcm", "rate": PCM_RATE}
TRANSCRIPTION_EVENT = "conversation.item.input_audio_transcription."
FIELDS = ("kind", "total_text", "store", "eta", "items")
NUMBERS = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen".split()
NUMBER_WORDS = {str(i): word for i, word in enumerate(NUMBERS, 1)}
REFERENCES = {
    "rec-1": "A large pizza with peppers and corn. I also want a Lemon-Lime Soda delivered to home.",
    "rec-2": " ".join(NUMBERS[:12]),
    "rec-3": " ".join(NUMBERS),
}
LINES = {
    "cart": "One squash and pinto bean burrito from Demo Taqueria, "
            "$21.39 total, arriving in 30–40 min. Hold the button to order.",
    "dry-run": "Dry run: I'd have ordered from Demo Taqueria for $21.39. Nothing was sent.",
}


class BenchmarkError(Exception):
    def __init__(self, detail, metadata=None):
        super().__init__(detail)
        self.metadata = metadata or {}


def error_details(exc):
    # API error messages can echo credentials. Keep status and structured codes only.
    result = {"type": type(exc).__name__}
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    if status is not None:
        result["http_status"] = status
    metadata = {"code": getattr(exc, "code", None), "param": getattr(exc, "param", None)}
    if isinstance(exc, BenchmarkError):
        result["detail"] = str(exc)
        metadata.update(exc.metadata)
    result.update({key: metadata[key] for key in ("code", "param", "status") if metadata.get(key)})
    return result


def transcript_result(transcript, reference, total):
    def words(text):
        tokens = re.findall(r"[^\W_]+", re.sub(r"[’']", "", text.casefold()))
        return [NUMBER_WORDS.get(token, token) for token in tokens]

    expected, actual = words(reference), words(transcript)
    row = list(range(len(actual) + 1))
    for i, want in enumerate(expected, 1):
        previous, row = row, [i]
        for j, got in enumerate(actual, 1):
            row.append(min(previous[j] + 1, row[-1] + 1, previous[j - 1] + (want != got)))
    return {"total_s": total, "transcript": transcript, "word_errors": row[-1],
            "reference_words": len(expected), "wer": row[-1] / len(expected)}


def pcm_chunks(data):
    with wave.open(BytesIO(data), "rb") as wav:
        rate = wav.getframerate()
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or rate != 16_000:
            raise ValueError("Recordings must be mono 16 kHz PCM16 WAV files")
        source = array("h", wav.readframes(wav.getnframes()))
    if not source:
        raise ValueError("Empty recording")
    output = array("h")
    for i in range(round(len(source) * PCM_RATE / rate)):
        left, remainder = divmod(i * rate, PCM_RATE)
        right = min(left + 1, len(source) - 1)
        output.append(round(source[left] + (source[right] - source[left]) * remainder / PCM_RATE))
    if sys.byteorder == "big":
        output.byteswap()
    pcm = output.tobytes()
    chunk_size = PCM_RATE * 2 // 10  # Send 100 ms chunks at transport speed.
    return [base64.b64encode(pcm[i:i + chunk_size]).decode("ascii") for i in range(0, len(pcm), chunk_size)]


async def transcribe_file(client, model, filename, wav, reference):
    language = {"languages": ["en"]} if model == "gpt-transcribe" else {"language": "en"}
    start = perf_counter()
    result = await client.audio.transcriptions.create(
        model=model, file=(filename, wav, "audio/wav"), **language,
    )
    return transcript_result(result.text, reference, perf_counter() - start)


def summary_cases():
    for path in sorted((BACKEND / "tests" / "fixtures").glob("*.json")):
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if "turns" not in fixture:  # Dec 15: the runner's max-turns result shares this folder.
            continue
        for turn, groups in enumerate(fixture["turns"], 1):
            paragraphs = []
            for group, entry in enumerate(groups, 1):
                paragraphs.extend(entry["replies"])
                expected = {field: entry["summary"][field] for field in FIELDS}
                yield f"{path.stem} t{turn} g{group}", "\n".join(paragraphs), entry["replies"], expected
    doc = (BACKEND.parent / "docs" / "devindash-transcript.md").read_text(encoding="utf-8")
    cart = next(line.partition(":** ")[2] for line in doc.splitlines()
                if line.startswith("**Bot (cart):** "))
    yield "synthetic chat cart", cart, [cart], {
        "kind": "cart", "total_text": "$19.25", "store": "Demo Taqueria", "eta": None,
        "items": [{"name": "squash and pinto bean Regular Burrito", "quantity": 1}],
    }


def summary_value(field, value):
    def normalized(text):
        return " ".join(text.casefold().split())

    if field == "items":
        return sorted((normalized(item["name"]), item["quantity"]) for item in value)
    if field == "eta" and value is not None:
        return re.sub(r"\s*[-–—]\s*", "-", normalized(value))
    if field == "store" and value is not None:
        return normalized(value)
    return value


async def summarize(client, model, text, expected, effort):
    start = perf_counter()
    response = await client.chat.completions.create(
        model=model, messages=[{"role": "system", "content": _PROMPT}, {"role": "user", "content": text}],
        response_format={"type": "json_object"}, max_completion_tokens=500, **effort,
    )
    try:
        summary = _SUMMARY.validate_json(response.choices[0].message.content, strict=True, extra="forbid")
        summary.spoken = summary.spoken.strip()
        if not summary.spoken or len(re.split(r"[.!?]+[\"'’”)]*\s+", summary.spoken)) > 2:
            raise ValueError("Expected one or two spoken sentences")
    except (ValueError, IndexError) as exc:
        raise BenchmarkError("Reply failed the current summary validation") from exc
    total = perf_counter() - start
    actual = asdict(summary)
    matches = {field: summary_value(field, actual[field]) == summary_value(field, expected[field])
               for field in FIELDS}
    return {"total_s": total, "summary": actual, "matches": matches}


async def verbatim(text):
    return {"total_s": 0, "spoken": text,
            "quality": "Preserves the reply's wording and perspective, with no structured fields."}


async def speak(client, model, voice, line, mode):
    start = perf_counter()
    if mode == "buffered-wav":
        wav = await TextToSpeech(client, model=model, voice=voice).synthesize(line)
        return {"total_s": perf_counter() - start, "audio_bytes": len(wav)}

    first, size = None, 0
    async with client.audio.speech.with_streaming_response.create(
        model=model, voice=voice, input=line, response_format="pcm", stream_format="audio",
    ) as response:
        async for chunk in response.iter_bytes():
            if chunk and first is None:
                first = perf_counter() - start
            size += len(chunk)
        total = perf_counter() - start
    if first is None:
        raise BenchmarkError("Empty PCM stream")
    return {"total_s": total, "first_audio_s": first, "audio_bytes": size}


async def events(ws):
    while True:
        event = json.loads(await ws.recv())
        if event["type"] in ("error", TRANSCRIPTION_EVENT + "failed"):
            raise BenchmarkError(event["type"], event.get("error"))
        yield event


async def send(ws, event_type, **fields):
    await ws.send(json.dumps({"type": event_type, **fields}))


async def transcribe_buffer(ws, incoming, chunks, reference):
    start = perf_counter()
    for chunk in chunks:
        await send(ws, "input_audio_buffer.append", audio=chunk)
    await send(ws, "input_audio_buffer.commit")
    item_id, completed = None, {}
    async for event in incoming:
        kind = event["type"]
        if kind == "input_audio_buffer.committed":
            item_id = event["item_id"]
        elif kind == TRANSCRIPTION_EVENT + "completed":
            completed[event["item_id"]] = (event["transcript"], perf_counter() - start)
        if item_id in completed:
            transcript, total = completed[item_id]
            return transcript_result(transcript, reference, total)


async def speak_realtime(ws, incoming, line):
    start = perf_counter()
    await send(ws, "conversation.item.create", item={
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": line}],
    })
    await send(ws, "response.create", response={"output_modalities": ["audio"]})
    first, transcript = None, None
    async for event in incoming:
        kind = event["type"]
        if kind in ("response.output_audio.delta", "response.audio.delta"):
            if first is None and event.get("delta"):
                first = perf_counter() - start
        elif kind in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
            transcript = event.get("transcript")
        elif kind == "response.done":
            total = perf_counter() - start
            response = event["response"]
            if response.get("status") != "completed":
                details = response.get("status_details") or {}
                raise BenchmarkError("response.done without completion", {
                    **(details.get("error") or {}), "status": response.get("status"),
                })
            if first is None:
                raise BenchmarkError("Response completed without audio deltas")
            return {"total_s": total, "first_audio_s": first, "spoken_transcript": transcript}


async def realtime(key, model, *, chunks=None, reference=None, line=None, voice=None):
    transcription_only = model in LIVE_STT
    url = f"{REALTIME}?intent=transcription" if transcription_only else f"{REALTIME}?model={model}"
    session = {"type": "transcription" if transcription_only else "realtime"}
    if chunks is not None:
        asr = {"model": model if transcription_only else REALTIME_ASR}
        asr.update({"languages": ["en"]} if model == "gpt-live-transcribe" else {"language": "en"})
        session["audio"] = {"input": {"format": PCM_FORMAT, "transcription": asr, "turn_detection": None}}
    else:
        session["instructions"] = "Read the user's text aloud verbatim. Add no other words."
        session["audio"] = {"output": {"format": PCM_FORMAT, "voice": voice}}
    start = perf_counter()
    async with connect(url, additional_headers={"Authorization": f"Bearer {key}"},
                       open_timeout=TIMEOUT, close_timeout=TIMEOUT, ping_interval=None) as ws:
        incoming = events(ws)
        await send(ws, "session.update", session=session)
        async for event in incoming:
            if event["type"] in ("session.updated", "transcription_session.updated"):
                break
        setup = perf_counter() - start
        if chunks is None:
            result = await speak_realtime(ws, incoming, line)
        else:
            result = await transcribe_buffer(ws, incoming, chunks, reference)
        return {**result, "setup_s": setup}


async def measure(stage, mode, model, name, operation, *args, inputs, **kwargs):
    runs = []
    for run in range(1, RUNS + 1):
        start = perf_counter()
        try:
            async with asyncio.timeout(TIMEOUT):
                result = await operation(*args, **kwargs)
        except Exception as exc:
            result = {"error": error_details(exc), "elapsed_s": perf_counter() - start}
        runs.append({"run": run, **result})
    metrics = {}
    for field in ("total_s", "first_audio_s", "setup_s", "wer"):
        values = [run[field] for run in runs if field in run]
        if values:
            metrics[field] = {"median": median(values), "min": min(values)}
    return {"stage": stage, "mode": mode, "model": model, "input": name,
            "inputs": inputs, "runs": runs, "metrics": metrics}


def write_reports(cases, voice):
    report = {"generated_at": datetime.now(timezone.utc).isoformat(), "runs_per_case": RUNS,
              "timeout_s": TIMEOUT, "voice": voice, "cases": cases}
    table = [
        "# Busy Beaver voice-stage latency", "",
        "Timings are median / min over successful trials. Realtime total starts after session setup "
        "and includes sending the input. Recorded audio is uploaded without playback pacing. "
        "Buffered WAV total includes resampling to 16 kHz. JSON contains individual trials and errors.", "",
        "| Stage | Mode | Model | Input | OK | Total (s) | First audio (s) | WS setup (s) | Quality |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for case in cases:
        metrics = case["metrics"]
        successful = [run for run in case["runs"] if "error" not in run]
        times = [f"{metrics[key]['median']:.3f} / {metrics[key]['min']:.3f}" if key in metrics else "—"
                 for key in ("total_s", "first_audio_s", "setup_s")]
        quality = "—"
        if "wer" in metrics:
            quality = f"WER {metrics['wer']['median']:.1%} / {metrics['wer']['min']:.1%}"
        elif successful and "matches" in successful[0]:
            matches = sum(all(run["matches"].values()) for run in successful)
            quality = f"{matches}/{len(successful)} matched all five fields"
        elif successful and "quality" in successful[0]:
            quality = successful[0]["quality"]
        row = [case[key] for key in ("stage", "mode", "model", "input")]
        table.append("| " + " | ".join([*row, f"{len(successful)}/{RUNS}", *times, quality]) + " |")
    RESULTS.mkdir(parents=True, exist_ok=True)
    details = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    (RESULTS / "latency.json").write_text(details + "\n", encoding="utf-8")
    (RESULTS / "latency.md").write_text("\n".join(table) + "\n", encoding="utf-8")


async def main(recordings):
    config = load()
    key, voice = config.openai_api_key, config.tts_voice
    if not key:
        raise SystemExit("OPENAI_API_KEY is required")
    wavs = {name: (recordings / f"{name}.wav").read_bytes() for name in REFERENCES}
    chunks = {name: pcm_chunks(wav) for name, wav in wavs.items()}
    summaries = list(summary_cases())
    cases = []
    async with AsyncOpenAI(api_key=key, timeout=TIMEOUT, max_retries=0) as client:
        for name, reference in REFERENCES.items():
            inputs = {"reference": reference}
            for model in FILE_STT:
                cases.append(await measure("STT", "file", model, name, transcribe_file,
                                           client, model, f"{name}.wav", wavs[name], reference,
                                           inputs=inputs))
            for model in LIVE_STT:
                cases.append(await measure("STT", "transcription websocket", model, name, realtime,
                                           key, model, chunks=chunks[name], reference=reference,
                                           inputs=inputs))
        for name, text, latest, expected in summaries:
            for model in SUMMARY_MODELS:
                effort = {} if model == "gpt-4.1-mini" else {"reasoning_effort": "none"}
                cases.append(await measure("Summary", "chat completions", model, name, summarize,
                                           client, model, text, expected, effort,
                                           inputs={"text": text, "expected": expected, **effort}))
            if (len(latest) == 1 and len(latest[0].split()) <= 25 and expected["kind"] != "cart"
                    and not any(expected[field] for field in FIELDS[1:])):
                cases.append(await measure("Summary", "verbatim", "none", name, verbatim,
                                           latest[0], inputs={"text": latest[0]}))
        for model in TTS_MODELS:
            for name, line in LINES.items():
                for mode in ("streaming-pcm", "buffered-wav"):
                    cases.append(await measure("TTS", mode, model, name, speak,
                                               client, model, voice, line, mode, inputs={"text": line}))
    for model in REALTIME_MODELS:
        line, reference = LINES["cart"], REFERENCES["rec-1"]
        cases.append(await measure("Realtime", "text to audio", model, "cart", realtime,
                                   key, model, line=line, voice=voice, inputs={"text": line}))
        cases.append(await measure("Realtime", "audio to transcript", model, "rec-1", realtime,
                                   key, model, chunks=chunks["rec-1"], reference=reference,
                                   inputs={"reference": reference, "transcription_model": REALTIME_ASR}))
    write_reports(cases, voice)
    print(f"Wrote latency.json and latency.md to {RESULTS}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recordings-dir", type=Path, default=RECORDINGS,
                        help="Directory with rec-1.wav through rec-3.wav matching REFERENCES (default: run/recordings)")
    asyncio.run(main(parser.parse_args().recordings_dir))
