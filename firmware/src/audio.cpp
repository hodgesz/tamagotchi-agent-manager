#include "audio.h"

#include <M5Unified.h>
#include <algorithm>
#include <atomic>
#include <cmath>
#include <driver/i2s_std.h>
#include <esp_heap_caps.h>

namespace {
constexpr uint32_t kSampleRate = 16000;
constexpr size_t kBlockSamples = kSampleRate / 50;  // 20 ms, also the minimum wire frame.
constexpr size_t kFrameBlocks = 5;
constexpr size_t kRingBlocks = 50;  // One second of slack for Wi-Fi and display updates.
constexpr size_t kMaxBlocks = 15 * kSampleRate / kBlockSamples;
constexpr size_t kMaxQueuedBytes = 2 * 1024 * 1024;
constexpr size_t kMaxChunks = 1024;
constexpr size_t kDmaSamples = kSampleRate / 100;
constexpr size_t kDmaDescriptors = 4;
constexpr size_t kStartSamples = 150 * kSampleRate / 1000;
constexpr size_t kRefillSamples = 100 * kSampleRate / 1000;

int16_t* micRing = nullptr;
int16_t discardBlock[kBlockSamples];
std::atomic<size_t> captured{0};
std::atomic<size_t> capturedOrDropped{0};
std::atomic<size_t> sent{0};
std::atomic<bool> stoppingMic{true};
std::atomic<bool> captureFailed{false};
bool micRunning = false;
// Dec 16: only the consumer reads these samples, before the mic can reuse the block.
int peak = -1, level = -1;
uint32_t levelAt = 0;

void measure(const int16_t* block) {
  int32_t sum = 0;
  for (size_t i = 0; i < kBlockSamples; i += 8) sum += abs(static_cast<int32_t>(block[i]));
  peak = std::max<int>(peak, sum / (kBlockSamples / 8));
}

TaskHandle_t speakerTask = nullptr;
std::atomic<audio::Playback> output{audio::Playback::Idle};
std::atomic<bool> stopRequested{false};
// The control center's volume (Dec 15): everything the speaker plays is scaled, in 1/256ths (256: as loud as before).
std::atomic<int32_t> gain{256};
enum class OutputKind { Speech, AlertSpeech, Chime, Beep, DoubleBeep, Done, NeedsYou, Yum };
OutputKind kind = OutputKind::Speech;
portMUX_TYPE queueLock = portMUX_INITIALIZER_UNLOCKED;
audio::PcmChunk* head = nullptr;
audio::PcmChunk* tail = nullptr;
size_t queuedSamples = 0;
bool ended = false;
std::atomic<size_t> allocatedBytes{0};
std::atomic<size_t> allocatedChunks{0};

int16_t* micBlock(size_t sequence) {
  return micRing + (sequence % kRingBlocks) * kBlockSamples;
}

void micBufferReady(void*, void* data, size_t) {
  if (data != discardBlock) captured.fetch_add(1);
  if (capturedOrDropped.fetch_add(1) + 1 == kMaxBlocks || stoppingMic.load()) return;
  const size_t next = captured.load();
  // Keep sampling time even when the socket consumer falls a whole ring behind.
  int16_t* block = next - sent.load() >= kRingBlocks ? discardBlock : micBlock(next);
  if (!M5.Mic.record(block, kBlockSamples) && !stoppingMic.load()) captureFailed.store(true);
}

void stopMic() {
  if (!micRunning) return;
  stoppingMic.store(true);
  M5.Mic.end();
  micRunning = false;
  peak = level = -1;
}

bool sendFrames(audio::FrameSink send, bool flush) {
  size_t first = sent.load();
  const size_t end = captured.load();
  while (end - first >= kFrameBlocks || (flush && first < end)) {
    const size_t blocks = std::min({kFrameBlocks, end - first, kRingBlocks - first % kRingBlocks});
    const auto* pcm = reinterpret_cast<const uint8_t*>(micBlock(first));
    if (!send(pcm, blocks * kBlockSamples * sizeof(int16_t))) return false;
    if (micRunning) {
      for (size_t i = 0; i < blocks; ++i) measure(micBlock(first + i));
    }
    first += blocks;
    sent.store(first);  // Only now can the capture task reuse these samples.
  }
  return true;
}

// M5Unified 0.3.0's mixer releases a request even if its I2S enable/write
// failed. Own TX here so a cart acknowledgement depends on checked writes.
bool amplifierRegister(uint8_t reg, uint16_t value) {
  const uint8_t bytes[] = {static_cast<uint8_t>(value >> 8), static_cast<uint8_t>(value)};
  return M5.In_I2C.writeRegister(0x36, reg, bytes, sizeof(bytes), 400000);
}

constexpr size_t kNoteStep = 80 * kSampleRate / 1000;
constexpr size_t kMarimbaSamples = 2 * kNoteStep + kSampleRate / 2;
constexpr size_t kYumSamples = (140 + 320) * kSampleRate / 1000;
constexpr auto kTuneCaps = MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT;
const int16_t* yum = nullptr;

int16_t* finishTune(float* mix, size_t samples, float level) {
  float peak = 0;
  for (size_t i = 0; i < samples; ++i) peak = std::max(peak, fabsf(mix[i]));
  auto* pcm = static_cast<int16_t*>(heap_caps_malloc(samples * sizeof(int16_t), kTuneCaps));
  if (pcm) {
    const float scale = level * INT16_MAX / peak;
    for (size_t i = 0; i < samples; ++i) pcm[i] = static_cast<int16_t>(mix[i] * scale);
  }
  free(mix);
  return pcm;
}

// Only the speaker task builds these, once per tune. Keep the mix off its 4 KB stack.
const int16_t* marimba(bool needsYou) {
  static int16_t* tunes[2] = {};
  int16_t*& pcm = tunes[needsYou];
  if (pcm) return pcm;

  auto* mix = static_cast<float*>(heap_caps_calloc(kMarimbaSamples, sizeof(float), kTuneCaps));
  if (!mix) return nullptr;
  constexpr float notes[] = {1046.5f, 1318.5f, 1568.0f, 2093.0f};  // C6 E6 G6, or E6 G6 C7
  constexpr size_t attack = 4 * kSampleRate / 1000;
  for (size_t n = 0; n < 3; ++n) {
    const float step = notes[n + needsYou] * TWO_PI / kSampleRate;
    const float decay = n == 2 ? 10.0f : 14.0f;
    const size_t length = (n == 2 ? 500 : 400) * kSampleRate / 1000;
    for (size_t i = 0; i < length; ++i) {
      const float phase = i * step;
      const float envelope = std::min(1.0f, float(i) / attack) * expf(-decay * i / kSampleRate);
      mix[n * kNoteStep + i] += envelope * (sinf(phase) + 0.25f * sinf(4 * phase));
    }
  }
  pcm = finishTune(mix, kMarimbaSamples, 0.45f);
  return pcm;
}

// Build at boot so the first attack can land on the belly pat (Dec 15).
const int16_t* makeYum() {
  auto* mix = static_cast<float*>(heap_caps_calloc(kYumSamples, sizeof(float), kTuneCaps));
  if (!mix) return nullptr;
  constexpr size_t ms = kSampleRate / 1000;
  constexpr double c = 1046.5, e = 1318.5;
  const auto note = [mix](size_t offset, size_t length, double decay, double level, bool glide) {
    double phase = 0;
    for (size_t i = 0; i < length; ++i) {
      const double edge = std::min({1.0, double(i) / (4 * ms), double(length - i - 1) / (5 * ms)});
      const double env = edge * exp(-decay * i / kSampleRate);
      mix[offset + i] += (sin(phase) + 0.25 * sin(4 * phase)) * env * level;
      const double hz = glide ? c + (e - c) * std::min(1.0, double(i) / (35 * ms)) : c;
      phase += TWO_PI * hz / kSampleRate;
    }
  };
  note(0, 225 * ms, 19, 1, true);
  note(140 * ms, 320 * ms, 15, 0.94, false);
  return finishTune(mix, kYumSamples, 0.16f);
}

class SpeakerTx {
 public:
  bool open() {
    const auto pins = M5.Speaker.config();
    i2s_chan_config_t channel = I2S_CHANNEL_DEFAULT_CONFIG(pins.i2s_port, I2S_ROLE_MASTER);
    channel.dma_desc_num = kDmaDescriptors;
    channel.dma_frame_num = kDmaSamples;
    channel.auto_clear_after_cb = true;
    i2s_std_config_t config{};
    config.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(kSampleRate);
    config.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO);
    config.gpio_cfg.bclk = static_cast<gpio_num_t>(pins.pin_bck);
    config.gpio_cfg.ws = static_cast<gpio_num_t>(pins.pin_ws);
    config.gpio_cfg.dout = static_cast<gpio_num_t>(pins.pin_data_out);
    config.gpio_cfg.mclk = config.gpio_cfg.din = I2S_GPIO_UNUSED;
    i2s_chan_info_t info{};
    if (i2s_new_channel(&channel, &tx, nullptr) != ESP_OK ||
        i2s_channel_init_std_mode(tx, &config) != ESP_OK ||
        i2s_channel_get_info(tx, &info) != ESP_OK) return false;
    blockSamples = info.total_dma_buf_size / kDmaDescriptors / sizeof(int16_t);
    if (!blockSamples || blockSamples > sizeof(block) / sizeof(block[0]) ||
        i2s_channel_enable(tx) != ESP_OK) return false;
    enabled = true;
    // CoreS3-SE AW9523 speaker enable and AW88298 setup, matching M5Unified's
    // CoreS3 sequence at 16 kHz and 16-bit I2S.
    return M5.In_I2C.bitOn(0x58, 0x02, 0x04, 400000) &&
           amplifierRegister(0x61, 0x0673) && amplifierRegister(0x04, 0x4040) &&
           amplifierRegister(0x05, 0x0008) && amplifierRegister(0x06, 0x14C3) &&
           amplifierRegister(0x0C, 0x0064);
  }

  ~SpeakerTx() {
    if (enabled) {
      amplifierRegister(0x04, 0x4000);
      M5.In_I2C.bitOff(0x58, 0x02, 0x04, 400000);
      i2s_channel_disable(tx);
    }
    if (tx) i2s_del_channel(tx);
  }

  bool write(const int16_t* data, size_t count, bool speech = false) {
    while (count && !stopRequested.load()) {
      const size_t samples = std::min(count, blockSamples - buffered);
      // Match the CoreS3 mixer's approximately 0.5 speech gain at volume 255.
      const int32_t scale = gain.load() / (speech ? 2 : 1);
      for (size_t i = 0; i < samples; ++i) block[buffered + i] = static_cast<int16_t>(data[i] * scale / 256);
      buffered += samples;
      if (buffered == blockSamples && !flushBlock()) return false;
      data += samples;
      count -= samples;
    }
    return count == 0;
  }

  bool chime() {
    int16_t tone[kDmaSamples];
    constexpr size_t duration = 120 * kSampleRate / 1000;
    for (size_t i = 0; i < duration; i += kDmaSamples) {
      for (size_t j = 0; j < kDmaSamples; ++j) {
        tone[j] = static_cast<int16_t>(1000 * sinf((i + j) * (660 * TWO_PI / kSampleRate)));
      }
      if (!write(tone, kDmaSamples)) return false;
    }
    return true;
  }

  // The cache beep (backend/cache_watch.py): two short, soft, falling notes, so it never sounds like the "finished"
  // chime. Each note fades in and out over 5 ms: no clicks.
  bool beep(int times) {
    int16_t tone[kDmaSamples];
    constexpr size_t note = 70 * kSampleRate / 1000, gap = 50 * kSampleRate / 1000, fade = 5 * kSampleRate / 1000;
    constexpr float freqs[4] = {990.0f, 740.0f, 990.0f, 740.0f};  // twice: the pair again after a short gap
    for (int n = 0; n < 2 * times; ++n) {
      const float freq = freqs[n];
      if (n == 2) {  // between the two beeps: 150 ms of silence
        std::fill(tone, tone + kDmaSamples, 0);
        for (size_t i = 0; i < 150 * kSampleRate / 1000; i += kDmaSamples) {
          if (!write(tone, kDmaSamples)) return false;
        }
      }
      for (size_t i = 0; i < note + gap; i += kDmaSamples) {
        for (size_t j = 0; j < kDmaSamples; ++j) {
          const size_t k = i + j;
          const float edge = k < note ? static_cast<float>(k < note - k ? k : note - k) / fade : 0.0f;
          const float amp = 600.0f * (edge < 1.0f ? edge : 1.0f);
          tone[j] = static_cast<int16_t>(amp * sinf(k * (freq * TWO_PI / kSampleRate)));
        }
        if (!write(tone, kDmaSamples)) return false;
      }
    }
    return true;
  }

  bool flushBlock() {
    if (!buffered) return true;
    // Never leave a partial driver descriptor live across an input gap.
    std::fill(block + buffered, block + blockSamples, 0);
    const size_t bytes = blockSamples * sizeof(block[0]);
    size_t written = 0;
    buffered = 0;
    return !stopRequested.load() &&
           i2s_channel_write(tx, block, bytes, &written, 100) == ESP_OK && written == bytes;
  }

  bool drain() {
    if (!flushBlock()) return false;
    std::fill_n(block, blockSamples, 0);
    // Filling more than the entire TX ring requires the last PCM descriptor
    // to have retired on the wire.
    for (size_t i = 0; i <= kDmaDescriptors; ++i) {
      buffered = blockSamples;
      if (!flushBlock()) return false;
    }
    return true;
  }

 private:
  i2s_chan_handle_t tx = nullptr;
  int16_t block[kDmaSamples * 2];
  size_t blockSamples = 0;
  size_t buffered = 0;
  bool enabled = false;
};

bool playSession() {
  SpeakerTx speaker;
  if (kind == OutputKind::Yum) return speaker.open() && speaker.write(yum, kYumSamples) && speaker.drain();
  if (kind == OutputKind::Done || kind == OutputKind::NeedsYou) {
    const int16_t* pcm = marimba(kind == OutputKind::NeedsYou);
    // The 0.45 peak was auditioned through the speech path, including its half gain.
    return pcm && !stopRequested.load() && speaker.open() && speaker.write(pcm, kMarimbaSamples, true) && speaker.drain();
  }
  if (kind == OutputKind::Chime) return speaker.open() && speaker.chime() && speaker.drain();
  if (kind == OutputKind::Beep || kind == OutputKind::DoubleBeep) {
    return speaker.open() && speaker.beep(kind == OutputKind::DoubleBeep ? 2 : 1) && speaker.drain();
  }
  bool started = false;
  size_t threshold = kStartSamples;
  while (!stopRequested.load()) {
    audio::PcmChunk* chunk = nullptr;
    portENTER_CRITICAL(&queueLock);
    const bool finished = ended && !head;
    if (head && (ended || queuedSamples >= threshold)) {
      chunk = head;
      head = chunk->next;
      if (!head) tail = nullptr;
      queuedSamples -= chunk->samples;
    }
    portEXIT_CRITICAL(&queueLock);
    if (finished) return started && speaker.drain();
    if (!chunk) {
      // Input starvation starts as soon as our PCM is exhausted, even with
      // previous samples still in DMA. A short ended tail always gets played.
      if (started) threshold = kRefillSamples;
      output.store(audio::Playback::Buffering);
      if (!speaker.flushBlock()) return false;
      ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
      continue;
    }

    bool ok = true;
    if (!started) {
      ok = speaker.open();
      if (ok && kind == OutputKind::AlertSpeech) {
        output.store(audio::Playback::Chime);
        ok = speaker.chime();
      }
    }
    if (ok) {
      output.store(audio::Playback::Speech);
      ok = speaker.write(chunk->data, chunk->samples, true);
    }
    audio::freeChunk(chunk);
    if (!ok) return false;
    started = true;
    threshold = 0;
  }
  return false;
}

bool playbackActive(audio::Playback status) {
  return status != audio::Playback::Idle && status != audio::Playback::Failed;
}

void speakerLoop(void*) {
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    if (!playbackActive(output.load())) continue;
    const bool ok = playSession();
    if (!ok && !stopRequested.load()) Serial.println("[bb] speaker playback failed");
    output.store(ok || stopRequested.load() ? audio::Playback::Idle : audio::Playback::Failed);
  }
}

bool startOutput(OutputKind request) {
  if (!speakerTask || micRunning || output.load() != audio::Playback::Idle) return false;
  kind = request;
  ended = false;
  stopRequested.store(false);
  const bool speech = kind == OutputKind::Speech || kind == OutputKind::AlertSpeech;
  output.store(speech ? audio::Playback::Buffering : audio::Playback::Chime);
  xTaskNotifyGive(speakerTask);
  return true;
}
}  // namespace

void audio::begin() {
  M5.Mic.end();
  M5.Speaker.end();
  micRing = static_cast<int16_t*>(heap_caps_malloc(
      kRingBlocks * kBlockSamples * sizeof(int16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  M5.Mic.setSampleRate(kSampleRate);
  M5.Mic.setBufferReleaseCallback(nullptr, micBufferReady);
  if (!micRing) Serial.println("[bb] microphone PSRAM allocation failed");
  yum = makeYum();
  if (!yum) Serial.println("[bb] Yum PSRAM allocation failed");
  if (xTaskCreate(speakerLoop, "bb_speaker", 4096, nullptr, 2, &speakerTask) != pdPASS) {
    Serial.println("[bb] speaker task allocation failed");
  }
}

bool audio::startRecording() {
  stopPlayback();
  if (!micRing || micRunning) return false;
  peak = level = -1;
  levelAt = millis();
  captured.store(0);
  capturedOrDropped.store(0);
  sent.store(0);
  captureFailed.store(false);
  stoppingMic.store(false);
  if (!M5.Mic.begin()) return false;
  micRunning = true;
  if (M5.Mic.record(micBlock(0), kBlockSamples)) return true;
  stopMic();
  return false;
}

bool audio::recording() {
  return micRunning;
}

int audio::recordedLevel(uint32_t now) {
  if (!micRunning) return -1;
  if (now - levelAt >= 150) {
    levelAt = now;
    const int sample = std::clamp(peak - 128, 0, 4096 - 128) * 100 / (4096 - 128);
    level = peak < 0 ? -1 : std::max(sample, level * 3 / 4);
    peak = -1;
  }
  return level;
}

uint8_t audio::recordedPercent() {
  if (!micRunning) return 0;
  return static_cast<uint8_t>(std::min<size_t>(100, capturedOrDropped.load() * 100 / kMaxBlocks));
}

bool audio::recordingAtCap() {
  return micRunning && capturedOrDropped.load() == kMaxBlocks;
}

bool audio::pollRecording(FrameSink send) {
  return !micRunning || (!captureFailed.load() && sendFrames(send, false));
}

bool audio::finishRecording(FrameSink send) {
  stopMic();
  return !captureFailed.load() && captured.load() > 0 && sendFrames(send, true);
}

void audio::discardRecording() {
  stopMic();
}

audio::PcmChunk* audio::allocateChunk(size_t bytes) {
  // Main is the only allocator. The speaker can only decrease these counters.
  if (!bytes || bytes % sizeof(int16_t) || allocatedChunks.load() >= kMaxChunks ||
      bytes > kMaxQueuedBytes - sizeof(PcmChunk) ||
      sizeof(PcmChunk) + bytes > kMaxQueuedBytes - allocatedBytes.load()) return nullptr;
  auto* chunk = static_cast<PcmChunk*>(heap_caps_malloc(
      sizeof(PcmChunk) + bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
  if (chunk) {
    allocatedBytes.fetch_add(sizeof(PcmChunk) + bytes);
    allocatedChunks.fetch_add(1);
    chunk->next = nullptr;
    chunk->samples = bytes / sizeof(int16_t);
  }
  return chunk;
}

void audio::freeChunk(PcmChunk* chunk) {
  const size_t bytes = sizeof(PcmChunk) + chunk->samples * sizeof(int16_t);
  free(chunk);
  allocatedBytes.fetch_sub(bytes);
  allocatedChunks.fetch_sub(1);
}

bool audio::playChime() {
  return startOutput(OutputKind::Chime);
}

bool audio::playBeep(bool twice) {
  return startOutput(twice ? OutputKind::DoubleBeep : OutputKind::Beep);
}

bool audio::playMarimba(bool needsYou) {
  return startOutput(needsYou ? OutputKind::NeedsYou : OutputKind::Done);
}

void audio::setVolume(const char* level) {
  // Each step about 7 dB quieter: mid for a quiet room, low for a meeting.
  gain.store(strcmp(level, "low") == 0 ? 51 : strcmp(level, "mid") == 0 ? 115 : 256);
}

bool audio::playYum() {
  return yum && startOutput(OutputKind::Yum);
}

void audio::stopMarimba() {
  if (kind == OutputKind::Done || kind == OutputKind::NeedsYou || kind == OutputKind::Yum) stopRequested.store(true);
}

bool audio::startSpeech(bool chime) {
  return startOutput(chime ? OutputKind::AlertSpeech : OutputKind::Speech);
}

void audio::enqueuePcm(PcmChunk* first, PcmChunk* last, size_t samples) {
  portENTER_CRITICAL(&queueLock);
  if (tail) tail->next = first;
  else head = first;
  tail = last;
  queuedSamples += samples;
  portEXIT_CRITICAL(&queueLock);
  xTaskNotifyGive(speakerTask);
}

void audio::endSpeech() {
  portENTER_CRITICAL(&queueLock);
  ended = true;
  portEXIT_CRITICAL(&queueLock);
  xTaskNotifyGive(speakerTask);
}

audio::Playback audio::pollPlayback() {
  return output.load();
}

void audio::stopPlayback() {
  if (playbackActive(output.load())) {
    stopRequested.store(true);
    xTaskNotifyGive(speakerTask);
    // Never wait forever (Dec 2: the whole loop froze once while Wi-Fi still answered): after 500 ms, go on and say so.
    const uint32_t since = millis();
    while (playbackActive(output.load()) && millis() - since < 500) vTaskDelay(1);
    if (playbackActive(output.load())) {
      Serial.println("[bb] speaker task did not stop in 500 ms");
      return;  // its chunks stay queued; the next stop tries again
    }
  }
  // The task no longer owns any chunks or touches I2S. The microphone can
  // take the shared pins after this call returns.
  while (head) {
    auto* chunk = head;
    head = chunk->next;
    freeChunk(chunk);
  }
  tail = nullptr;
  queuedSamples = 0;
  output.store(Playback::Idle);
}
