#pragma once

#include <Arduino.h>

namespace audio {
using FrameSink = bool (*)(const uint8_t* pcm, size_t bytes);

void begin();
bool startRecording();
bool recording();
bool recordingAtCap();
int recordedLevel(uint32_t now);  // 0-100, or -1 without complete PCM blocks
uint8_t recordedPercent();  // how much of the 15 s a hold may last is used, 0-100 (shown while listening)
bool pollRecording(FrameSink send);
bool finishRecording(FrameSink send);
void discardRecording();

struct PcmChunk {
  PcmChunk* next;
  size_t samples;
  int16_t data[];
};

// These limits cover queued and in-flight allocations across all utterances.
PcmChunk* allocateChunk(size_t bytes);
void freeChunk(PcmChunk* chunk);

enum class Playback { Idle, Chime, Buffering, Speech, Failed };
bool playChime();
bool playBeep(bool twice = false);  // the cache beep: two soft falling notes, or that pair twice (cache_watch.py)
bool playMarimba(bool needsYou);
bool playYum();
void setVolume(const char* level);  // "high", "mid" or "low" (the control center's tile)
void stopMarimba();
bool startSpeech(bool chime);
// Transfers ownership of the entire chain to the output task.
void enqueuePcm(PcmChunk* first, PcmChunk* last, size_t samples);
void endSpeech();
// Idle after successful DMA drain. An output failure reports Failed until stopped.
Playback pollPlayback();
void stopPlayback();
}
