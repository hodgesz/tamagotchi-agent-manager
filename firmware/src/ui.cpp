#include "ui.h"
#include "audio.h"

#include <M5Unified.h>
#include <algorithm>
#include <optional>

#include "ds.h"
#include "logos.h"
#include "net.h"
#include "ui_kit.h"

namespace ui {
bool cartCut = false;
}  // namespace ui

#ifdef BEAVER_DEV_CONSOLE
namespace ui {
bool demo = false;
}  // namespace ui

namespace {
uint32_t tapMarkAt = 0;
int tapMarkX = 0, tapMarkY = 0;
constexpr uint32_t kTapMarkMs = 700;
}  // namespace

void ui::markTap(int x, int y) {
  tapMarkAt = millis() | 1;  // never 0: 0 means no ring
  tapMarkX = x;
  tapMarkY = y;
}

bool ui::tapMarkShown(uint32_t now) { return tapMarkAt && now - tapMarkAt < kTapMarkMs; }
#endif

namespace {
constexpr int kWidth = 320;
constexpr int kHeight = 240;
static_assert(ui::kBeaver.width * 48 == ui::kBeaver.height * 64, "The 64x48 artwork keeps its 4:3 shape");
constexpr uint32_t kFrameMs = 125;
constexpr uint32_t kBlinkFrames = 32;
constexpr uint32_t kDeltaMs = 1500, kListMs = 30000, kFedMs = 2000;
constexpr uint32_t kFedFlashMs = 250;
constexpr int kPatPeak = 7;
constexpr uint32_t kPatMs = (24 + 1) * kFrameMs;  // keep frame 24 at 3 s for one tick (Dec 15)
constexpr uint32_t kDimMs = 60000;
constexpr uint8_t kBrightness = 140;
constexpr uint8_t kDimBrightness = 22;

// Keep the logical pixel coordinates and colors in sync with web/app.js draw().
constexpr uint32_t kFur = 0x8A5A35;
constexpr uint32_t kDarkFur = 0x5B3A22;
constexpr uint32_t kBelly = 0xDDB98E;
constexpr uint32_t kTooth = 0xF6A23A;
constexpr uint32_t kDarkTooth = 0xE48A22;
constexpr uint32_t kNose = 0x2A1A12;
constexpr uint32_t kWhite = 0xFFF8EC;
constexpr uint32_t kLog = 0xA9743F;
constexpr uint32_t kDarkLog = 0x74491F;
constexpr uint32_t kLightLog = 0xC08A52;
constexpr uint32_t kCartBackground = 0x242028;
constexpr uint32_t kCartLine = 0x895F39;
constexpr uint32_t kSecondaryText = 0xD5CBC8;

M5Canvas canvas(&M5.Display);

enum class Layout { Other, Face, List, MacAsleep };
Layout shownLayout = Layout::Other;  // hit-test the frame the finger landed on (Dec 15)
constexpr ui::Box kLunch{0, 182, kWidth, 40};
// The caption ends at the meal row or, without a meal, just above the page dots.
constexpr ui::Box kMealArt{64, 0, 192, 144};
constexpr ui::Box kFullArt{48, 0, 232, 174};  // leave the perked ear clear of Fed
static_assert(kMealArt.width * 3 == kMealArt.height * 4 && kFullArt.width * 3 == kFullArt.height * 4);
bool shownLunch = false;
ui::Box shownBag{}, shownBagCaption{};
bool dimmed = false;
std::optional<uint32_t> restUntil;
bool previewChanged = false;
Mood forcedMood = Mood::Idle;
int32_t forcedDam = -1;
ui::Fed forcedFed;
String forcedLunch;
String forcedBagEta;
String forcedSuggestion;
int32_t damDelta = 0;

bool running(std::optional<uint32_t>& start, uint32_t now, uint32_t duration) {
  if (start && now - *start >= duration) start.reset();
  return start.has_value();
}

// A card or speech can own the screen for longer than the whole animation (Dec 15).
struct Effect {
  bool pending = false;
  std::optional<uint32_t> start;

  bool show(uint32_t now, uint32_t duration) {
    if (pending) {
      start = now;
      pending = false;
    }
    return running(start, now, duration);
  }
};
Effect biteEffect, deltaEffect, listWindow;

struct FedEffect : Effect {
  uint32_t queuedAt = 0;
  uint32_t frame = 0;
  int previousLit = -1;
  bool soundPending = false;

  int showFrame(uint32_t now) {
    if (pending && now - queuedAt > 60000) *this = {};
    if (pending && now - queuedAt >= kPatPeak * kFrameMs) soundPending = false;
    if (!show(now, kPatMs)) return -1;
    frame = (now - *start) / kFrameMs;
    return frame;
  }
} fedEffect;

void queueFedBurst(int previousLit = -1) {
  fedEffect.queuedAt = millis();
  fedEffect.previousLit = previousLit;
  fedEffect.soundPending = true;
  fedEffect.pending = true;
}

void logChange(int32_t delta) {
  if (!delta) return;
  damDelta = delta;
  deltaEffect.pending = true;
}

}  // namespace

Mood ui::beaverMood(const char* name) {
  if (!strcmp(name, "resting")) return Mood::Resting;
  if (!strcmp(name, "busy")) return Mood::Busy;
  if (!strcmp(name, "perked")) return Mood::Perked;
  if (!strcmp(name, "hungry")) return Mood::Hungry;
  if (!strcmp(name, "panic")) return Mood::Panic;
  if (!strcmp(name, "fainted")) return Mood::Fainted;
  if (!strcmp(name, "asleep")) return Mood::Asleep;
  return Mood::Idle;
}

void ui::updateBeaver(const Beaver& before, const Beaver& after) {
  // Only compare two readings from this connection, even when the old animation was still playing (Dec 15).
  if (before.mood == Mood::Idle || after.mood == Mood::Idle) {
    biteEffect.pending = deltaEffect.pending = false;
    if (before.mood != after.mood) {
      biteEffect = {};
      deltaEffect = {};
      fedEffect = {};
      listWindow = {};
    }
    return;
  }
  if (after.chomp > before.chomp) chomp();
  if (forcedDam < 0) logChange(after.dam - before.dam);
  if (!forcedFed.of) {
    if ((before.fed.of && !after.fed.of) || after.fed.lit < before.fed.lit) {
      fedEffect = {};  // the meter reset while the face was covered
    } else if (after.fed.of && before.fedBurst && after.fedBurst && *after.fedBurst > *before.fedBurst) {
      queueFedBurst(before.fed.lit);
    }
  }
}

// The list can defer the picture for a minute. Yum belongs to the live rise only (Dec 15).
void ui::pollFedSound(const Board& board) {
  if (!fedEffect.soundPending) return;
  if (board.muted || !(board.talkMode || board.chimeMode) ||
      board.beaver.mood == Mood::Asleep || forcedMood == Mood::Asleep) {
    fedEffect.soundPending = false;
    return;
  }
  const bool visible = shownLayout == Layout::Face && !fedEffect.pending && fedEffect.start;
  const uint32_t frame = visible ? fedEffect.frame : (millis() - fedEffect.queuedAt) / kFrameMs;
  if (frame < kPatPeak) return;
  // A slow frame can skip the first tick of the flash. Never retry over speech (Dec 15).
  fedEffect.soundPending = false;
  if ((frame - kPatPeak) * kFrameMs < kFedFlashMs) {
    Serial.println(audio::playYum() ? "[bb] yum" : "[bb] yum skipped: the speaker is busy");
  }
}

#ifdef BEAVER_DEV_CONSOLE
bool ui::previewPending() { return previewChanged; }

void ui::forceMood(Mood mood) {
  forcedMood = mood;
  previewChanged = true;
  listWindow = {};
  if (mood == Mood::Idle) {
    forcedDam = -1;
    forcedFed = {};
    fedEffect = {};
    forcedLunch = String();
    forcedBagEta = "";
    biteEffect = {};
    deltaEffect = {};
  }
}

void ui::forceDam(int32_t logs) {
  previewChanged = true;
  deltaEffect = {};
  if (forcedDam >= 0) logChange(logs - forcedDam);
  forcedDam = logs;
}

void ui::forceFed(int lit) {
  forcedFed = lit < 0 ? Fed{} : Fed{static_cast<uint8_t>(lit), 8, "2.5M"};
  fedEffect = {};
  listWindow = {};
  previewChanged = true;
}

void ui::fedBurst() {
  queueFedBurst();
  listWindow = {};
  previewChanged = true;
}

void ui::forceLunch(const String& label) {
  forcedLunch = label;
  previewChanged = true;
}

void ui::forceBag(const String& eta) {
  forcedBagEta = eta;
  previewChanged = true;
}

void ui::forceSuggestion(const String& text) {
  forcedSuggestion = text;
  previewChanged = true;
}
#endif

bool ui::validSuggestion(const char* text, size_t length) {
  return length && length <= 60 && std::all_of(text, text + length, [](char c) { return c >= ' ' && c <= '~'; });
}

bool ui::previewingSuggestion() { return !forcedSuggestion.isEmpty(); }

const String& ui::rowSuggestion(const BoardRow& row, int index) {
  return index == 0 && previewingSuggestion() ? forcedSuggestion : row.suggestion;
}

void ui::chomp() {
  biteEffect.pending = true;
  previewChanged = true;
}

bool ui::hasBeaver(const Beaver& beaver) {
  return beaver.mood != Mood::Idle || forcedMood != Mood::Idle || forcedDam >= 0 ||
         forcedFed.of || fedEffect.pending || running(fedEffect.start, millis(), kPatMs) ||
         !forcedLunch.isEmpty() || !forcedBagEta.isEmpty() || biteEffect.pending || running(biteEffect.start, millis(), 1000);
}

bool ui::beaverFrameDue(uint32_t now, uint32_t lastFrame, bool normalDue) {
  if (previewChanged) return true;
  if (shownLayout == Layout::Other) return normalDue;
  // A burst can start halfway through a blink tick. Pace it from its own first frame (Dec 15).
  if (shownLayout == Layout::Face && fedEffect.start)
    return (now - *fedEffect.start) / kFrameMs != fedEffect.frame;
  if (dimmed && now - lastFrame < 1000) return false;
  if (restUntil && !tapMarkShown(now)) return static_cast<int32_t>(now - *restUntil) >= 0;
  // A 150 ms slide frame can skip the entire one-frame blink (Dec 15).
  return now / kFrameMs != lastFrame / kFrameMs;
}

ui::FaceTarget ui::faceTarget(int x, int y) {
  if (shownLayout != Layout::Face) return FaceTarget::None;
  if (shownLunch && kLunch.contains(x, y)) return FaceTarget::Lunch;
  if (shownBag.contains(x, y) || shownBagCaption.contains(x, y)) return FaceTarget::Bag;
  return FaceTarget::List;
}

// A decision card or speech can cover the board. Start the 30 seconds on the first list frame.
void ui::showList() { listWindow.pending = true; }
void ui::showFace() { listWindow = {}; }  // Home in the control center: the beaver's own screen, not the list

void ui::listActivity(uint32_t now) {
  // Touches in a row panel or New task also extend the list underneath it.
  if (!listWindow.pending && (shownLayout == Layout::List || running(listWindow.start, now, kListMs)))
    listWindow.start = now;
}

namespace {
// Every frame goes to the screen through here: in demo mode a scripted tap leaves a ring on it for a moment, white
// with a blue edge, shrinking as it fades (the post's video: viewers see where the "finger" touched).
void pushFrame(Layout layout = Layout::Other) {
  shownLayout = layout;
  if (layout != Layout::Face && layout != Layout::List) restUntil.reset();
  previewChanged = false;
#ifdef BEAVER_DEV_CONSOLE
  const uint32_t now = millis();
  if (ui::demo && ui::tapMarkShown(now)) {
    const int r = 24 - static_cast<int>(8 * (now - tapMarkAt) / kTapMarkMs);
    for (int k = 0; k < 3; ++k) canvas.drawCircle(tapMarkX, tapMarkY, r - k, 0xFFFFFF);
    canvas.drawCircle(tapMarkX, tapMarkY, r + 1, 0x1F49C7);
    canvas.drawCircle(tapMarkX, tapMarkY, r + 2, 0x1F49C7);
  }
#endif
  canvas.pushSprite(0, 0);
}
bool canvasReady = false;
bool night = false;  // the idle carousel's Night view keeps the backlight dim until it wakes
uint32_t lastActivity = 0;
uint32_t lastPowerCheck = 0;

enum class Eyes { Open, Closed, Happy, Focused, Crossed, Up, Drooping, Wide, Curious };

struct Pose {
  uint32_t sky;
  Eyes eyes;
  int bob = 0, tail = 33, puff = 0, full = 0;
  bool open = false;
  int grip = 0;
  struct Hands { int lx, ly, rx, ry; } hands{};
  int pat = -1;
};

// Belly pat B, in 125 ms ticks. Only the head and body bob, so the feet stay on the deck (Dec 15).
Pose bellyPat(int f) {
  Pose p{0xBDE6DF, Eyes::Happy};
  if (f < 5) {
    constexpr int widths[] = {26, 24, 20, 16, 12};
    p.grip = widths[f];
    p.puff = f == 0;
    p.open = f == 1 || f == 3;
    p.bob = -int(p.open);
    p.tail = 32 - 2 * ((f + 2) / 2 % 2);
    if (f == 3) p.eyes = Eyes::Closed;
    return p;
  }
  if (f == 5) {
    p.hands = {25, 22, 33, 22};
    p.puff = 1;
    p.eyes = Eyes::Closed;
    p.bob = 1;
  } else if (f == 6) {
    p.hands = {20, 26, 38, 26};
    p.puff = 2;
    p.full = 1;
    p.bob = -1;
  } else {
    const int t = f - kPatPeak;
    p.puff = t < 9 ? 3 : t < 12 ? 2 : t < 14 ? 1 : 0;
    p.full = t < 13 ? 2 : 1;
    if (t < 12) {
      constexpr int left[] = {27, 27, 24, 21}, right[] = {31, 31, 34, 37};
      constexpr int y[] = {32, 32, 29, 27}, bob[] = {1, 0, -1, -1};
      const int pat = t % 4;
      const bool side = t / 4 % 2;
      p.hands = {side ? 24 : left[pat], side ? 31 : y[pat], side ? right[pat] : 34, side ? y[pat] : 31};
      p.bob = bob[pat];
      p.tail = 30 + pat;
      if (!pat && t) p.eyes = Eyes::Closed;
      if (pat < 2) p.pat = side ? p.hands.rx + 4 : p.hands.lx + 1;
      return p;
    }
    p.hands = t < 14 ? Pose::Hands{24, 30, 34, 30} : Pose::Hands{26, 31, 32, 31};
    if (t == 13) p.eyes = Eyes::Closed;
    p.bob = t == 13;
    p.open = t == 14 || t == 15;
  }
  p.tail = 33 + p.bob;
  return p;
}

Pose poseFor(Mood mood, uint32_t frame = 0) {
  switch (mood) {
    case Mood::BellyPat:  return bellyPat(frame);
    case Mood::Asleep:    return {0x1C2A4A, Eyes::Closed};
    case Mood::Listening: return {0xBFE3DC, Eyes::Open};
    case Mood::Thinking:  return {0xBFE3DC, Eyes::Focused};
    case Mood::Confirm:   return {0xFFD98A, Eyes::Open};
    case Mood::Ordered:   return {0xFFE680, Eyes::Happy};
    case Mood::Tracking:  return {0x9FB4C4, Eyes::Open};
    case Mood::Error:     return {0xE3B1A6, Eyes::Crossed};
    case Mood::NoBackend: return {0x66737E, Eyes::Closed};
    case Mood::Resting:   return {0xBDE6DF, Eyes::Open};
    case Mood::Busy:
    case Mood::Chomp:     return {0xBDE6DF, Eyes::Happy};
    case Mood::Perked:    return {0xA6E8E0, Eyes::Curious};
    case Mood::Hungry:    return {0xC3CED2, Eyes::Drooping};
    case Mood::Panic:     return {0xFF963F, Eyes::Wide};
    case Mood::Fainted:   return {0x939BA9, Eyes::Crossed};
    case Mood::Idle:
    case Mood::Speaking:
      break;
  }
  return {0xC5DECF, Eyes::Open};
}

// Art pixel edges in screen pixels: the 64x48 artwork scales to its box at any size (at 96x72, cells are 1 or 2 px).
// The box is kBeaver except while an idle view draws the beaver elsewhere (ui::kit::beaver).
ui::Box art = ui::kBeaver;
int artX(int x) { return art.x + x * art.width / 64; }
int artY(int y) { return art.y + y * art.height / 48; }

void pixel(int x, int y, int w, int h, uint32_t color) {
  const int left = artX(x), top = artY(y);
  canvas.fillRect(left, top, artX(x + w) - left, artY(y + h) - top, color);
}

void roundPixel(int x, int y, int w, int h, uint32_t color) {
  pixel(x + 2, y, w - 4, h, color);
  pixel(x + 1, y + 1, w - 2, h - 2, color);
  pixel(x, y + 2, w, h - 4, color);
}

void eye(Eyes eyes, int x, int y) {
  switch (eyes) {
    case Eyes::Closed:
      pixel(x - 1, y + 1, 4, 1, kNose);
      break;
    case Eyes::Happy:
      pixel(x - 1, y + 1, 1, 1, kNose);
      pixel(x, y, 2, 1, kNose);
      pixel(x + 2, y + 1, 1, 1, kNose);
      break;
    case Eyes::Crossed:
      pixel(x - 1, y, 1, 1, kNose);
      pixel(x + 2, y, 1, 1, kNose);
      pixel(x, y + 1, 2, 1, kNose);
      pixel(x - 1, y + 2, 1, 1, kNose);
      pixel(x + 2, y + 2, 1, 1, kNose);
      break;
    case Eyes::Focused:
      pixel(x, y + 1, 2, 2, kNose);
      pixel(x - 1, y - 1, 4, 1, kDarkFur);
      break;
    case Eyes::Up:
    case Eyes::Wide: {
      const bool up = eyes == Eyes::Up;
      pixel(x - 2, y - 1, 6, 4, kWhite);
      pixel(x - 1, y - 2, 4, 6, kWhite);
      pixel(x, y, 2, 2, kNose);
      if (up) {
        pixel(x - 1, y - 1, 4, 2, kNose);
        pixel(x - 1, y - 1, 1, 1, kWhite);
      }
      break;
    }
    case Eyes::Drooping:
      pixel(x - 2, y + 1, 6, 1, kNose);
      pixel(x - 1, y + 2, 4, 2, kWhite);
      pixel(x, y + 2, 2, 2, kNose);
      break;
    case Eyes::Open:
      pixel(x, y, 2, 3, kNose);
      pixel(x, y, 1, 1, kWhite);
      break;
    case Eyes::Curious:  // needs you (Dec 15): its own dark eyes with raised brows. The wide white eyes looked scary.
      pixel(x, y, 2, 3, kNose);
      pixel(x, y, 1, 1, kWhite);
      pixel(x - 1, y - 2, 1, 1, kDarkFur);
      pixel(x, y - 3, 2, 1, kDarkFur);
      pixel(x + 2, y - 2, 1, 1, kDarkFur);
      break;
  }
}

void face(int x, int y, Eyes eyes, bool mouthOpen, int puff = 0) {
  const bool droop = eyes == Eyes::Drooping;
  const int ear = eyes == Eyes::Up || eyes == Eyes::Curious ? y - 4 : droop ? y + 3 : y - 2;
  const int out = droop ? 3 : 0;
  roundPixel(x - out, ear, 6, 6, kDarkFur);
  roundPixel(x + 18 + out, ear, 6, 6, kDarkFur);
  pixel(x + 2 - out, ear + 1, 2, 2, 0xC99072);
  pixel(x + 20 + out, ear + 1, 2, 2, 0xC99072);
  roundPixel(x + 1, y, 22, 17, kFur);
  if (puff) {
    roundPixel(x + 1 - puff, y + 8, 22 + 2 * puff, 9, kFur);
    for (int dx : {4 - puff, 12}) {
      roundPixel(x + dx, y + 9, 8 + puff, 8, kBelly);
      pixel(x + dx + (dx == 12 ? 4 : 1), y + 10, 3, 1, 0xC99072);
    }
  }
  roundPixel(x + 6, y + 9, 12, 8, kBelly);
  pixel(x + 10, y + 9, 4, 2, kNose);
  if (mouthOpen) pixel(x + 9, y + 12, 6, 4, kNose);
  else pixel(x + 9, y + 11, 6, 1, kDarkFur);
  pixel(x + 10, y + 12, 2, mouthOpen ? 2 : 3, kTooth);
  pixel(x + 12, y + 12, 2, mouthOpen ? 2 : 3, kDarkTooth);
  eye(eyes, x + 6, y + 5);
  eye(eyes, x + 16, y + 5);
}

// A round cut end and a strip of bark in the light, both on the stick and on the dam (Dec 15).
void logPixel(int x, int y, int width) {
  roundPixel(x, y, width, 5, kDarkLog);
  pixel(x + 1, y + 1, width - 2, 3, kLog);
  pixel(x + 2, y + 1, width - 5, 1, kLightLog);
  pixel(x + 3, y + 3, 3, 1, kDarkLog);
  pixel(x + width - 5, y, 3, 5, kDarkLog);
  pixel(x + width - 4, y + 1, 3, 3, kBelly);
  pixel(x + width - 3, y + 2, 1, 1, kDarkLog);
}

void chips(uint32_t frame, bool fast) {
  // Stagger the chips so one is in the air even with the jaw shut.
  constexpr int lift[] = {0, 4, 6, 6, 4, 1};
  for (int i = 0; i < (fast ? 6 : 2); ++i) {
    const int t = (frame + i) % 6;
    const int x = i % 2 ? 45 + 3 * t : 17 - 3 * t;
    const int top = 22 - lift[t] * (fast ? 2 : 1) - i / 2;
    pixel(x, top, 2 - t % 2, 1 + t % 2, kDarkLog);
    pixel(x + t % 2, top - 1, 2, 1, kTooth);
  }
}

void gnaw(uint32_t frame, bool fast, int width = 30, int y = 24) {
  const int left = 32 - width / 2, inset = (width - 8) / 4;
  logPixel(left, y, width);
  pixel(30, y, 4, 1, kBelly);
  pixel(31, y + 1, 2, 1, kBelly);
  for (int x : {left + inset, left + width - 5 - inset}) {
    roundPixel(x, y + 1, 5, 7, kDarkFur);
    pixel(x + 1, y + 2, 3, 2, kFur);
  }
  chips(frame, fast);
}

// Twisted paper handles, a folded lip and a heart stamped on the front. Return the painted box for taps.
ui::Box takeoutBag(int x, int y) {
  constexpr uint32_t paper = 0xDB9852, fold = 0xF6C986, shade = 0xA25C30, ink = 0xA43929;
  for (int i : {0, 2}) {
    const uint32_t handle = i ? fold : kDarkLog;
    pixel(x + 5 + i, y, 6, 1, handle);
    pixel(x + 4 + i, y + 1, 1, 3, handle);
    pixel(x + 11 + i, y + 1, 1, 3, handle);
  }
  pixel(x, y + 4, 18, 12, kDarkLog);
  pixel(x + 1, y + 5, 16, 10, paper);
  pixel(x + 14, y + 5, 3, 10, shade);
  pixel(x + 1, y + 5, 16, 2, fold);
  pixel(x + 1, y + 7, 16, 1, shade);
  pixel(x + 5, y + 9, 2, 1, ink);
  pixel(x + 8, y + 9, 2, 1, ink);
  pixel(x + 5, y + 10, 5, 1, ink);
  pixel(x + 6, y + 11, 3, 1, ink);
  pixel(x + 7, y + 12, 1, 1, ink);
  return {artX(x), artY(y), artX(x + 18) - artX(x), artY(y + 16) - artY(y)};
}

void paw(int x, int y) {
  roundPixel(x, y, 6, 6, kDarkFur);
  pixel(x + 1, y + 1, 4, 2, kFur);
}

void arm(int ax, int ay, int bx, int by) {
  const int dx = bx - ax, dy = by - ay;
  const int n = std::max({1, abs(dx), abs(dy)});
  // Round half steps toward +infinity like the preview, even on the way up (Dec 15).
  for (bool fill : {false, true}) {
    for (int i = 0; i <= n; ++i) {
      const int x = (ax * n + i * dx + n / 2) / n;
      const int y = (ay * n + i * dy + n / 2) / n;
      if (fill) pixel(x - 1, y - 2, 2, 3, kFur);
      else pixel(x - 2, y - 2, 4, 4, kDarkFur);
    }
  }
}

// Only the middle of the transparent 64x48 box is clear between the request and the progress line.
void fetching(int cx, int cy, uint32_t now) {
  art = {cx - 32, cy - 24, 64, 48};
  const int step = now / 250 % 4;  // the working screen repaints every 250 ms
  const int bob = step % 2;
  for (int i : {0, 1}) pixel(14 - (step + 2 * i) % 4 * 3, 22 + i * 4, 5, 1, ds::kLabel3);
  roundPixel(8, 30 + 2 * bob, 16, 7, kDarkFur);
  for (int x : {11, 15, 19}) pixel(x, 32 + 2 * bob, 2, 2, kFur);
  // Reach, plant, push off and tuck. The far foot is half a cycle ahead.
  constexpr int footX[] = {36, 26, 17, 30}, footY[] = {38, 39, 36, 37};
  for (int leg : {(step + 2) % 4, step}) {
    pixel(footX[leg], footY[leg], 7, 4, kDarkFur);
    pixel(footX[leg] + 1, footY[leg] + 2, 5, 2, leg == step ? kLightLog : kFur);
  }
  roundPixel(21, 24 + bob, 19, 15, kFur);
  roundPixel(26, 28 + bob, 12, 10, kBelly);
  face(20, 11 + bob, Eyes::Open, false);
  takeoutBag(36 + bob, 23 + bob);
  paw(33 + bob, 29 + bob);
  art = ui::kBeaver;
}

void onBack() {
  roundPixel(45, 34, 15, 6, kDarkFur);
  for (int x : {49, 53, 57}) pixel(x, 36, 1, 2, kFur);
  for (int x : {40, 48}) {  // two soles in the air
    pixel(x, 23, 4, 9, kFur);
    roundPixel(x - 1, 20, 6, 6, kDarkFur);
    pixel(x + 1, 21, 2, 2, 0xC99072);
  }
  roundPixel(23, 27, 30, 14, kFur);
  roundPixel(27, 27, 19, 9, kBelly);
  roundPixel(31, 24, 5, 7, kDarkFur);
  roundPixel(33, 32, 6, 5, kDarkFur);
  face(7, 24, Eyes::Crossed, true);
  pixel(20, 38, 2, 3, 0xFF8984);
}

void sleepLetters(uint32_t frame) {
  for (int i = 0; i < 3; ++i) {
    const int rise = (frame / 2 + i * 6) % 18;
    const int x = 44 + rise / 9, y = 20 - rise;
    pixel(x, y, 4, 1, kWhite);
    pixel(x + 2, y + 1, 1, 1, kWhite);
    pixel(x + 1, y + 2, 1, 1, kWhite);
    pixel(x, y + 3, 4, 1, kWhite);
  }
}

// Continue the scene to the edges of the panel. The pond leaves the silhouette clear even at night (Dec 15).
void pond(bool night) {
  const uint32_t far = night ? 0x34466D : 0x95CABA;
  const uint32_t near = night ? 0x263857 : 0x64AD98;
  if (!night) {
    for (int x : {-7, 48}) {
      const int y = x < 0 ? 10 : 6;
      pixel(x, y, 15, 2, 0xEFFFF0);
      pixel(x + 3, y - 2, 9, 2, 0xEFFFF0);
      pixel(x + 5, y - 3, 4, 1, 0xEFFFF0);
    }
  }
  for (int x : {-18, -7, 4, 13, 49, 58, 67, 79}) {
    const int y = 16 + (x + 18) % 8;
    for (int j = 0; j < 5; ++j) pixel(x - j, y + 2 * j, 1 + j * 2, 33 - y - 2 * j, far);
  }
  pixel(-22, 31, 108, 3, near);
  pixel(-22, 34, 108, 7, night ? 0x354F78 : 0x76C5CA);
  for (int x = -20; x < 84; x += 16) {
    pixel(x, 35, 6, 1, far);
    pixel(x + 8, 38, 4, 1, night ? 0x6786AC : 0xBAEAE1);
  }
}

ui::Box fedBox() { return {8, 6, 108, shownLunch ? 22 : 26}; }

ui::Box fedLabelBox() {
  const auto pill = fedBox();
  return {pill.x, pill.y + pill.height + 4, pill.width, 20};
}

uint32_t burstAge(int frame) {
  return frame < kPatPeak ? kFedMs : (frame - kPatPeak) * kFrameMs;
}

// Small staggered arcs behind the beaver. Calculate from elapsed time so a slow frame can't stall a piece.
void fedConfetti(uint32_t elapsed) {
  if (elapsed >= kFedMs) return;
  constexpr uint32_t colors[] = {kTooth, ds::kRed, ds::kBlue, ds::kGreen, 0xFFDA32};
  const auto pill = fedBox(), label = fedLabelBox();
  for (int i = 0; i < 30; ++i) {
    const int t = int(elapsed) - i % 4 * 50;
    if (t < 0) continue;
    // The first pieces clear the two labels at their edges, the rest rise and fall back past them.
    const int vx = i * 37 % 101 - 50, vy = i * 23 % 100 - 82;
    const int x = pill.x - 6 + i * 47 % (pill.width + 12) + vx * t / 1000;
    const int y0 = i % 3 == 0 ? label.y + label.height - 2
                 : i % 3 == 1 ? pill.y + pill.height : pill.y - 3;
    const int y = y0 + vy * t / 1000 + (62 + i * 17 % 38) * t * t / 1000000;
    const bool sideways = (t / 175 + i) % 2;
    canvas.fillRect(x, y, sideways ? 5 : 3, sideways ? 3 : 5, colors[i % 5]);
  }
}

void beaver(Mood mood, bool speaking, uint32_t frame, bool sky = true, bool boardScene = false, ui::Box* bag = nullptr) {
  const bool sleeping = mood == Mood::Asleep;
  const bool working = mood == Mood::Thinking;
  const bool wide = boardScene && art.width > 64;
  const bool patting = mood == Mood::BellyPat;
  const bool chewing = mood == Mood::Busy || mood == Mood::Chomp;
  const bool fast = mood == Mood::Chomp;
  const int bite = chewing ? (fast ? frame : frame * 2 / 3) % 2 : 0;
  const Pose pose = poseFor(mood, frame);
  canvas.setClipRect(wide ? 0 : art.x, art.y, wide ? kWidth : art.width, art.height);
  if (sky) {
    const int left = wide ? -22 : 0, width = wide ? 108 : 64;
    pixel(left, 0, width, 48, pose.sky);
    if (wide) {
      pond(sleeping);
      if (patting) fedConfetti(burstAge(frame));
    }
    if (sleeping) {
      constexpr int stars[][2] = {{6, 5}, {15, 12}, {38, 4}, {58, 17}, {10, 24}, {30, 9}};
      for (const auto& star : stars) {
        if ((frame + star[0]) % 7) pixel(star[0], star[1], 1, 1, kWhite);
      }
      roundPixel(50, 4, 8, 8, 0xF4EBC8);
    }
    if (working) roundPixel(6, 14, 8, 8, 0xFFD45E);

    pixel(left, 41, width, 7, kLog);
    pixel(left, 41, width, 1, kLightLog);
    pixel(left, 43, width, 1, kDarkLog);
    pixel(left, 46, width, 1, kDarkLog);
    for (int i = wide ? -2 : 0; i < (wide ? 8 : 6); ++i) {
      pixel(4 + i * 11, 41, 1, 2, kDarkLog);
      pixel(9 + i * 11, 44, 1, 2, kDarkLog);
    }
  }

  if (mood == Mood::Fainted) {
    onBack();
    if (bag) *bag = takeoutBag(art.width == kFullArt.width ? -12 : -15, 25);  // on the planks left of the head
    canvas.clearClipRect();
    return;
  }
  if (sleeping && boardScene) sleepLetters(frame);
  const int shake = mood == Mood::Panic && frame % 2 ? artX(1) - artX(0) : 0;
  art.x += shake;
  int bob = sleeping ? (frame >> 3) % 2 : 0;
  if (mood == Mood::Perked) bob = -2;
  if (mood == Mood::Hungry) bob = 2 + (frame / 12) % 2;
  if (chewing) bob = -bite;
  if (patting) bob = pose.bob;
  const int head = 9 + bob;
  const int tail = patting ? pose.tail : chewing ? 32 - 2 * ((frame / 2) % 2)
                                                : 33 + bob + (working ? (frame >> 2) % 2 : 0);
  roundPixel(40, tail, 11, 7, kDarkFur);
  for (int i = 0; i < 3; ++i) {
    pixel(43 + i * 3, tail + 2, 1, 1, kFur);
    pixel(42 + i * 3, tail + 4, 1, 1, kFur);
  }
  pixel(25, 40, 4, 1, kDarkFur);
  pixel(35, 40, 4, 1, kDarkFur);
  roundPixel(23 - pose.full, 26 + bob, 18 + 2 * pose.full, 14 - bob, kFur);
  roundPixel(27 - pose.full, 29 + bob, 10 + 2 * pose.full, 10 - bob, kBelly);
  const auto& hands = pose.hands;
  if (patting && !pose.grip) {
    arm(24, 28 + bob, hands.lx + 3, hands.ly + 3);
    arm(40, 28 + bob, hands.rx + 3, hands.ry + 3);
  }
  const bool blink = mood == Mood::Resting && frame % kBlinkFrames == kBlinkFrames - 1;
  face(20, head, blink ? Eyes::Closed : pose.eyes,
       pose.open || (speaking && frame % 2) || mood == Mood::Ordered || mood == Mood::Panic || bite, pose.puff);

  if (pose.grip) {
    gnaw(frame + 2, true, pose.grip, frame < 2 ? 24 : 23);
  } else if (patting) {
    paw(hands.lx, hands.ly);
    paw(hands.rx, hands.ry);
    if (frame == 5) chips(frame, false);
    if (pose.pat >= 0) {
      const int d = (frame - kPatPeak) % 4;
      pixel(pose.pat - 3 - d, 37, 2, 1, kWhite);
      pixel(pose.pat + 3 + d, 37, 2, 1, kWhite);
      pixel(pose.pat, 38 + d, 1, 2, kWhite);
    }
  } else if (bag && !sleeping) {
    *bag = takeoutBag(23, 24);
    paw(20, 30);
    paw(38, 30);
  } else if (chewing) {
    gnaw(frame, fast);
  } else if (working) {
    roundPixel(24, 32, 16, 8, 0xD5DEE0);
    pixel(31, 35, 2, 2, kWhite);
    pixel(21, 32 + frame % 2, 4, 3, kDarkFur);
    pixel(39, 32 + (frame + 1) % 2, 4, 3, kDarkFur);
  } else if (mood == Mood::Perked) {
    // Needs you (Dec 15): one paw waves hello, back and forth, instead of standing stiff with wide eyes.
    pixel(21, 29 + bob, 3, 5, kDarkFur);
    const int wx = 44 + (frame / 2) % 2;
    arm(41, 28 + bob, wx + 2, 21 + bob);
    paw(wx, 17 + bob);
  } else {
    pixel(21, 29 + bob, 3, 5, kDarkFur);
    pixel(40, 29 + bob, 3, 5, kDarkFur);
    if (bag) *bag = takeoutBag(1, 25);  // asleep, set it down on the planks
  }

  if (mood == Mood::Perked) {
    pixel(52, 3, 3, 6, kNose);
    pixel(53, 4, 1, 4, kTooth);
    pixel(52, 10, 3, 2, kNose);
  } else if (mood == Mood::Panic) {
    const int y = 9 + frame % 4;
    pixel(46, y, 1, 3, 0x1877C1);
    pixel(45, y + 2, 3, 5, 0x1877C1);
    pixel(44, y + 3, 5, 3, 0x1877C1);
    pixel(45, y + 3, 2, 2, 0x68DCFF);
    pixel(45, y + 3, 1, 1, kWhite);
  }
  art.x -= shake;
  if (mood == Mood::Listening) {
    for (int i = 0; i < 3; ++i) {
      const int h = 2 + ((frame + i * 2) % 4) * 2;
      pixel(5 + i * 3, 24 - h / 2, 2, h, kNose);
      pixel(51 + i * 3, 24 - h / 2, 2, h, kNose);
    }
  }
  canvas.clearClipRect();
}

// Font2 only has ASCII glyphs: fold typographic punctuation and Latin-1 letters to ASCII, "?" otherwise.
String plain(const String& in) {
  static const char kLatin1[] = "AAAAAAACEEEEIIIIDNOOOOOxOUUUUYTsaaaaaaaceeeeiiiidnooooo/ouuuuyty";
  String out;
  out.reserve(in.length());
  const size_t length = in.length();
  for (size_t i = 0; i < length;) {
    const uint8_t c = in[i];
    if (c < 0x80) {
      out += static_cast<char>(c);
      ++i;
      continue;
    }
    int extra = (c & 0xE0) == 0xC0 ? 1 : (c & 0xF0) == 0xE0 ? 2 : (c & 0xF8) == 0xF0 ? 3 : 0;
    uint32_t cp = extra == 1 ? c & 0x1F : extra == 2 ? c & 0x0F : c & 0x07;
    if (extra == 0 || i + extra >= length) {
      ++i;
      continue;
    }
    for (int k = 1; k <= extra; ++k) cp = (cp << 6) | (static_cast<uint8_t>(in[i + k]) & 0x3F);
    i += extra + 1;
    if (cp == 0x2018 || cp == 0x2019 || cp == 0x201B || cp == 0x2032) out += '\'';
    else if (cp == 0x201C || cp == 0x201D || cp == 0x2033) out += '"';
    else if (cp == 0x2013 || cp == 0x2014 || cp == 0x2212) out += '-';
    else if (cp == 0x2026) out += "...";
    else if (cp == 0x00A0 || cp == 0x2009 || cp == 0x202F) out += ' ';
    else if (cp == 0x00D7) out += 'x';
    else if (cp >= 0xC0 && cp <= 0xFF) out += kLatin1[cp - 0xC0];
    else out += '?';
  }
  return out;
}

void caption(const String& raw, int top, int lines) {
  if (raw.isEmpty()) return;
  const String text = plain(raw);
  canvas.setFont(&lgfx::fonts::Font2);
  canvas.setTextSize(1);
  canvas.setTextDatum(top_center);
  canvas.setTextColor(kWhite);
  const int lineHeight = canvas.fontHeight();
  canvas.setClipRect(12, top, kWidth - 24, lines * lineHeight);
  String line;
  size_t start = 0;
  int y = top;
  while (start < text.length() && lines > 0) {
    const int nextSpace = text.indexOf(' ', start);
    const size_t end = nextSpace < 0 ? text.length() : static_cast<size_t>(nextSpace);
    const String word = text.substring(start, end);
    if (!word.isEmpty()) {
      const String combined = line.isEmpty() ? word : line + " " + word;
      if (!line.isEmpty() && canvas.textWidth(combined) > kWidth - 24) {
        canvas.drawString(line, kWidth / 2, y);
        --lines;
        y += lineHeight;
        line = word;
      } else {
        line = combined;
      }
    }
    start = end + 1;
  }
  if (lines > 0) canvas.drawString(line, kWidth / 2, y);
  canvas.clearClipRect();
}

void fittedLine(const String& text, int x, int y, int width) {
  if (text.isEmpty()) return;
  if (canvas.textWidth(text) <= width) {
    canvas.drawString(text, x, y);
    return;
  }

  const int limit = width - canvas.textWidth("...");
  String line = text;
  do {
    size_t end = line.length() - 1;
    // Remove a whole character so a clipped name still contains valid UTF-8.
    while (end > 0 && (uint8_t(line[end]) & 0xC0) == 0x80) --end;
    line.remove(end);
  } while (!line.isEmpty() && canvas.textWidth(line) > limit);
  canvas.drawString(line + "...", x, y);
}

void drawTotal(const String& total, int x, int y, int width, float size = 1) {
  if (total.isEmpty()) return;
  canvas.setFont(&lgfx::fonts::FreeSansBold18pt7b);
  canvas.setTextSize(size);
  canvas.setTextColor(kTooth);
  const int measured = canvas.textWidth(total);
  if (measured > width) canvas.setTextSize(size * width / measured);
  canvas.drawString(total, x, y);
}

void confirmScreen(const ui::Cart& cart, bool enabled, uint32_t holdMs) {
  using ui::kCancel;
  using ui::kHold;
  constexpr int left = kHold.x;
  constexpr int right = kCancel.x + kCancel.width;
  constexpr int width = right - left;
  canvas.fillSprite(kCartBackground);
  canvas.setFont(&lgfx::fonts::efontJA_16);
  canvas.setTextDatum(top_left);
  canvas.setTextSize(1.5f);
  canvas.setTextColor(kWhite);
  fittedLine(cart.store.isEmpty() ? String("Cart") : cart.store, left, 10, width);

  canvas.setTextDatum(middle_left);
  drawTotal(cart.total, left, 59, 133);
  canvas.setTextSize(1);
  canvas.setFont(&lgfx::fonts::efontJA_16);
  canvas.setTextDatum(middle_right);
  canvas.setTextColor(kSecondaryText);
  if (!cart.eta.isEmpty()) fittedLine("ETA " + cart.eta, right, 49, width - 145);
  if (cart.itemCount > 0) {
    const String count = String(cart.itemCount) + (cart.itemCount == 1 ? " item" : " items");
    canvas.drawString(count, right, cart.eta.isEmpty() ? 59 : 69);
  }
  canvas.drawFastHLine(left, 84, width, kCartLine);

  canvas.setTextDatum(top_left);
  canvas.setTextColor(kWhite);
  int rowY = 89;
  for (const auto& item : cart.items) {
    fittedLine(item, left, rowY, width);
    rowY += 18;
  }

  canvas.fillRect(kHold.x, kHold.y, kHold.width, kHold.height,
                  enabled ? 0x734C2Cu : 0x494047u);
  const int fill = kHold.width * std::min(ui::kConfirmMs, holdMs) / ui::kConfirmMs;
  if (fill > 0) canvas.fillRect(kHold.x, kHold.y, fill, kHold.height, 0xA46325u);
  canvas.drawRect(kHold.x, kHold.y, kHold.width, kHold.height, kCartLine);
  canvas.fillRect(kCancel.x, kCancel.y, kCancel.width, kCancel.height, 0x45343Au);
  canvas.drawRect(kCancel.x, kCancel.y, kCancel.width, kCancel.height, 0x9A6263u);

  canvas.setFont(&lgfx::fonts::Font0);
  canvas.setTextDatum(middle_center);
  canvas.setTextSize(2);
  canvas.setTextColor(enabled || holdMs == ui::kConfirmMs ? kWhite : 0xC3B8B7);
  canvas.drawString("Hold to order", kHold.x + kHold.width / 2, kHold.y + kHold.height / 2);
  canvas.setTextColor(kWhite);
  canvas.drawString("Cancel", kCancel.x + kCancel.width / 2, kCancel.y + kCancel.height / 2);
}

void orderedScreen(const ui::Cart& cart, bool dryRun) {
  constexpr int center = kWidth / 2;
  constexpr int width = kWidth - 24;
  canvas.fillSprite(kCartBackground);
  canvas.setTextDatum(middle_center);
  canvas.setTextSize(1);
  if (dryRun) {
    canvas.fillRoundRect(center - 58, 24, 116, 30, 5, kTooth);
    canvas.setFont(&lgfx::fonts::Font2);
    canvas.setTextColor(kCartBackground);
    canvas.drawString("DRY RUN", center, 39);
  } else {
    canvas.fillCircle(center, 39, 19, 0x2B5D49u);
    canvas.drawWideLine(center - 9, 39, center - 3, 45, 2, 0xBBF3D5u);
    canvas.drawWideLine(center - 3, 45, center + 9, 33, 2, 0xBBF3D5u);
  }

  canvas.setFont(&lgfx::fonts::Font2);
  canvas.setTextColor(kSecondaryText);
  canvas.drawString(dryRun ? "Nothing ordered" : "Ordered", center, 73);
  canvas.setFont(&lgfx::fonts::efontJA_16);
  canvas.setTextSize(1.5f);
  canvas.setTextColor(kWhite);
  fittedLine(cart.store, center, 111, width);
  drawTotal(cart.total, center, 153, width, 1.25f);
  canvas.setTextSize(1);
  canvas.setFont(&lgfx::fonts::efontJA_16);
  canvas.setTextColor(kSecondaryText);
  if (!cart.eta.isEmpty()) fittedLine("ETA " + cart.eta, center, 191, width);
}

// ---- Lab layout: beaver in the corner, headline beside it, session rows below (colors from the lab page) ----
constexpr uint32_t kScreen = 0x0E1A1D;
constexpr uint32_t kInk = 0xF1E6CC;
constexpr uint32_t kDim = 0x86A59E;
constexpr uint32_t kWaitText = 0xFFC46B;
constexpr uint32_t kErrorText = 0xFF9C8C;
constexpr uint32_t kDoneText = 0x7FE0A6;
constexpr int kMargin = 14;
constexpr int kRowsTop = ui::kBeaver.y + ui::kBeaver.height + 8;
constexpr int kRowHeight = 26;
constexpr int kBarTop = 206;  // the usage bar: logo, then label, percent and a thin meter per limit
constexpr int kHeadX = ui::kBeaver.x + ui::kBeaver.width + 12;
constexpr int kHeadWidth = kWidth - kHeadX - 10;
constexpr int kMaxLines = 6;

uint32_t statusColor(ui::RowState state) {
  switch (state) {
    case ui::RowState::Waiting:  return kWaitText;
    case ui::RowState::Error:    return kErrorText;
    case ui::RowState::Finished: return kDoneText;
    case ui::RowState::Working:  break;
  }
  return kInk;
}

uint32_t agentColor(const String& agent) {
  if (agent.startsWith("Devin")) return 0x7FD1C2;
  if (agent.startsWith("Codex")) return 0xB7C4FF;
  return 0xE8946F;  // Claude Code
}

// A board row's agent ("Claude Code", "Codex", "Devin") as the logo the usage line draws; "" for anything else.
const char* agentLogo(const String& agent) {
  return agent.startsWith("Claude") ? "claude" : agent.startsWith("Codex") ? "codex" : agent.startsWith("Devin") ? "devin" : "";
}

const char* moodWord(Mood mood) {
  switch (mood) {
    case Mood::Thinking: return "Thinking";
    case Mood::Error:    return "Error";
    case Mood::Tracking: return "On its way";
    case Mood::Asleep:   return "Asleep";
    default:             return "";
  }
}

String elapsed(uint32_t seconds) {
  if (seconds < 60) return String(seconds) + "s";
  if (seconds < 3600) return String(seconds / 60) + "m";
  return String(seconds / 3600) + "h " + String((seconds % 3600) / 60) + "m";
}

// A row's time (Dec 4): how long it has been running while it works; otherwise how long ago it last did
// something ("12m ago", "3h ago"), so an old chat reads as old instead of as a long task.
String rowTime(const ui::BoardRow& row, uint32_t seconds) {
  if (row.state == ui::RowState::Working) return elapsed(seconds);
  if (seconds < 60) return "now";
  if (seconds < 3600) return String(seconds / 60) + "m ago";
  if (seconds < 86400) return String(seconds / 3600) + "h ago";
  return String(seconds / 86400) + "d ago";
}

// The prompt cache's last ten minutes on an idle Claude Code row (backend/cache_watch.py): "cache 9m", in orange,
// counted down on the device from what the board said. Otherwise the row's usual time.
uint32_t cacheWarnSeconds = 600;  // the lab's cache_warn: ten minutes, or half of a shorter cache

bool cacheEnding(const ui::BoardRow& row, uint32_t extra) {
  return row.state != ui::RowState::Working && row.cache > extra && row.cache - extra <= cacheWarnSeconds;
}

String rowClock(const ui::BoardRow& row, uint32_t extra) {
  if (cacheEnding(row, extra)) return "cache " + String((row.cache - extra + 59) / 60) + "m";
  return rowTime(row, row.age + extra);
}

void ellipsize(String& line, int width) {
  if (canvas.textWidth(line) <= width) return;
  while (!line.isEmpty() && canvas.textWidth(line + "...") > width) line.remove(line.length() - 1);
  line += "...";
}

// Word-wraps into at most maxLines lines of `width` pixels in the current font; text that does not fit ends in "...".
int wrap(const String& raw, int width, String* lines, int maxLines) {
  const String text = plain(raw);
  int count = 0;
  bool truncated = false;
  String line;
  size_t start = 0;
  while (start < text.length()) {
    const int space = text.indexOf(' ', start);
    const size_t end = space < 0 ? text.length() : static_cast<size_t>(space);
    const String word = text.substring(start, end);
    start = end + 1;
    if (word.isEmpty()) continue;
    const String combined = line.isEmpty() ? word : line + " " + word;
    if (line.isEmpty() || canvas.textWidth(combined) <= width) {
      line = combined;
      continue;
    }
    if (count == maxLines - 1) {
      truncated = true;
      break;
    }
    lines[count++] = line;
    line = word;
  }
  if (!line.isEmpty() && count < maxLines) lines[count++] = line;
  for (int i = 0; i < count; ++i) ellipsize(lines[i], width);
  if (truncated && count > 0 && !lines[count - 1].endsWith("...")) {
    lines[count - 1] += " ...";
    ellipsize(lines[count - 1], width);
  }
  return count;
}

void textBlock(const String& raw, int x, int y, int width, int maxLines, const lgfx::IFont* font,
               uint32_t color, int centerInHeight = 0) {
  if (raw.isEmpty()) return;
  canvas.setFont(font);
  canvas.setTextSize(1);
  canvas.setTextDatum(top_left);
  canvas.setTextColor(color);
  String lines[kMaxLines];
  const int count = wrap(raw, width, lines, std::min(maxLines, kMaxLines));
  const int lineHeight = canvas.fontHeight();
  const int top = centerInHeight ? y + std::max(0, (centerInHeight - count * lineHeight) / 2) : y;
  for (int i = 0; i < count; ++i) canvas.drawString(lines[i], x, top + i * lineHeight);
}

void headline(const String& text, uint32_t color) {
  String upper = text;
  upper.toUpperCase();
  textBlock(upper, kHeadX, ui::kBeaver.y, kHeadWidth, 2, &lgfx::fonts::FreeSansBold12pt7b, color,
            ui::kBeaver.height);
}

// Row status as an icon instead of a word: spinning dots while working, a check when done, a blinking "!" when it
// needs you, a cross on an error.
void statusIcon(ui::RowState state, int cx, int cy, uint32_t frame) {
  switch (state) {
    case ui::RowState::Working: {
      static const int8_t kDots[8][2] = {{6, 0}, {4, 4}, {0, 6}, {-4, 4}, {-6, 0}, {-4, -4}, {0, -6}, {4, -4}};
      const int head = frame % 8;
      for (int k = 0; k < 8; ++k) {
        const int behind = (head - k + 8) % 8;
        const uint32_t color = behind == 0 ? 0xBFE9F7u : behind == 1 ? 0x6CBAD3u : behind == 2 ? 0x3E7486u : 0x24383Cu;
        canvas.fillCircle(cx + kDots[k][0], cy + kDots[k][1], 1, color);
      }
      break;
    }
    case ui::RowState::Finished:
      canvas.drawWideLine(cx - 5, cy, cx - 2, cy + 4, 1.3f, 0x66E68Cu);
      canvas.drawWideLine(cx - 2, cy + 4, cx + 5, cy - 4, 1.3f, 0x66E68Cu);
      break;
    case ui::RowState::Waiting:
      if ((frame / 4) % 2 == 0) {
        canvas.fillCircle(cx, cy, 7, 0xFFB347u);
        canvas.fillRect(cx - 1, cy - 4, 2, 5, 0x1C1208u);
        canvas.fillRect(cx - 1, cy + 2, 2, 2, 0x1C1208u);
      } else {
        canvas.drawCircle(cx, cy, 7, 0xFFB347u);
      }
      break;
    case ui::RowState::Error:
      canvas.drawWideLine(cx - 4, cy - 4, cx + 4, cy + 4, 1.3f, 0xFF7B6Bu);
      canvas.drawWideLine(cx - 4, cy + 4, cx + 4, cy - 4, 1.3f, 0xFF7B6Bu);
      break;
  }
}

// The first two rows sit beside the beaver, the next three under it: no space spent on a "2 working" headline.
// Each row is two lines (what it does; where and who), about 30 pixels.
constexpr int kBesideRows = 2;
constexpr int kBesideRowHeight = 33;
constexpr int kUnderRowHeight = 36;
// A name too long for its row scrolls once, slowly, then the next long one takes its turn: the user always sees the
// tab's real name, and only one line moves at a time.
constexpr uint32_t kScrollPauseMs = 1500;
constexpr int kScrollSpeed = 24;  // pixels per second
constexpr int kScrollGap = 40;

struct Slot {
  int x, y, width;
};

Slot slotFor(int i) {
  if (i < kBesideRows) return {kHeadX, ui::kBeaver.y + 2 + i * kBesideRowHeight, kWidth - kHeadX - 10};
  return {kMargin, kRowsTop + (i - kBesideRows) * kUnderRowHeight, kWidth - 2 * kMargin};
}

// Room for the title: the row minus the icon and the time.
int titleRoom(const Slot& slot, const String& time) { return slot.width - 20 - canvas.textWidth(time) - 8; }

// One row: status icon, the session's real name, the time on the right; then "repo / agent" small.
// `offset` < 0 cuts a long name with "..."; otherwise the name is drawn shifted left by `offset` pixels and repeated
// after a gap, so the scroll loops seamlessly.
void boardRow(const ui::BoardRow& row, const Slot& slot, uint32_t frame, uint32_t extra, int32_t offset) {
  statusIcon(row.state, slot.x + 7, slot.y + 8, frame);
  canvas.setFont(&lgfx::fonts::efontJA_16);
  canvas.setTextSize(1);
  const String time = rowClock(row, extra);
  canvas.setTextDatum(top_right);
  canvas.setTextColor(cacheEnding(row, extra) ? ds::kOrange : kDim);
  canvas.drawString(time, slot.x + slot.width, slot.y);
  const int room = titleRoom(slot, time);
  const String title = plain(row.title.isEmpty() ? row.tag : row.title);
  canvas.setTextDatum(top_left);
  canvas.setTextColor(row.state == ui::RowState::Waiting ? kWaitText
                      : row.state == ui::RowState::Error ? kErrorText : kInk);
  if (offset < 0 || canvas.textWidth(title) <= room) {
    fittedLine(title, slot.x + 20, slot.y, room);
  } else {
    canvas.setClipRect(slot.x + 20, slot.y, room, 18);
    canvas.drawString(title, slot.x + 20 - offset, slot.y);
    canvas.drawString(title, slot.x + 20 - offset + canvas.textWidth(title) + kScrollGap, slot.y);
    canvas.clearClipRect();
  }
  if (!row.where.isEmpty()) {  // where and who, small: two chats in one repo, or one name in two repos, told apart
    canvas.setFont(&lgfx::fonts::efontJA_12);
    canvas.setTextColor(kDim);
    fittedLine(plain(row.where), slot.x + 20, slot.y + 17, slot.width - 20);
  }
}

void boardRows(const ui::Board& board, uint32_t frame, bool beside, bool under) {
  const uint32_t extra = (millis() - board.receivedAt) / 1000;
  const int first = beside ? 0 : kBesideRows;
  const int last = under ? board.rowCount : std::min<int>(board.rowCount, kBesideRows);
  // Which shown rows have a name too long for them, and how long each one's scroll takes.
  canvas.setFont(&lgfx::fonts::efontJA_16);
  canvas.setTextSize(1);
  uint32_t cycle[5] = {0, 0, 0, 0, 0};
  uint32_t total = 0;
  for (int i = first; i < last; ++i) {
    const ui::BoardRow& row = board.rows[i];
    const int width = canvas.textWidth(plain(row.title.isEmpty() ? row.tag : row.title));
    if (width > titleRoom(slotFor(i), rowClock(row, extra))) {
      cycle[i] = kScrollPauseMs + static_cast<uint32_t>(width + kScrollGap) * 1000 / kScrollSpeed;
      total += cycle[i];
    }
  }
  int active = -1;
  uint32_t local = 0;
  if (total) {
    uint32_t t = millis() % total;
    for (int i = first; i < last && active < 0; ++i) {
      if (!cycle[i]) continue;
      if (t < cycle[i]) {
        active = i;
        local = t;
      } else {
        t -= cycle[i];
      }
    }
  }
  for (int i = first; i < last; ++i) {
    const int32_t offset = i != active ? -1
        : local < kScrollPauseMs ? 0 : static_cast<int32_t>((local - kScrollPauseMs) * kScrollSpeed / 1000);
    boardRow(board.rows[i], slotFor(i), frame, extra, offset);
  }
  if (under && !board.footer.isEmpty() && board.usageCount == 0 && board.rowCount <= kBesideRows) {
    canvas.setTextDatum(top_left);
    canvas.setTextColor(kDim);
    fittedLine(plain(board.footer), kMargin, kHeight - 22, kWidth - 2 * kMargin);
  }
}

// Same colors as the usage monitor's dark theme.
uint32_t toneColor(ui::Tone tone, bool stale) {
  if (stale) return kDim;
  switch (tone) {
    case ui::Tone::Good:   return 0x66E68C;
    case ui::Tone::Ahead:  return 0xFFBA52;
    case ui::Tone::Over:   return 0xFF7D7D;
    case ui::Tone::Dim:    return kDim;
    case ui::Tone::Normal: break;
  }
  return kInk;
}

const uint32_t* logoPixels(const String& name) {
  if (name == "claude") return kLogo_claude;
  if (name == "codex") return kLogo_codex;
  if (name == "openai") return kLogo_openai;
  if (name == "devin") return kLogo_devin;
  return nullptr;
}

// ARGB logo blended onto the screen color, so its rounded corners stay smooth.
void drawLogo(const uint32_t* argb, int x, int y) {
  for (int j = 0; j < kLogoSize; ++j) {
    for (int i = 0; i < kLogoSize; ++i) {
      const uint32_t p = argb[j * kLogoSize + i];
      const uint32_t a = p >> 24;
      if (a < 8) continue;
      const auto mix = [a](uint32_t fg, uint32_t bg) { return (fg * a + bg * (255 - a)) / 255; };
      const uint32_t r = mix((p >> 16) & 0xFF, (kScreen >> 16) & 0xFF);
      const uint32_t g = mix((p >> 8) & 0xFF, (kScreen >> 8) & 0xFF);
      const uint32_t b = mix(p & 0xFF, kScreen & 0xFF);
      canvas.drawPixel(x + i, y + j, (r << 16) | (g << 8) | b);
    }
  }
}

String itemNumber(const ui::UsageItem& item) { return item.value.isEmpty() ? String(item.pct) + "%" : plain(item.value); }

int itemWidth(const ui::UsageItem& item) {
  return canvas.textWidth(plain(item.label) + " ") + canvas.textWidth(itemNumber(item));
}

// Logo, then "label pct%" with a thin meter under it, per limit ("month $3.54" with no meter for an amount).
// Draws the whole line from x and returns its width.
constexpr int kUsageItemGap = 8, kUsageGroupGap = 8, kUsageLogoGap = 4;

int usageLine(const ui::Board& board, int x, bool draw) {
  const int start = x;
  bool any = false;
  for (int g = 0; g < board.usageCount; ++g) {
    const ui::UsageGroup& group = board.usage[g];
    if (!group.count) continue;
    if (any) x += kUsageGroupGap;
    any = true;
    const uint32_t* logo = logoPixels(group.logo);
    if (logo) {
      if (draw) drawLogo(logo, x, kBarTop);
      x += kLogoSize + kUsageLogoGap;
    }
    for (int i = 0; i < group.count; ++i) {
      const ui::UsageItem& item = group.items[i];
      const String label = plain(item.label) + " ";
      const int width = itemWidth(item);
      if (draw) {
        const uint32_t color = toneColor(item.tone, group.stale);
        canvas.setTextColor(kDim);
        canvas.drawString(label, x, kBarTop + 2);
        canvas.setTextColor(color);
        canvas.drawString(itemNumber(item), x + canvas.textWidth(label), kBarTop + 2);
        canvas.fillRect(x, kBarTop + 20, width, 2, 0x24383Cu);
        if (item.value.isEmpty()) canvas.fillRect(x, kBarTop + 20, width * std::min<int>(item.pct, 100) / 100, 2, color);
      }
      x += width + (i + 1 < group.count ? kUsageItemGap : 0);
    }
  }
  return x - start;
}

bool usageMoving = false;  // the usage line is wider than the screen: it slides (ui::animating)

// The usage line under the rows. When every agent does not fit (Claude, Codex and Devin), it slides like a long chat
// name instead of dropping one (Dec 4): 2 s still at the start, then about 25 px a second, looping.
void usageBar(const ui::Board& board) {
  const int right = kWidth - kMargin;
  canvas.drawFastHLine(kMargin, kBarTop - 6, kWidth - 2 * kMargin, 0x24383Cu);
  canvas.setFont(&lgfx::fonts::Font2);
  canvas.setTextSize(1);
  canvas.setTextDatum(top_left);
  const int width = usageLine(board, 0, false);
  usageMoving = width > right - kMargin;
  if (!usageMoving) {
    usageLine(board, kMargin, true);
    return;
  }
  constexpr int kLoopGap = 40;
  constexpr uint32_t kStillMs = 2000, kMsPerPx = 40;
  const int period = width + kLoopGap;
  const uint32_t t = millis() % (kStillMs + period * kMsPerPx);
  const int offset = t < kStillMs ? 0 : static_cast<int>((t - kStillMs) / kMsPerPx);
  canvas.setClipRect(kMargin, kBarTop - 4, right - kMargin, 28);
  usageLine(board, kMargin - offset, true);
  usageLine(board, kMargin - offset + period, true);
  canvas.clearClipRect();
}

void boardCard(const ui::Board& board) {
  String agent = plain(board.cardAgent);
  agent.toUpperCase();
  canvas.setFont(&lgfx::fonts::Font2);
  canvas.setTextSize(1);
  // The agent's logo, then its name: which agent finished at a glance (Ram's idea).
  int x = kMargin;
  const String& name = board.cardAgent;
  if (const uint32_t* logo = logoPixels(name.startsWith("Codex") ? "codex" : name.startsWith("Devin") ? "devin" : "claude")) {
    drawLogo(logo, x, kRowsTop);
    x += kLogoSize + 6;
  }
  const int pillWidth = std::min<int>(canvas.textWidth(agent) + 16, kWidth - kMargin - x);
  canvas.fillRoundRect(x, kRowsTop, pillWidth, 22, 5, agentColor(board.cardAgent));
  canvas.setTextDatum(middle_left);
  canvas.setTextColor(0x1C1208u);
  canvas.drawString(agent, x + 8, kRowsTop + 11);
  textBlock(board.cardTitle, kMargin, kRowsTop + 30, kWidth - 2 * kMargin, 2, &lgfx::fonts::FreeSansBold12pt7b, kInk);
}


// ---- The main screen of the approved display system (ds.h): status bar, a large summary, the agents as an iOS
// grouped list across the full width, the usage line and the page dots. With no agents, the limits fill the screen.
int32_t clockSeconds = -1;
uint8_t dotsCount = 0, dotsCurrent = 0;

constexpr int kListTop = 58, kListRow = 42, kListRows = 5, kListHeight = 130;
// With the New task button under the beaver (Dec 5 design) the list starts a little lower, and is as much shorter.
constexpr int kTaskListTop = 64, kTaskListHeight = 124;
// The button as drawn, at the right end of the header row (Dec 5: green, and the row's status on the left so the
// line is never half empty); its touch area (ui::newTaskButton) is larger.
constexpr ui::Box kNewTaskShown{ds::kW - ds::kMargin - 128, 26, 128, 34};
constexpr int kHeaderHeight = 40;
constexpr ui::Box kListTask{ds::kW - ds::kMargin - 78, 5, 78, 30};
constexpr ui::Box kListTaskTap{kListTask.x - 4, 0, ds::kW - kListTask.x + 4, kHeaderHeight};
bool shownListTask = false;

// The New task button: a plus and its label, green like Yes and Order (the beaver's primary actions), dark text. A plus,
// not the microphone: on this beaver the microphone means hold to talk, and this button never records.
void newTaskButtonShown(const ui::Box& b = kNewTaskShown) {
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, ds::kGreen);
  constexpr int kIcon = 18, kGap = 6, kBar = 14, kThick = 3;
  const String label = "New task";
  const int left = b.x + (b.width - (kIcon + kGap + ds::width(ds::Type::Headline, label))) / 2;
  const int cx = left + kIcon / 2, cy = b.y + b.height / 2;
  canvas.fillRoundRect(cx - kBar / 2, cy - kThick / 2, kBar, kThick, 1, 0x000000);  // two short bars: a plus
  canvas.fillRoundRect(cx - kThick / 2, cy - kBar / 2, kThick, kBar, 1, 0x000000);
  ds::text(ds::Type::Headline, 0x000000, label, left + kIcon + kGap, cy, 0, middle_left, ds::kGreen);
}
// Up to three agents: two-line rows (name, then where). Four or five, the impatient case with many agents: one-line
// rows that share the same space, so every agent is on screen and every row can be touched (Dec 3 user test).
int listShown = 0, listRow = kListRow, listTop = kListTop;
bool namesMoving = false;  // a chat name on the list is scrolling: frames come faster (ui::animating)

ui::Box mainRowBox(int i) { return {8, listTop + i * listRow, ds::kW - 16, listRow}; }

void boardClock(int x, int y, uint32_t color) {
  if (clockSeconds >= 0) {
    const int hours = clockSeconds / 3600, minutes = clockSeconds / 60 % 60;
    char clock[8];
    snprintf(clock, sizeof clock, "%d:%02d", hours % 12 == 0 ? 12 : hours % 12, minutes);
    ds::text(ds::Type::Subhead, color, clock, x, y);
  }
}

// Return the right edge still available for text, including a gap before the icons.
int statusIcons(const ui::Board& board, int y, uint32_t color = ds::kLabel, uint32_t bg = ds::kBg,
                int right = ds::kW - ds::kMargin) {
  if (board.muted || board.chimeMode) {
    ds::icon(board.muted ? ds::Icon::Mute : ds::Icon::Chime, right - 15, y, 15, color, bg);
    right -= 21;
  }
  if (board.focus) {
    ds::icon(ds::Icon::Moon, right - 15, y, 15, color, bg);
    right -= 21;
  }
  if (net::remoteConnected()) {
    const int cx = right - 8, cy = y + 7;
    canvas.drawCircle(cx, cy, 7, color);
    canvas.drawEllipse(cx, cy, 3, 7, color);
    canvas.drawFastHLine(cx - 7, cy, 15, color);
    right -= 21;
  }
  return right;
}

void mainStatusBar(const ui::Board& board, Mood mood, uint32_t frame) {
  ui::kit::beaver(ui::Box{ds::kMargin, 4, 24, 18}, mood, false, frame);
  boardClock(44, 7, ds::kLabel);
  statusIcons(board, 5);
  ds::grabber();
}

void deltaLabel(int cx, int cy) {
  const String label = (damDelta > 0 ? "+" : "") + String(damDelta);
  const int w = ds::width(ds::Type::Headline, label) + 12;
  cx = std::clamp(cx, 32 + w / 2, kWidth - 4 - w / 2);
  canvas.fillRoundRect(cx - w / 2, cy - 10, w, 20, 7, ds::kGroup);
  ds::text(ds::Type::Headline, damDelta > 0 ? ds::kGreen : ds::kOrange, label, cx, cy, 0, middle_center, ds::kGroup);
}

// Stand the logs on the same planks as the beaver. At zero only the two posts are left (Dec 15).
void dam(int32_t count, bool changed, Mood mood) {
  const int rows = count >= 20 ? 4 : count >= 10 ? 3 : count >= 5 ? 2 : count ? 1 : 0;
  // At the larger scale there are fewer art pixels beside the tail, especially when lying down.
  const bool expanded = art.width == kFullArt.width;
  const int left = expanded && mood != Mood::Fainted ? 54 : 59;
  const int right = expanded ? 74 : 82;
  for (int x : {left + 1, right - 4}) {
    pixel(x, 37, 3, 4, kDarkLog);
    pixel(x, 37, 3, 1, kBelly);
    pixel(x, 38, 1, 3, kLightLog);
  }
  for (int i = 0; i < rows; ++i) logPixel(left + i + i % 2, 36 - 5 * i, right - left - i * 2);
  if (changed) deltaLabel(artX((left + right) / 2), artY(41 - 5 * std::max(rows, 1)) - 14);
}

void fedPlusOne(int t) {
  const int x = artX(54 + t / 4), y = artY(23 - 2 * t);
  for (int d = 0; d <= 4; ++d) canvas.fillRect(x - 15 + d, y - 6 - d, 31 - 2 * d, 12 + 2 * d, ds::kGroup);

  // B's "+1" is Inter 15/700 fitted to 18 px. Keep just its ink from InterVariable.ttf (Dec 15).
  static constexpr uint8_t alpha[11][16] = {
    {  0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,  73, 208, 223, 218},
    {  0,   0,   0,  16,  32,  16,   0,   0,   0,   0,  12, 164, 255, 255, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,  48, 255, 190, 147, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,  37, 100,   1, 112, 255, 249},
    { 32,  57,  57, 156, 255, 156,  57,  57,  32,   0,   0,   0,   0, 112, 255, 249},
    {143, 255, 255, 255, 255, 255, 255, 255, 143,   0,   0,   0,   0, 112, 255, 249},
    { 72, 128, 128, 191, 255, 191, 128, 128,  72,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0, 128, 255, 128,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0,  48,  96,  48,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
    {  0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0, 112, 255, 249},
  };
  for (int j = 0; j < 11; ++j) {
    for (int i = 0; i < 16; ++i) {
      if (alpha[j][i]) canvas.fillRectAlpha(x - 8 + i, y - 5 + j, 1, 1, alpha[j][i], ds::kGreen);
    }
  }
}

void boardBeaver(const ui::Box& box, Mood mood, uint32_t frame, int32_t logs = -1, bool changed = false,
                 ui::Box* bag = nullptr) {
  art = box;
  beaver(mood, false, frame, true, true, bag);
  if (logs >= 0) dam(logs, changed, mood);
  if (mood == Mood::BellyPat && frame >= kPatPeak && frame < kPatPeak + 10) fedPlusOne(frame - kPatPeak);
  art = ui::kBeaver;
}

void lunchRow(const String& label) {
  const int cy = kLunch.y + kLunch.height / 2;
  ds::group(kLunch.x, kLunch.y, kLunch.width, kLunch.height);
  ds::icon(ds::Icon::Bag, ds::kMargin, cy - 11, 22, kBelly, ds::kGroup);
  const String words = plain(label);
  const int room = 290 - 44;  // up to the chevron: a long name takes the smaller type
  const ds::Type type = ds::width(ds::Type::Title, words) <= room ? ds::Type::Title : ds::Type::Headline;
  ds::text(type, ds::kLabel, words, 44, cy, room, middle_left, ds::kGroup);
  canvas.drawWideLine(298, cy - 5, 303, cy, 1.3f, ds::kLabel2);
  canvas.drawWideLine(298, cy + 5, 303, cy, 1.3f, ds::kLabel2);
}

void fedPill(const ui::Fed& fed, int frame) {
  const auto b = fedBox();
  const int cy = b.y + b.height / 2;
  const int h = b.height - 12;
  const uint32_t elapsed = burstAge(frame);
  // Several segments can arrive together. Keep the last reading until the first pat (Dec 15).
  int lit = fed.lit;
  if (frame >= 0 && frame < kPatPeak) {
    lit = fedEffect.previousLit >= 0 ? fedEffect.previousLit : std::max(0, lit - 1);
  } else if (frame >= kPatPeak && !lit) {
    lit = 1;  // give fedburst a segment to light on an empty meter (Dec 15)
  }
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, b.height / 2, ds::kLabel);
  ds::text(ds::Type::Subhead, kNose, "Fed", b.x + 8, cy, 0, middle_left, ds::kLabel);

  // Share the same space for other service totals, with two pixels between segments.
  constexpr int track = 64;
  const int count = std::min<int>(fed.of, track / 3);
  for (int i = 0; i < count; ++i) {
    const int x = b.x + 39 + i * track / count;
    const int w = (i + 1) * track / count - i * track / count - 2;
    const bool flash = i + 1 == lit && elapsed < kFedMs && (elapsed / kFedFlashMs) % 2 == 0;
    if (flash) canvas.fillRoundRect(x - 1, cy - h / 2 - 2, w + 2, h + 4, 2, kDarkTooth);
    const uint32_t color = flash ? 0xFFEB83 : i < lit ? kTooth : 0xE2D6C8;
    canvas.fillRoundRect(x, cy - h / 2, w, h, std::min(2, w / 2), color);
  }
  if (elapsed < kFedMs) {
    const auto label = fedLabelBox();
    canvas.fillRoundRect(label.x, label.y, label.width, label.height, label.height / 2, ds::kGroup);
    ds::text(ds::Type::Subhead, ds::kLabel, "+" + fed.step + " tokens", label.x + label.width / 2,
             label.y + label.height / 2, label.width - 12, middle_center, ds::kGroup);
  }
}

void bigFace(Mood mood, uint32_t frame, const ui::Board& board, bool changed, uint32_t now) {
  const String& lunch = forcedLunch.isEmpty() ? board.beaver.lunch : forcedLunch;
  shownLunch = !lunch.isEmpty();
  const auto& scene = shownLunch ? kMealArt : kFullArt;
  const int captionTop = scene.y + scene.height;
  const int captionHeight = kLunch.y + (shownLunch ? 0 : kLunch.height) - captionTop;
  const int cy = captionTop + captionHeight / 2;
  const int32_t logs = forcedDam >= 0 ? forcedDam : board.beaver.dam;
  const String& eta = forcedBagEta.isEmpty() ? board.beaver.bagEta : forcedBagEta;
  const bool bag = !eta.isEmpty();
  shownBag = shownBagCaption = {};
  const int pat = fedEffect.showFrame(now);
  const Mood pose = pat >= 0 ? Mood::BellyPat : mood;
  boardBeaver(scene, pose, pat >= 0 ? pat : frame, logs, changed, bag ? &shownBag : nullptr);
  const auto& fed = forcedFed.of ? forcedFed : board.beaver.fed;
  if (fed.of) fedPill(fed, pat);
  else if (pat >= 0) fedPill({6, 8, "2.5M"}, pat);  // standalone console preview on an older service
  statusIcons(board, 7, pose == Mood::Asleep ? kWhite : kNose, poseFor(pose).sky);
  canvas.fillRoundRect(142, 4, 36, 5, 2, pose == Mood::Asleep ? 0x54638C : 0x79B6AB);

  String line = plain(board.beaver.line);
  if ((forcedMood != Mood::Idle && forcedMood != board.beaver.mood) || board.beaver.mood == Mood::Idle) {
    line = mood == Mood::Asleep ? "Quiet hours" : mood == Mood::Busy ? "2 working"
         : mood == Mood::Perked || mood == Mood::Hungry || mood == Mood::Panic || mood == Mood::Fainted
             ? "2 need you" : "All quiet";
  }
  boardClock(12, cy - 8, ds::kLabel2);
  constexpr int kMaxBagLabel = 152;  // leave room for the clock and mood even with a long USB preview
  // Dec 15 (Sahar): "26 logs" read strangely. The pile beside the beaver shows the dam, so only Lunch has a label.
  const String label = bag ? "Lunch " + plain(eta) : String();
  const int width = ds::width(ds::Type::Headline, label);
  const int right = 300 - (bag ? std::min(width, kMaxBagLabel) : width);
  const int cx = std::min(160, (60 + right) / 2);
  const int room = 2 * std::min(cx - 60, right - cx);
  ds::text(ds::width(ds::Type::LargeTitle, line) <= room ? ds::Type::LargeTitle : ds::Type::Title,
           ds::kLabel, line, cx, cy, room, middle_center);
  ds::text(ds::Type::Headline, kBelly, label, 308, cy, bag ? kMaxBagLabel : 0, middle_right);
  if (bag) shownBagCaption = {right + 4, captionTop, kWidth - right - 4, captionHeight};
  if (shownLunch) lunchRow(lunch);
  ds::pageDots(dotsCount, dotsCurrent, 230);
}

void listHeader(const ui::Board& board, const String& title, uint32_t color, int alsoWorking) {
  constexpr int cy = kHeaderHeight / 2;
  ds::grabber();
  int right = ds::kW - ds::kMargin;
  shownListTask = board.taskCount > 0;
  if (shownListTask) {
    ds::button(kListTask, "New task", ds::kGreen, ds::kBg, ds::Type::Subhead);
    right = kListTask.x - 6;
  }
  const int beforeIcons = right;
  right = statusIcons(board, cy - 7, ds::kLabel, ds::kBg, right);
  if (alsoWorking) {
    const String label = String(alsoWorking) + " working";
    const bool tight = shownListTask && beforeIcons - right > 21;
    const auto type = tight ? ds::Type::Footnote : ds::Type::Subhead;
    ds::text(type, ds::kLabel2, label, right, cy + 1, 0, middle_right);
    right -= ds::width(type, label) + 8;
  }
  const int room = right - ds::kMargin;
  const auto type = ds::width(ds::Type::LargeTitle, title) <= room ? ds::Type::LargeTitle
                  : ds::width(ds::Type::Button, title) <= room ? ds::Type::Button : ds::Type::Title;
  ds::text(type, color, title, ds::kMargin, cy, room, middle_left);
}

uint32_t usageTone(ui::Tone tone, bool stale) {
  if (stale) return ds::kLabel3;
  switch (tone) {
    case ui::Tone::Good:  return ds::kGreen;
    case ui::Tone::Ahead: return ds::kOrange;
    case ui::Tone::Over:  return ds::kRed;
    case ui::Tone::Dim:   return ds::kLabel2;
    case ui::Tone::Normal: break;
  }
  return ds::kLabel;
}

// One line at the bottom: per agent its logo, then "5h 28%  wk 75%  F 82%", and Devin's "month $3.63".
// Draws the line from x (or only measures it) and returns its width.
int mainUsageItems(const ui::Board& board, int x, int y, bool draw) {
  // Numbers only, colored by pace. The bars live on the Usage page.
  const int start = x;
  int end = x;
  for (int gi = 0; gi < board.usageCount; ++gi) {
    const ui::UsageGroup& group = board.usage[gi];
    if (!group.count) continue;
    if (draw) ds::logo(group.logo.c_str(), x, y, 16, ds::kBg);
    x += 21;
    for (int i = 0; i < group.count; ++i) {
      const ui::UsageItem& item = group.items[i];
      String label = plain(item.label);
      if (label == "w") label = "wk";  // "wk", not a lone "W" (Dec 4)
      if (label == "Fable") label = "F";
      const String number = item.value.isEmpty() ? String(item.pct) + "%" : plain(item.value);
      if (draw) ds::text(ds::Type::Caption, ds::kLabel2, label, x, y + 1);
      x += ds::width(ds::Type::Caption, label) + 2;
      if (draw) ds::text(ds::Type::Caption, usageTone(item.tone, group.stale), number, x, y + 1);
      x += ds::width(ds::Type::Caption, number);
      end = x;
      x += 7;
    }
    x += 3;
  }
  return end - start;
}

// When every agent does not fit on the line (Claude, Codex and Devin), it slides like a long chat name instead of
// dropping one (Dec 4): 2 s still at the start, then about 25 px a second, looping.
void mainUsageLine(const ui::Board& board, int y) {
  const int left = ds::kMargin, right = ds::kW - ds::kMargin;
  const int width = mainUsageItems(board, 0, y, false);
  usageMoving = width > right - left;
  if (!usageMoving) {
    mainUsageItems(board, left, y, true);
    return;
  }
  constexpr int kLoopGap = 40;
  constexpr uint32_t kStillMs = 2000, kMsPerPx = 40;
  const int period = width + kLoopGap;
  const uint32_t t = millis() % (kStillMs + period * kMsPerPx);
  const int offset = t < kStillMs || ds::still ? 0 : static_cast<int>((t - kStillMs) / kMsPerPx);  // still: shots
  canvas.setClipRect(left, y - 2, right - left, 22);
  mainUsageItems(board, left - offset, y, true);
  mainUsageItems(board, left - offset + period, y, true);
  canvas.clearClipRect();
}

// No agents running: the limits, one row per window, instead of an empty screen.
void mainLimits(const ui::Board& board) {
  int rows = 0;
  for (int gi = 0; gi < board.usageCount; ++gi) rows += board.usage[gi].count;
  rows = std::min(rows, 4);
  if (!rows) return;
  constexpr int kRow = 30;
  ds::group(8, listTop, ds::kW - 16, rows * kRow + 8);
  int y = listTop + 4, drawn = 0;
  for (int gi = 0; gi < board.usageCount && drawn < rows; ++gi) {
    const ui::UsageGroup& group = board.usage[gi];
    for (int i = 0; i < group.count && drawn < rows; ++i, ++drawn, y += kRow) {
      const ui::UsageItem& item = group.items[i];
      const uint32_t color = usageTone(item.tone, group.stale);
      if (i == 0) ds::logo(group.logo.c_str(), 20, y + 6, 18, ds::kGroup);
      String label = plain(item.label);
      if (label == "5h") label = "5 hours";
      else if (label == "wk" || label == "w") label = "Week";
      else if (label == "F") label = "Fable";
      ds::text(ds::Type::Headline, ds::kLabel, label, 48, y + 6, 0, top_left, ds::kGroup);
      ds::bar(120, y + 13, 130, 6, item.pct, color);
      ds::text(ds::Type::Headline, color, String(item.pct) + "%", ds::kW - 20, y + 6, 0, top_right, ds::kGroup);
    }
  }
}

// Between blinks the resting picture only changes when a label or the list times out (Dec 15).
void restUntilChange(uint32_t frame, uint32_t now, const ui::Board& board) {
  if (now / kFrameMs != frame) return;  // already crossed a frame edge while drawing
  const uint32_t untilBlink = kBlinkFrames - 1 - frame % kBlinkFrames;
  uint32_t wait = (frame + (untilBlink ? untilBlink : 1)) * kFrameMs - now;
  if (deltaEffect.start) wait = std::min(wait, kDeltaMs - (now - *deltaEffect.start));
  const uint32_t age = now - board.receivedAt;
  if (listWindow.start) {
    wait = std::min(wait, kListMs - (now - *listWindow.start));
    // Check only the few second boundaries before the next blink, using the same labels as the rows.
    for (uint32_t tick = 1000 - age % 1000; tick < wait; tick += 1000) {
      for (int i = 0; i < board.rowCount; ++i) {
        const auto& row = board.rows[i];
        if (rowClock(row, age / 1000) != rowClock(row, (age + tick) / 1000)) {
          wait = tick;
          break;
        }
      }
    }
  } else if (clockSeconds >= 0) {
    wait = std::min<uint32_t>(wait, (60 - clockSeconds % 60) * 1000 - age % 1000);
  }
  restUntil = now + wait;
}

Layout mainScreen(Mood mood, uint32_t frame, const ui::Board& board) {
  canvas.fillSprite(ds::kBg);
  namesMoving = usageMoving = false;
  restUntil.reset();
  const uint32_t now = millis();
  const bool hasFace = ui::hasBeaver(board.beaver);
  const bool changed = hasFace && deltaEffect.show(now, kDeltaMs);
  if (hasFace && !listWindow.show(now, kListMs)) {
    const bool chomping = biteEffect.show(now, 1000);
    mood = forcedMood != Mood::Idle ? forcedMood : board.beaver.mood;
    if (mood == Mood::Idle) mood = Mood::Resting;  // USB preview on an older service
    if (chomping) mood = Mood::Chomp;
    listShown = 0;
    bigFace(mood, frame, board, changed, now);
    if (mood == Mood::Resting && !fedEffect.start) restUntilChange(frame, now, board);
    return Layout::Face;
  }
  if (!hasFace) mainStatusBar(board, mood, frame);
  int waiting = 0, errors = 0, working = 0, done = 0;
  for (int i = 0; i < board.rowCount; ++i) {
    switch (board.rows[i].state) {
      case ui::RowState::Waiting:  ++waiting; break;
      case ui::RowState::Error:    ++errors; break;
      case ui::RowState::Working:  ++working; break;
      case ui::RowState::Finished: ++done; break;
    }
  }
  listShown = std::min<int>(board.rowCount, kListRows);
  const bool compact = listShown > 3;
  if (hasFace) {
    listTop = kHeaderHeight;
    listRow = compact ? (216 - listTop) / listShown : 50;  // leave the usage line under up to three rows
  } else {
    listTop = board.taskCount ? kTaskListTop : kListTop;
    listRow = compact ? (board.taskCount ? kTaskListHeight : kListHeight) / listShown : kListRow;
  }
  String title;
  uint32_t color = ds::kLabel;
  if (waiting) title = String(waiting) + (waiting == 1 ? " needs you" : " need you"), color = ds::kOrange;
  else if (errors) title = String(errors) + " hit an error", color = ds::kRed;
  else if (working) title = String(working) + " working";
  else if (done) title = "All done", color = ds::kGreen;
  else if (!hasFace && board.taskCount) title = "No agents running", color = ds::kLabel2;
  else title = "All quiet";

  if (hasFace) {
    listHeader(board, title, color, waiting || errors ? working : 0);
  } else if (board.taskCount) {
    ds::text(ds::Type::Title, color, title, ds::kMargin, kNewTaskShown.y + kNewTaskShown.height / 2,
             kNewTaskShown.x - ds::kMargin - 8, middle_left);
    newTaskButtonShown();
  } else {
    String rest;
    const auto add = [&rest](int n, const char* what) { if (n) rest += (rest.isEmpty() ? "" : " \xC2\xB7 ") + String(n) + what; };
    if (waiting) { add(errors, " error"); add(working, " working"); add(done, " done"); }
    else if (errors) { add(working, " working"); add(done, " done"); }
    else if (working) add(done, " done");
    if (!board.rowCount) rest = "No agents running";
    if (board.rowCount > kListRows) rest += (rest.isEmpty() ? "+" : " \xC2\xB7 +") + String(board.rowCount - kListRows) + " more";
    ds::text(ds::Type::LargeTitle, color, title, ds::kMargin, 28);
    const int restX = ds::kMargin + ds::width(ds::Type::LargeTitle, title) + 10;
    ds::text(ds::Type::Subhead, ds::kLabel2, rest, restX, 36, ds::kW - ds::kMargin - restX);
  }

  if (!board.rowCount) {
    mainLimits(board);
  } else {
    const int shown = listShown;
    ds::group(8, listTop, ds::kW - 16, shown * listRow);
    const uint32_t extra = (millis() - board.receivedAt) / 1000;
    namesMoving = usageMoving = false;
    for (int i = 0; i < shown; ++i) {
      const ui::BoardRow& row = board.rows[i];
      const auto box = mainRowBox(i);
      const int mid = box.y + box.height / 2, y = mid - kListRow / 2;
      switch (row.state) {  // the device's own status marks: turning dots, a check, an orange "!", a red cross
        case ui::RowState::Working:  ds::spinner(27, mid, compact ? 6 : 7, frame); break;
        case ui::RowState::Finished: ds::icon(ds::Icon::Check, 18, mid - 9, 18, ds::kGreen, ds::kGroup); break;
        case ui::RowState::Waiting:  ds::text(ds::Type::Button, ds::kOrange, "!", 27, mid, 0, middle_center, ds::kGroup); break;
        case ui::RowState::Error:    ds::icon(ds::Icon::Cross, 18, mid - 9, 18, ds::kRed, ds::kGroup); break;
      }
      // The agent's own small logo after the mark (Dec 5 review: five agents make the rows compact, without "repo /
      // agent", and two chats with similar names could not be told apart). The name gives up that room.
      // Dec 15 (Sahar): bigger, so the logo alone names the agent (the line under the name drops "Claude Code").
      const int logoSize = compact ? 18 : 22;
      const int textX = ds::logo(agentLogo(row.agent), 50 - logoSize / 2, mid - logoSize / 2, logoSize, ds::kGroup) ? 66 : 44;
      // The return mark ends the second line, or the only line on a compact row.
      const bool suggested = !ui::rowSuggestion(row, i).isEmpty();
      const int right = ds::kW - 20, timeX = right - (compact && suggested ? 20 : 0);
      const String time = rowClock(row, extra);
      ds::text(ds::Type::Subhead, cacheEnding(row, extra) ? ds::kOrange : ds::kLabel2, time, timeX,
               compact ? mid : y + 7, 0, compact ? middle_right : top_right, ds::kGroup);
      const int room = timeX - ds::width(ds::Type::Subhead, time) - 8 - textX;
      const String name = plain(row.title.isEmpty() ? row.tag : row.title);
      // A long name scrolls so you can read all of it, instead of ending in "..." (Dec 3).
      namesMoving |= ds::marquee(ds::Type::Headline, ds::kLabel, name, textX, compact ? mid : y + 5, room,
                                 compact ? middle_left : top_left, ds::kGroup, millis());
      if (!compact) {
        String where = plain(row.where);
        where.replace(" / ", " \xC2\xB7 ");
        ds::text(ds::Type::Caption, ds::kLabel2, where, textX, y + 24, right - textX - (suggested ? 20 : 0), top_left, ds::kGroup);
      }
      if (suggested) {
        const int x = right - 14, top = compact ? mid - 6 : y + 25;
        canvas.fillTriangle(x, top + 6, x + 5, top + 1, x + 5, top + 11, ds::kBlue);
        canvas.fillRect(x + 5, top + 5, 9, 2, ds::kBlue);
        canvas.fillRect(x + 12, top, 2, 6, ds::kBlue);
      }
      if (i + 1 < shown) ds::separator(44, box.y + box.height - 1, ds::kW - 8 - 44);
    }
    if (!hasFace || !compact) mainUsageLine(board, hasFace ? 196 : 192);
  }
  if (hasFace && changed) {
    art = {8, 227, 64, 48};
    logPixel(0, 0, 18);
    art = ui::kBeaver;
    deltaLabel(48, 229);
  }
  ds::pageDots(dotsCount, dotsCurrent, 230);
  if (hasFace && !working && !namesMoving && !usageMoving) restUntilChange(frame, now, board);
  return hasFace ? Layout::List : Layout::Other;
}


// Everything that is not the list: listening, what was heard, what the beaver says, no connection, the short card
// after a change. Same system as the main screen.
const ui::Countdown* cartTimer = nullptr;
bool orderLapsed = false;  // ui::setOrderLapsed

void stateScreen(Mood mood, const String& text, bool liveText, uint32_t frame, const ui::Board& board) {
  canvas.fillSprite(ds::kBg);
  if (mood != Mood::NoBackend) mainStatusBar(board, mood, frame);
  const int cx = ds::kW / 2;
  if (mood == Mood::NoBackend) {
    // First start (Dec 4): when only the USB console can fix it (nothing saved, or the saved Wi-Fi never joins), say
    // what to do. It keeps trying meanwhile.
    const net::Trouble trouble = net::trouble();
    if (trouble == net::Trouble::None) {
      // Which link is down (Dec 5 review: one "No connection" for both): the Wi-Fi, or the Mac on it.
      const bool wifi = net::wifiConnected();
      ds::spinner(cx, 92, 10, frame, ds::kLabel);
      ds::text(ds::Type::Title, ds::kLabel, wifi ? "Can't reach your Mac" : "Joining Wi-Fi", cx, 124, ds::kW - 24,
               top_center);
      ds::text(ds::Type::Caption, ds::kLabel2, wifi ? "Is it awake and running Busy Beaver?" : "Trying your saved networks",
               cx, 150, ds::kW - 24, top_center);
      return;
    }
    const bool trying = trouble == net::Trouble::WifiFailed;
    if (trying) ds::spinner(cx, 50, 10, frame, ds::kLabel);
    const char* title = trouble == net::Trouble::NoWifi ? "Set up Wi-Fi" : trying ? "Can't join Wi-Fi" : "Set the secret";
    const char* how = trying ? "Still trying. Check the network name and password over USB: firmware/README.md (USB setup)."
                             : "Connect USB to your Mac and follow firmware/README.md (USB setup).";
    int y = trying ? 74 : 62;
    ds::text(ds::Type::Title, ds::kLabel, title, cx, y, 0, top_center);
    y += 32;
    for (const String& line : ds::wrap(ds::Type::Body, how, ds::kW - 40)) {
      ds::text(ds::Type::Body, ds::kLabel2, line, cx, y, 0, top_center);
      y += 20;
    }
    if (trouble != net::Trouble::NoSecret) {
      ds::text(ds::Type::Body, ds::kLabel2, "Use a 2.4 GHz network.", cx, y + 10, 0, top_center);
    }
    return;
  }
  if (mood == Mood::Listening) {
    for (int i = 0; i < 8; ++i) {  // a live-looking level meter
      const int h = 12 + static_cast<int>((frame * 7 + i * 13) % 34);
      canvas.fillRoundRect(cx - 50 + i * 13, 96 - h / 2, 6, h, 3, ds::kOrange);
    }
    ds::text(ds::Type::Title, ds::kLabel, "Listening...", cx, 138, 0, top_center);
    ds::text(ds::Type::Caption, ds::kLabel2, "Release to see what I heard", cx, 162, 0, top_center);
    // A hold records at most 15 s, then stops by itself: the bar shows how much is left (Dec 3 user test).
    const uint8_t used = audio::recordedPercent();
    ds::bar(60, 188, ds::kW - 120, 6, used, used >= 80 ? ds::kOrange : ds::kLabel2);
    ds::text(ds::Type::Footnote, ds::kLabel3, used >= 80 ? "Almost at 15 seconds" : "Up to 15 seconds", cx, 200, 0, top_center);
    return;
  }
  if (board.card && !liveText) {  // the short card after a change: who, what happened, which chat
    const String agent = plain(board.cardAgent).isEmpty() ? String("Claude Code") : plain(board.cardAgent);
    const int pill = ds::width(ds::Type::Caption, agent) + 16;
    canvas.fillRoundRect(ds::kMargin, 34, pill, 20, 7, ds::agentColor(agent));
    ds::text(ds::Type::Caption, 0x000000, agent, ds::kMargin + pill / 2, 44, 0, middle_center, ds::agentColor(agent));
    const bool needs = board.cardState == ui::RowState::Waiting, error = board.cardState == ui::RowState::Error;
    const uint32_t color = needs ? ds::kOrange : error ? ds::kRed : ds::kGreen;
    ds::text(ds::Type::LargeTitle, color, needs ? "Needs you" : error ? "Hit an error" : "Finished", ds::kMargin, 64);
    ds::paragraph(ds::Type::Title, ds::kLabel, plain(board.cardTitle), ds::kMargin, 100, ds::kW - 24, 3, 22);
    return;
  }
  if (text.isEmpty()) {
    ds::text(ds::Type::Title, ds::kLabel, moodWord(mood), cx, 110, 0, top_center);
    return;
  }
  // What the beaver heard (your words while thinking), what someone else is working on, or what is being said.
  // "I HEARD" only over your own words: DevinDash's progress under it read as if you had said it (food prototype).
  const bool busy = mood == Mood::Thinking, heard = busy && liveText;
  if (busy) ds::spinner(cx, 54, 9, frame, ds::kLabel);
  const char* label = heard ? "I HEARD" : board.food ? (busy ? "DEVIN IS WORKING" : "DEVINDASH") : busy ? "WORKING" : "BUSY BEAVER";
  ds::text(ds::Type::Footnote, ds::kLabel2, label, ds::kMargin + 4, busy ? 78 : 40);
  const int top = busy ? 94 : 56;
  ds::group(8, top, ds::kW - 16, 222 - top);
  ds::paragraph(ds::Type::Body, ds::kLabel, plain(text), 20, top + 10, ds::kW - 40, (222 - top - 16) / 20, 20, ds::kGroup);
}

// The cart, then the order.
bool ordersTest = false;
const char* const kOnlyReorders = "The Beaver only orders what you had before. Open DoorDash for something new.";

// Fill while held, then switch to the same orange undo countdown as Send (Dec 15).
void cartButtons(bool enabled, bool lapsed, uint32_t now, uint32_t holdMs, const String& label) {
  const bool counting = cartTimer && cartTimer->running();
  const ui::Box cancel = ui::kCancel, order = ui::kHold;
  if (counting && cartTimer->index == 1) ui::countdownButton(cancel, "Cancel", *cartTimer, now);
  else ds::button(cancel, "Cancel", counting ? ds::kGroup : ds::kFill, counting ? ds::kLabel3 : ds::kLabel, ds::Type::Button);
  if (counting && cartTimer->index == 0) ui::countdownButton(order, label, *cartTimer, now);
  else if (lapsed && !counting) ds::button(order, "Tap to hear the total again", ds::kFill, ds::kLabel, ds::Type::Subhead);
  else if (!enabled || counting) ds::button(order, "Check it first", ds::kGroup, ds::kLabel3, ds::Type::Subhead);
  else {
    const int cx = order.x + order.width / 2;
    canvas.fillRoundRect(order.x, order.y, order.width, order.height, 12, ds::kGreen);
    ds::text(ds::Type::Headline, 0x000000, label, cx, order.y + 21, order.width - 12, middle_center, ds::kGreen);
    if (holdMs) ds::bar(order.x + 12, order.y + 41, order.width - 24, 8, 100 * holdMs / ui::kConfirmMs, ds::kLabel);
    else ds::text(ds::Type::Subhead, 0x000000, "Hold 1.5 s", cx, order.y + 44, 0, middle_center, ds::kGreen);
  }
}

// A standalone cart can still show its details, but only a checked reorder may offer Order (Dec 15).
void cartScreen(const ui::Cart& cart) {
  canvas.fillSprite(ds::kBg);
  ds::text(ds::Type::Caption, ds::kLabel2, "Review your order", ds::kMargin, 10);
  if (ordersTest) {  // before Order, not only after it: a test spends nothing (Dec 3 user tests)
    const String tag = "Test, no charge";
    const int w = ds::width(ds::Type::Caption, tag) + 14;
    canvas.fillRoundRect(ds::kW - ds::kMargin - w, 6, w, 18, 6, ds::kOrange);
    ds::text(ds::Type::Caption, 0x000000, tag, ds::kW - ds::kMargin - w / 2, 15, 0, middle_center, ds::kOrange);
  }
  int rows = 0;
  for (const auto& item : cart.items) rows += item.length() ? 1 : 0;
  rows = std::min(rows, 2);
  const int h = 30 + rows * 22 + 54;
  ds::group(8, 28, ds::kW - 16, h);
  // Where it goes, when DevinDash named it (the lab launcher's state.address), on the restaurant's line: "To Home".
  const String to = cart.address.isEmpty() ? String() : "To " + plain(cart.address);
  const int toWidth = to.isEmpty() ? 0 : std::min(110, ds::width(ds::Type::Subhead, to)) + 10;
  if (!to.isEmpty()) ds::text(ds::Type::Subhead, ds::kLabel2, to, ds::kW - 20, 39, 110, top_right, ds::kGroup);
  ds::text(ds::Type::Title, ds::kLabel, cart.store.isEmpty() ? String("Your cart") : plain(cart.store), 20, 36,
           ds::kW - 40 - toWidth, top_left, ds::kGroup);
  int y = 62;
  for (int i = 0, shown = 0; i < static_cast<int>(cart.items.size()) && shown < rows; ++i) {
    if (!cart.items[i].length()) continue;
    ds::text(ds::Type::Body, ds::kLabel, plain(cart.items[i]), 20, y, ds::kW - 40, top_left, ds::kGroup);
    y += 22;
    ++shown;
  }
  ds::separator(20, y + 2, ds::kW - 40);
  ds::text(ds::Type::Body, ds::kLabel2, "Total with tip", 20, y + 8, 0, top_left, ds::kGroup);
  ds::text(ds::Type::Headline, ds::kLabel, cart.total, ds::kW - 20, y + 8, 0, top_right, ds::kGroup);
  if (!cart.eta.isEmpty()) {
    ds::text(ds::Type::Body, ds::kLabel2, "Arrives in", 20, y + 30, 0, top_left, ds::kGroup);
    ds::text(ds::Type::Headline, ds::kLabel, plain(cart.eta), ds::kW - 20, y + 30, 0, top_right, ds::kGroup);
  }
  ds::button(ui::kWorkCancel, "Cancel", ds::kFill, ds::kLabel, ds::Type::Headline);
}

void testTag() {
  if (!ordersTest) return;
  const String tag = "Test, no charge";
  const int w = ds::width(ds::Type::Caption, tag) + 14;
  canvas.fillRoundRect(ds::kW - ds::kMargin - w, 6, w, 18, 6, ds::kOrange);
  ds::text(ds::Type::Caption, 0x000000, tag, ds::kW - ds::kMargin - w / 2, 15, 0, middle_center, ds::kOrange);
}

// The cart's first line names how it comes and where (Dec 9): a filled pill with the method's word, then the place
// ("PICKUP at 1 Example St", "DELIVERY to Home"). One constant holds the wording, so its variants can be rendered on the
// device for Sahar to pick. [0] pickup, [1] delivery.
struct MethodPill {
  const char* word;
  const char* where;
};
const MethodPill kCartPill[2] = {{"PICKUP", "at "}, {"DELIVERY", "to "}};

// A checked reorder (ui::orderable): everything you are about to order again, before Order. How it comes and where,
// the restaurant, every item with its customizations, the total, and which past order it repeats.
void reorderCartScreen(const ui::Cart& cart, bool enabled, uint32_t now, uint32_t holdMs) {
  canvas.fillSprite(ds::kBg);
  const bool pickup = cart.fulfillment == "pickup";
  const MethodPill& pill = kCartPill[pickup ? 0 : 1];
  // The pill's word always shows whole; a long place ends in "..." before the test tag.
  const int pillW = ds::width(ds::Type::Caption, pill.word) + 14;
  const int tagW = ordersTest ? ds::width(ds::Type::Caption, "Test, no charge") + 14 + 8 : 0;
  canvas.fillRoundRect(ds::kMargin, 6, pillW, 18, 6, ds::kIndigo);
  ds::text(ds::Type::Caption, ds::kLabel, pill.word, ds::kMargin + pillW / 2, 15, 0, middle_center, ds::kIndigo);
  ds::text(ds::Type::Caption, ds::kLabel, String(pill.where) + plain(pickup ? cart.pickupFrom : cart.address),
           ds::kMargin + pillW + 6, 15, ds::kW - 2 * ds::kMargin - pillW - 6 - tagW, middle_left);
  testTag();
  ds::group(8, 28, ds::kW - 16, 124);
  ds::text(ds::Type::Title, ds::kLabel, plain(cart.reorderOf), 20, 36, ds::kW - 40, top_left, ds::kGroup);
  int y = 60, left = 3;  // three lines for the items, wrapped, with their customizations
  ui::cartCut = false;
  for (const auto& item : cart.reorderItems) {
    if (!item.length()) continue;
    if (left <= 0) {  // an item with no room left: never Order a cart you could not read (Codex, Dec 4)
      ui::cartCut = true;
      continue;
    }
    const int used = ds::paragraph(ds::Type::Subhead, ds::kLabel, plain(item), 20, y, ds::kW - 40, left, 16, ds::kGroup);
    ui::cartCut |= ds::lastCut;
    y += used * 16;
    left -= used;
  }
  const String same = ui::cartCut ? String("More than fits here. Check this cart in DoorDash.")
                      : cart.reorderRef.isEmpty() ? String("Same as last time") : "Same as " + plain(cart.reorderRef);
  const String timing = pickup ? " \xC2\xB7 ready in " : " \xC2\xB7 arrives in ";
  ds::text(ds::Type::Caption, ui::cartCut ? ds::kOrange : ds::kLabel2,
           same + (cart.eta.isEmpty() || ui::cartCut ? String("") : timing + plain(cart.eta)),
           20, y + 2, ds::kW - 40, top_left, ds::kGroup);  // right under the items (at most 110)
  ds::separator(20, 128, ds::kW - 40);
  // A pickup has no Dasher tip.
  ds::text(ds::Type::Body, ds::kLabel2, pickup ? "Total" : "Total with tip", 20, 132, 0, top_left, ds::kGroup);
  ds::text(ds::Type::Headline, ds::kLabel, cart.total, ds::kW - 20, 132, 0, top_right, ds::kGroup);
  // A cut cart is never ordered here at all.
  cartButtons(enabled && !ui::cartCut, orderLapsed && !ui::cartCut, now, holdMs, pickup ? "Order pickup" : "Order delivery");
}

// DevinDash's cart is not a reorder the lab launcher checked: no Order button, whatever arrives. Only Cancel.
void notReorderScreen(uint32_t now) {
  canvas.fillSprite(ds::kBg);
  canvas.fillCircle(17, 16, 5, ds::agentColor("Devin"));
  ds::text(ds::Type::Caption, ds::kLabel2, "DevinDash \xC2\xB7 Order again", 28, 9, 180);
  testTag();
  ds::group(8, 40, ds::kW - 16, 120);
  ds::paragraph(ds::Type::Title, ds::kLabel, kOnlyReorders, 20, 52, ds::kW - 40, 4, 24, ds::kGroup);
  const bool counting = cartTimer && cartTimer->running() && cartTimer->index == 1;
  if (counting) ui::countdownButton(ui::kWorkCancel, "Cancel", *cartTimer, now);
  else ds::button(ui::kWorkCancel, "Cancel", ds::kFill, ds::kLabel, ds::Type::Headline);
}

void placedScreen(const ui::Cart& cart, bool dryRun) {
  // When it was placed, so the arrival window and its bar follow the clock from there.
  static String key;
  static uint32_t placedMs = 0;
  static int32_t placedClock = -1;
  const String now = cart.store + cart.total;
  if (now != key) key = now, placedMs = millis(), placedClock = clockSeconds;
  canvas.fillSprite(ds::kBg);
  const int cx = ds::kW / 2;
  const bool pickup = cart.fulfillment == "pickup";  // nothing arrives and no courier: you go and get it (Dec 9)
  if (dryRun) {
    canvas.fillRoundRect(cx - 50, 18, 100, 24, 8, ds::kOrange);
    ds::text(ds::Type::Subhead, 0x000000, "Test only", cx, 30, 0, middle_center, ds::kOrange);
  } else {
    canvas.fillArc(cx, 36, 22, 19, 0, 360, ds::kGreen);
    ds::icon(ds::Icon::Check, cx - 12, 24, 24, ds::kGreen, ds::kBg);
  }
  ds::text(ds::Type::LargeTitle, ds::kLabel, dryRun ? "Nothing ordered" : "Ordered", cx, 66, 0, top_center);
  ds::text(ds::Type::Caption, ds::kLabel2, plain(cart.store) + (cart.total.length() ? " \xC2\xB7 " + cart.total : String("")),
           cx, 96, ds::kW - 24, top_center);
  if (dryRun) {
    // Nothing was ordered, so no arrival time, bar or courier: they read as food on its way (Dec 3 user tests).
    ds::group(8, 122, ds::kW - 16, 64);
    ds::text(ds::Type::Headline, ds::kLabel, "No order was placed", 20, 132, ds::kW - 40, top_left, ds::kGroup);
    ds::text(ds::Type::Subhead, ds::kLabel2, pickup ? "Nothing charged. Nothing to pick up." : "Nothing charged. Nothing will arrive.",
             20, 156, ds::kW - 40, top_left, ds::kGroup);
    return;
  }
  // "30-40 min" -> an arrival window on the clock and a bar that fills on its own. Big and centered, no box: a box
  // around one line read like a text field (Dec 4).
  int lo = 0, hi = 0;
  sscanf(plain(cart.eta).c_str(), "%d%*[^0-9]%d", &lo, &hi);
  if (!hi) hi = lo;
  if (hi > 0 && placedClock >= 0) {
    const auto at = [](int32_t s) {
      char t[8];
      const int h = s / 3600 % 24, m = s / 60 % 60;
      snprintf(t, sizeof t, "%d:%02d", h % 12 == 0 ? 12 : h % 12, m);
      return String(t);
    };
    const String window = lo == hi ? at(placedClock + lo * 60) : at(placedClock + lo * 60) + " - " + at(placedClock + hi * 60);
    ds::text(ds::Type::Footnote, ds::kLabel2, pickup ? "READY AROUND" : "ARRIVES AROUND", cx, 122, 0, top_center);
    ds::text(ds::Type::LargeTitle, ds::kLabel, window, cx, 138, 0, top_center);
    const uint32_t gone = (millis() - placedMs) / 1000;
    ds::bar(48, 176, ds::kW - 96, 6, static_cast<int>(std::min<uint32_t>(100, gone * 100 / (hi * 60))), ds::kGreen);
    ds::text(ds::Type::Footnote, ds::kLabel2, "Ordered " + at(placedClock), cx, 188, 0, top_center);
  } else {
    const char* head = cart.eta.length() ? (pickup ? "READY IN" : "ARRIVES IN") : (pickup ? "FOR PICKUP" : "ON ITS WAY");
    ds::text(ds::Type::Footnote, ds::kLabel2, head, cx, 122, 0, top_center);
    if (cart.eta.length()) ds::text(ds::Type::LargeTitle, ds::kLabel, plain(cart.eta), cx, 138, 0, top_center);
  }
  const String where = !pickup ? String("Courier and map: in the DoorDash app")
                       : cart.pickupFrom.isEmpty() ? String("Pick it up at the store")
                       : "Pick it up at " + plain(cart.pickupFrom);
  ds::text(ds::Type::Footnote, ds::kLabel3, where, cx, 212, ds::kW - 24, top_center);
}

void labScreen(Mood mood, const String& text, bool speaking, uint32_t frame, const ui::Board& board,
               bool liveText) {
  canvas.fillSprite(kScreen);
  beaver(mood, speaking, frame);
  const bool live = board.show && mood != Mood::NoBackend;

  if (live && (board.focus || board.muted)) {  // MUTED: nothing is spoken; FOCUS: only what needs you is spoken
    const char* tag = board.muted ? "MUTED" : "FOCUS";
    canvas.setFont(&lgfx::fonts::Font2);
    canvas.setTextSize(1);
    canvas.fillRoundRect(ui::kBeaver.x + 3, ui::kBeaver.y + 3, canvas.textWidth(tag) + 10, 18, 4, 0x1C1208u);
    canvas.setTextDatum(middle_left);
    canvas.setTextColor(board.muted ? 0xFF7D7Du : kWaitText);
    canvas.drawString(tag, ui::kBeaver.x + 8, ui::kBeaver.y + 12);
  }
  // Beside the beaver: a state that matters more than the list, otherwise the first three rows.
  bool besideRows = false;
  if (mood == Mood::NoBackend) headline("No backend", kDim);
  else if (mood == Mood::Listening) headline("Listening...", kInk);
  else if (live && board.card) headline(board.cardStatus, statusColor(board.cardState));
  else if (live && board.rowCount) besideRows = true;
  else if (live) headline(board.headline, kDim);  // no sessions
  else headline(moodWord(mood), mood == Mood::Error ? kErrorText : kInk);

  if (mood == Mood::NoBackend) return;
  if (liveText || !live) {
    // What the beaver is saying or heard, or a caption from DevinDash or a lab that sends no board.
    textBlock(text, kMargin, kRowsTop, kWidth - 2 * kMargin, live ? 4 : 6, &lgfx::fonts::FreeSans9pt7b, kInk);
    if (besideRows) boardRows(board, frame, true, false);
  } else if (board.card) {
    boardCard(board);
  } else {
    boardRows(board, frame, besideRows, true);
    // Agent time today, small, where the fifth row would go when it is free.
    if (board.rowCount > 0 && board.rowCount < 5 && !board.today.isEmpty()) {
      canvas.setFont(&lgfx::fonts::efontJA_12);
      canvas.setTextSize(1);
      canvas.setTextDatum(top_left);
      canvas.setTextColor(kDim);
      fittedLine(plain(board.today), kMargin, 178, kWidth - 2 * kMargin);
    }
  }
  if (live && board.usageCount) usageBar(board);  // always in view while the lab is connected
  else usageMoving = false;
}
}  // namespace

void ui::begin() {
  M5.Display.setBrightness(kBrightness);
  lastActivity = millis();
  canvas.setColorDepth(16);
  canvas.setPsram(true);
  canvasReady = canvas.createSprite(kWidth, kHeight) != nullptr;
  if (!canvasReady) {
    M5.Display.fillScreen(TFT_BLACK);
    M5.Display.drawString("Display buffer unavailable", 12, 12);
    Serial.println("[bb] canvas allocation failed");
  }
}

void ui::activity(uint32_t now) {
  lastActivity = now;
  if (dimmed && !night) {
    dimmed = false;
    M5.Display.setBrightness(kBrightness);
  }
}

void ui::pollPower(uint32_t now) {
  if (now - lastPowerCheck < 1000) return;
  lastPowerCheck = now;
  const bool onBattery = M5.Power.getVBUSVoltage() == 0;
  const bool dim = night || (onBattery && now - lastActivity >= kDimMs);
  if (dim != dimmed) {
    dimmed = dim;
    M5.Display.setBrightness(dim ? kDimBrightness : kBrightness);
  }
}

void ui::setNight(bool on) {
  if (on == night) return;
  night = on;
  dimmed = on;  // waking restores full light; pollPower dims again later if the battery rule says so
  M5.Display.setBrightness(on ? kDimBrightness : kBrightness);
}

namespace {
uint8_t pageCount = 0, pageCurrent = 0;
}

void ui::setPageDots(uint8_t count, uint8_t current) {
  pageCount = count;
  pageCurrent = current;
}

bool ui::draw(Mood mood, const String& text, const Cart& cart, bool dryRun,
              bool speaking, bool canConfirm, uint32_t holdMs, const Board* board, bool liveText, bool macAsleep) {
  namesMoving = usageMoving = false;  // only the main list slides
  if (!canvasReady) return false;
  const uint32_t frame = millis() / kFrameMs;
  Layout layout = Layout::Other;
  if (mood == Mood::Confirm) {
    // Match the touch path even if the cart arrives before the food screen (Dec 15).
    if (orderable(cart)) reorderCartScreen(cart, canConfirm, millis(), holdMs);
    else if (!cart.reorderOf.isEmpty() || (board && board->food && !board->show)) notReorderScreen(millis());
    else cartScreen(cart);
  } else if (mood == Mood::Ordered) {
    placedScreen(cart, dryRun);
  } else if (board) {
    const bool live = board->show && mood != Mood::NoBackend;
    if (live && !liveText && !board->card && mood != Mood::Listening) {
      dotsCount = pageCount;
      dotsCurrent = pageCurrent;
      layout = mainScreen(mood, frame, *board);
    } else if (mood == Mood::NoBackend && macAsleep && net::wifiConnected() && net::trouble() == net::Trouble::None) {
      canvas.fillSprite(ds::kBg);
      boardBeaver({32, 0, 256, 192}, Mood::Asleep, frame);
      ds::text(ds::Type::LargeTitle, ds::kLabel, "Mac asleep", 160, 216, 0, middle_center);
      layout = Layout::MacAsleep;
    } else {
      stateScreen(mood, text, liveText, frame, *board);  // listening, heard, saying, no connection, the short card
    }
  } else {
    constexpr int captionTop = kBeaver.y + kBeaver.height;
    canvas.fillSprite(kCartBackground);
    beaver(mood, speaking, frame);
    if (mood == Mood::NoBackend || mood == Mood::Listening) {
      caption(mood == Mood::NoBackend ? "No backend" : "Listening...", captionTop + 16, 1);
    } else if (!text.isEmpty()) {
      caption(text, captionTop, 3);
    }
  }
  pushFrame(layout);
  M5.Display.waitDMA();
  return true;
}

// ---- The pieces the idle views share with the lab screen (ui_kit.h) ----
static_assert(ui::kit::kScreen == kScreen && ui::kit::kInk == kInk && ui::kit::kDim == kDim &&
                  ui::kit::kWaitText == kWaitText && ui::kit::kErrorText == kErrorText && ui::kit::kTooth == kTooth &&
                  ui::kit::kLog == kLog && ui::kit::kDarkLog == kDarkLog && ui::kit::kLightLog == kLightLog &&
                  ui::kit::kFrameMs == kFrameMs,
              "ui_kit.h repeats the lab screen's colors");

M5Canvas& ui::kit::canvas() { return ::canvas; }
bool ui::kit::ready() { return canvasReady; }

#ifdef BEAVER_DEV_CONSOLE
void ui::shot() {
  // The last frame drawn, as raw RGB565 (the sprite's own byte order), for scripts/screen_shot.py: a header line with
  // the size, the bytes, then an end line. Lab tool for the test page and the post; the screen does not change.
  if (!canvasReady) {
    Serial.println("[bb] shot: no screen yet");
    return;
  }
  const size_t bytes = static_cast<size_t>(kWidth) * kHeight * 2;
  const uint8_t* data = static_cast<const uint8_t*>(canvas.getBuffer());
  Serial.setTxTimeoutMs(200);  // the screenshot script is reading; if it stops, give up long before the watchdog
  Serial.printf("[bb] SHOT %d %d %u\n", kWidth, kHeight, static_cast<unsigned>(bytes));
  for (size_t i = 0; i < bytes; i += 1024) {
    const size_t n = std::min<size_t>(1024, bytes - i);
    if (Serial.write(data + i, n) < n) break;  // the reader went away (Codex, Dec 4)
  }
  Serial.flush();
  Serial.println();
  Serial.println("[bb] SHOT END");
  Serial.setTxTimeoutMs(0);  // back to never waiting (setup)
}
#endif

namespace {
// A button's label, centered, in the biggest font that fits (two lines at most), with an optional small line under it.
void buttonText(const ui::Box& b, const String& label, const String& small, uint32_t color) {
  canvas.setTextColor(color);
  canvas.setTextDatum(middle_center);
  const int cx = b.x + b.width / 2;
  const int labelY = small.isEmpty() ? b.y + b.height / 2 : b.y + b.height / 2 - 8;
  canvas.setFont(&lgfx::fonts::FreeSansBold12pt7b);
  if (canvas.textWidth(label) <= b.width - 12) {
    canvas.drawString(label, cx, labelY);
  } else {
    canvas.setFont(&lgfx::fonts::FreeSansBold9pt7b);
    String lines[2];
    const int count = wrap(label, b.width - 12, lines, 2);
    for (int i = 0; i < count; ++i) canvas.drawString(lines[i], cx, labelY + (i - (count - 1) / 2.0f) * 18);
  }
  if (!small.isEmpty()) {
    canvas.setFont(&lgfx::fonts::FreeSans9pt7b);
    canvas.drawString(small, cx, b.y + b.height - 14);
  }
}
}  // namespace

ui::Box ui::rowBox(int i) { return i < listShown ? mainRowBox(i) : Box{0, 0, 0, 0}; }

void ui::setClock(int32_t secondsOfDay) { clockSeconds = secondsOfDay; }

void ui::setCartCountdown(const Countdown* timer) { cartTimer = timer; }

void ui::setOrderLapsed(bool lapsed) { orderLapsed = lapsed; }

void ui::talkButton(const Box& b, const String& label, bool pressed, bool dim, const char* logo) {
  if (net::remoteConnected()) {
    if (!logo) {
      ds::button(b, b.width >= 180 ? "Mic needs local Wi-Fi" : "Mic off", ds::kGroup, ds::kLabel2, ds::Type::Subhead);
      return;
    }
    dim = true;
  }
  const uint32_t fill = dim ? ds::kGroup : pressed ? ds::kSep : ds::kFill, ink = dim ? ds::kLabel3 : ds::kBlue;
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, fill);
  constexpr int kIcon = 18, kGap = 6;
  if (logo) {  // an agent on the New task screen: its logo and name on the left, the microphone at the right end
    constexpr int kLogo = 24, kPad = 14;
    ds::logo(logo, b.x + kPad, b.y + (b.height - kLogo) / 2, kLogo, fill);
    ds::icon(ds::Icon::Mic, b.x + b.width - kPad - kIcon, b.y + (b.height - kIcon) / 2, kIcon, ink, fill);
    const int x = b.x + kPad + kLogo + 10;
    ds::text(ds::Type::Title, ink, label, x, b.y + b.height / 2, b.x + b.width - kPad - kIcon - 8 - x, middle_left, fill);
    return;
  }
  const int room = b.width - 20 - kIcon - kGap;
  const int textW = std::min(ds::width(ds::Type::Headline, label), room);
  const int left = b.x + (b.width - (kIcon + kGap + textW)) / 2;  // the microphone and the words, centered as one
  ds::icon(ds::Icon::Mic, left, b.y + (b.height - kIcon) / 2, kIcon, ink, fill);
  ds::text(ds::Type::Headline, ink, label, left + kIcon + kGap, b.y + b.height / 2, room, middle_left, fill);
}

bool ui::drawTalk(const String& where, const String& example) {
  // Before Dec 4 a tap on Other started a 5 s countdown and only then said to hold: people tapped again (an undo) or
  // waited for nothing. Now the instruction comes at once, on one screen shared by every talk button.
  namesMoving = usageMoving = false;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  const int cx = ds::kW / 2;
  if (example.isEmpty()) {
    canvas.fillRoundRect(12, 28, ds::kW - 24, 164, 16, ds::kOrange);
    ds::icon(ds::Icon::Mic, cx - 20, 42, 40, 0x000000, ds::kOrange);
    ds::text(ds::Type::Title, 0x000000, "Hold anywhere to talk", cx, 110, 0, middle_center, ds::kOrange);
    ds::text(ds::Type::Body, 0x000000, plain(where), cx, 138, ds::kW - 48, middle_center, ds::kOrange);
    ds::text(ds::Type::Subhead, 0x000000, "Let go when you are done", cx, 164, 0, middle_center, ds::kOrange);
    ds::text(ds::Type::Footnote, ds::kLabel2, "Tap to go back", cx, 206, 0, top_center);
  } else {
    // The same screen with one short example of what to say under where the words go (the New task screen).
    canvas.fillRoundRect(12, 20, ds::kW - 24, 178, 16, ds::kOrange);
    ds::icon(ds::Icon::Mic, cx - 17, 30, 34, 0x000000, ds::kOrange);
    ds::text(ds::Type::Title, 0x000000, "Hold anywhere to talk", cx, 84, 0, middle_center, ds::kOrange);
    ds::text(ds::Type::Body, 0x000000, plain(where), cx, 108, ds::kW - 48, middle_center, ds::kOrange);
    const std::vector<String> lines = ds::wrap(ds::Type::Subhead, plain(example), ds::kW - 56);
    for (size_t i = 0; i < lines.size() && i < 2; ++i) {
      ds::text(ds::Type::Subhead, 0x5C3A00, lines[i], cx, 132 + static_cast<int>(i) * 17, ds::kW - 56, middle_center,
               ds::kOrange);
    }
    ds::text(ds::Type::Subhead, 0x000000, "Let go when you are done", cx, 178, 0, middle_center, ds::kOrange);
    ds::text(ds::Type::Footnote, ds::kLabel2, "Tap to go back", cx, 210, 0, top_center);
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

ui::Box ui::menuButton() {
  if (shownLayout == Layout::List) return {0, 0, shownListTask ? kListTaskTap.x : ds::kW, kHeaderHeight};
  if (shownLayout == Layout::Face) return {};
  return {0, 0, 80, 28};  // the old status bar's beaver
}

ui::Box ui::newTaskButton() {
  if (shownLayout == Layout::List) return shownListTask ? kListTaskTap : Box{};
  if (shownLayout == Layout::Face) return {0, 0, 0, 0};
  return {kNewTaskShown.x - 12, 22, ds::kW - kNewTaskShown.x + 12, 42};
}

ui::Box ui::taskCloseButton() { return {224, 0, 96, 42}; }  // touch area: the chip drawn in it is smaller

ui::Box ui::taskAgentButton(int i, int count) {
  // Under the title and the question, one big button per agent: up to three, 48 to 56 px tall.
  constexpr int kTop = 70, kBottom = 230, kGap = 8;
  const int n = std::max(1, count);
  const int h = std::min(56, (kBottom - kTop - (n - 1) * kGap) / n);
  return {12, kTop + i * (h + kGap), ds::kW - 24, h};
}

String ui::taskAgentName(const String& agent) {
  return agent == "codex" ? String("Codex") : agent == "devin" ? String("Devin") : String("Claude Code");
}

bool ui::drawNewTask(const Board& board, int8_t pressed) {
  namesMoving = usageMoving = false;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  ds::text(ds::Type::LargeTitle, ds::kLabel, "New task", ds::kMargin, 12);
  const Box close = taskCloseButton();
  ds::button({close.x + 8, 8, close.width - 8 - ds::kMargin, 28}, "Close", ds::kFill, ds::kLabel, ds::Type::Subhead);
  ds::text(ds::Type::Body, ds::kLabel2, net::remoteConnected() ? "Mic needs local Wi-Fi" : "Who should do it?",
           ds::kMargin, 44);
  for (int i = 0; i < board.taskCount; ++i) {
    // Each agent is a talk button: held, it records a task for that agent at once; a quick tap, the talk screen.
    talkButton(taskAgentButton(i, board.taskCount), taskAgentName(board.tasks[i]), pressed == i, false,
               board.tasks[i].c_str());
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

namespace {
const char* const kUndoHint = "Tap anywhere to undo";

// Measure the actual quoted reply. Prefer a word break, but even a single 60-character token must be visible.
void suggestionButton(const ui::Box& b, const String& text, const ui::Countdown* timer, uint32_t now, bool dim) {
  if (timer && timer->index == ui::kSuggestion) {
    ui::countdownButton(b, "Send", *timer, now);
    return;
  }
  const uint32_t fill = dim ? ds::kGroup : ds::kFill;
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, fill);
  const int cy = b.y + b.height / 2, x = b.x + 60, room = b.width - 72;
  ds::text(ds::Type::Subhead, dim ? ds::kLabel3 : ds::kBlue, "Send", b.x + 12, cy, 0, middle_left, fill);
  canvas.setTextDatum(middle_left);
  canvas.setTextColor(dim ? ds::kLabel3 : ds::kLabel, fill);
  const String quoted = "\"" + text + "\"";
  for (auto type : {ds::Type::Headline, ds::Type::Subhead, ds::Type::Caption, ds::Type::Footnote}) {
    ds::font(type);
    const int fit = canvas.textLength(quoted, room + 1);
    if (fit == quoted.length()) {
      canvas.drawString(quoted, x, cy);
      return;
    }
    const int space = quoted.lastIndexOf(' ', fit);
    const int split = space < 0 ? fit : space;
    const char* rest = quoted.c_str() + (space < 0 ? fit : space + 1);
    if (canvas.textWidth(rest) <= room) {
      canvas.drawString(quoted.substring(0, split), x, cy - 10);
      canvas.drawString(rest, x, cy + 10);
      return;
    }
  }
  // Even two lines of the smallest Inter can overflow (e.g. 60 W's). Condense only as much as needed.
  const int half = quoted.length() / 2;
  const String first = quoted.substring(0, half), last = quoted.substring(half);
  const int widest = std::max(canvas.textWidth(first), canvas.textWidth(last));
  if (widest > room) canvas.setTextSize(static_cast<float>(room) / widest, 1);
  canvas.drawString(first, x, cy - 8);
  canvas.drawString(last, x, cy + 8);
  canvas.setTextSize(1);
}
}  // namespace

ui::Box ui::panelButton(int i, bool hideable) {
  if (i == 0) return {12, 138, 296, 44};  // Reply: hold to speak
  // The bottom row (Dec 5 review): Open on Mac, Hide on a finished, errored or waiting row (Dec 10), and always a
  // visible Close (before, the panel closed only on a touch outside its buttons). Open on Mac keeps the widest button.
  if (!hideable) return i == 1 ? Box{12, 188, 144, 40} : i == 3 ? Box{164, 188, 144, 40} : Box{0, 0, 0, 0};
  return i == 1 ? Box{12, 188, 112, 40} : i == 2 ? Box{132, 188, 84, 40} : i == 3 ? Box{224, 188, 84, 40} : Box{0, 0, 0, 0};
}

bool ui::drawRowPanel(const BoardRow& row, const String& suggestion, uint32_t receivedAt, int8_t pressed, uint32_t now,
                      const Countdown* timer) {
  namesMoving = usageMoving = false;  // only the main list slides
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  ds::grabber();
  const String agent = row.where.indexOf("Codex") >= 0 ? String("Codex") : row.where.indexOf("Devin") >= 0 ? String("Devin")
                                                                                                         : String("Claude Code");
  const int pill = ds::width(ds::Type::Caption, agent) + 16;
  canvas.fillRoundRect(ds::kMargin, 14, pill, 20, 7, ds::agentColor(agent));
  ds::text(ds::Type::Caption, 0x000000, agent, ds::kMargin + pill / 2, 24, 0, middle_center, ds::agentColor(agent));
  const uint32_t seconds = row.age + (now - receivedAt) / 1000;
  const char* status = row.state == RowState::Waiting ? "Needs you" : row.state == RowState::Error ? "Hit an error"
                     : row.state == RowState::Finished ? "Finished" : "Working";
  const uint32_t statusColor = row.state == RowState::Waiting ? ds::kOrange : row.state == RowState::Error ? ds::kRed
                             : row.state == RowState::Finished ? ds::kGreen : ds::kLabel2;
  ds::text(ds::Type::Caption, statusColor, String(status) + " \xC2\xB7 " + rowTime(row, seconds),
           ds::kW - ds::kMargin, 17, 0, top_right);
  const bool counting = timer && timer->running();
  if (!suggestion.isEmpty()) {
    // Keep the existing controls in place. Long names and details can scroll in the shorter header.
    namesMoving |= ds::marquee(ds::Type::Headline, ds::kLabel, plain(row.title), ds::kMargin, 34, ds::kW - 24, top_left, ds::kBg, now);
    if (row.state == RowState::Waiting && !row.detail.isEmpty()) {
      ds::paragraph(ds::Type::Subhead, ds::kLabel, plain(row.detail), ds::kMargin, 53, ds::kW - 24, 2, 17);
    } else {
      String where = plain(row.where);
      where.replace(" / ", " \xC2\xB7 ");
      ds::text(ds::Type::Caption, ds::kLabel2, where, ds::kMargin, 53, ds::kW - 24);
      const String what = row.detail.isEmpty() && row.state == RowState::Working ? String("Working on it.") : plain(row.detail);
      namesMoving |= ds::marquee(ds::Type::Subhead, ds::kLabel, what, ds::kMargin, 68, ds::kW - 24, top_left, ds::kBg, now);
    }
    suggestionButton(kPanelSuggestion, suggestion, timer, now, counting);
  } else if (row.state == RowState::Waiting && !row.detail.isEmpty()) {
    // A chat waiting on you: what it asked is the point, so it gets the room (Dec 3). The name on one line (it
    // scrolls when long), the question below it in four lines of smaller type.
    namesMoving |= ds::marquee(ds::Type::Title, ds::kLabel, plain(row.title), ds::kMargin, 42, ds::kW - 24, top_left, ds::kBg, now);
    ds::paragraph(ds::Type::Subhead, ds::kLabel, plain(row.detail), ds::kMargin, 68, ds::kW - 24, 4, 17);
  } else {
    const int lines = ds::paragraph(ds::Type::Title, ds::kLabel, plain(row.title), ds::kMargin, 42, ds::kW - 24, 2, 21);
    String where = plain(row.where);
    where.replace(" / ", " \xC2\xB7 ");
    const int metaY = 42 + lines * 21 + 2;
    ds::text(ds::Type::Caption, ds::kLabel2, where, ds::kMargin, metaY, ds::kW - 24);
    const String what = row.detail.isEmpty() ? String(row.state == RowState::Working ? "Working on it." : "") : plain(row.detail);
    ds::paragraph(ds::Type::Body, ds::kLabel, what, ds::kMargin, metaY + 20, ds::kW - 24, std::max(1, (134 - metaY - 20) / 19), 19);
  }
  const bool hideable = row.state != RowState::Working;  // a "needs you" you dealt with elsewhere can go too (Dec 10)
  // "Hold to reply" with the microphone, like every talk button ("Reply · hold to speak" read like a glitch, Dec 3).
  if (timer && timer->index == kSuggestion) {
    ds::text(ds::Type::Subhead, ds::kLabel2, kUndoHint, ds::kW / 2, 160, 0, middle_center);
  } else {
    talkButton(panelButton(0, hideable), "Hold to reply", pressed == 0, counting);
  }
  // "Hide", not "Clear": it only takes the row off the list, the chat itself stays (Dec 5 review).
  const char* labels[4] = {"", "Open on Mac", "Hide", "Close"};
  for (int i = 1; i < 4; ++i) {
    const Box b = panelButton(i, hideable);
    if (b.width == 0) continue;  // Hide: not on a row still working
    if (timer && timer->index == i) {
      countdownButton(b, labels[i], *timer, now);
      continue;
    }
    uint32_t fill = ds::kFill, ink = ds::kLabel;
    if (counting) fill = ds::kGroup, ink = ds::kLabel3;
    if (pressed == i && !counting) fill = ds::kSep;
    ds::button(b, labels[i], fill, ink, ds::Type::Subhead);
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}


// ---- Cards in the approved design: a decision (question and big buttons), a voice draft (your words, Delete, Redo,
// Send) and the control center (tiles). Every button counts down with undo through countdownButton.
namespace {
enum class CardKind { Decision, Draft, Controls };
CardKind kindOf(const ui::Choice& c) { return c.dismissable ? CardKind::Controls : c.compact ? CardKind::Draft : CardKind::Decision; }

struct Tile {
  String name;
  bool on;
  ds::Icon icon;
  bool toggle;
};

Tile tileFor(const String& label) {
  if (label.startsWith("Focus")) return {"Focus", label == "Focus off", ds::Icon::Moon, true};
  if (label == "Sound: Talk") return {"Talk", false, ds::Icon::Speaker, true};
  if (label == "Sound: Chime") return {"Chime", true, ds::Icon::Chime, true};
  if (label == "Sound: Silent") return {"Silent", true, ds::Icon::Mute, true};
  if (label == "Mute" || label == "Unmute") return {"Mute", label == "Unmute", ds::Icon::Mute, true};
  if (label.startsWith("Quiet")) return {"Quiet alerts", false, ds::Icon::Bell, false};
  if (label.startsWith("What")) return {"What did I miss", false, ds::Icon::List, false};
  if (label == "Limits" || label == "Usage") return {"Usage", false, ds::Icon::Gauge, false};
  if (label == "Home") return {"Home", false, ds::Icon::Home, false};
  // Volume (Dec 15): a level, not something switched on, so the tile never lights (Sahar: the color was confusing).
  // Its bars and its name say the level.
  if (label == "Volume: High") return {"Volume high", false, ds::Icon::VolumeHigh, true};
  if (label == "Volume: Mid") return {"Volume medium", false, ds::Icon::VolumeMid, true};
  if (label == "Volume: Low") return {"Volume low", false, ds::Icon::VolumeLow, true};
  return {label, false, ds::Icon::Bag, false};
}

uint32_t secondsLeft(const ui::Countdown& t, uint32_t now) {
  return (t.durationMs - std::min(t.durationMs, now - t.startedAt) + 999) / 1000;
}

// One food option (food-options prototype): its name on the left (two smaller lines when long), its price on the
// right, so what it costs is read before it is touched.
void foodRow(const ui::Box& b, const String& name, const String& price, uint32_t fill, uint32_t ink, bool sending) {
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, fill);
  const int cy = b.y + b.height / 2;
  if (sending) {  // "Sending...", never "Sent": the card closes once DevinDash has your choice
    ds::text(ds::Type::Headline, ink, "Sending...", b.x + b.width / 2, cy, 0, middle_center, fill);
    return;
  }
  const String shown = plain(price);
  const int priceW = shown.isEmpty() ? 0 : ds::width(ds::Type::Headline, shown) + 12;
  if (!shown.isEmpty()) ds::text(ds::Type::Headline, ink, shown, b.x + b.width - 12, cy, 0, middle_right, fill);
  const int room = b.width - 24 - priceW;
  if (ds::width(ds::Type::Headline, plain(name)) <= room) {
    ds::text(ds::Type::Headline, ink, plain(name), b.x + 12, cy, room, middle_left, fill);
  } else {
    ds::paragraph(ds::Type::Subhead, ink, plain(name), b.x + 12, cy - 16, room, 2, 16, fill);
  }
}

// The caption under a past order's price once its method is known (Dec 9): {method} is "Pickup" or "Delivery", {date}
// when it was ordered ("Nov 21"); with no date, the method alone. One constant holds the wording, so its variants can be
// rendered on the device for Sahar to pick. With no method the caption stays "paid Nov 21".
const char* const kRowCaption = "{method} \xC2\xB7 {date}";

String rowCaption(const String& method, const String& date) {
  // "paid Nov 21": what you paid then, so the cart's total with tip and fees does not read as a rise (Codex review,
  // Dec 5; before: "last: Nov 21", and before that "last time:").
  if (method.isEmpty()) return date.isEmpty() ? String() : "paid " + plain(date);
  const String word = method == "pickup" ? "Pickup" : "Delivery";
  if (date.isEmpty()) return word;
  String caption = kRowCaption;
  caption.replace("{method}", word);
  caption.replace("{date}", plain(date));
  return caption;
}

// One past order to reorder (Dec 3): the restaurant and its price on the first line, then the items with their
// customizations (two lines, more on a taller row), with its method and date under the price when known.
void reorderRow(const ui::Box& b, const String& place, const String& items, const String& price, const String& date,
                const String& method, uint32_t fill, uint32_t ink, bool sending, uint32_t now) {
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, fill);
  if (sending) {  // "Sending...", never "Sent": the card closes once DevinDash has your choice
    ds::text(ds::Type::Headline, ink, "Sending...", b.x + b.width / 2, b.y + b.height / 2, 0, middle_center, fill);
    return;
  }
  const uint32_t soft = ink == ds::kLabel ? ds::kLabel2 : ink;
  const String cost = plain(price), when = rowCaption(method, date);
  const int costW = cost.isEmpty() ? 0 : ds::width(ds::Type::Headline, cost) + 10;
  const int whenW = when.isEmpty() ? 0 : std::min(112, ds::width(ds::Type::Caption, when)) + 10;
  if (!cost.isEmpty()) ds::text(ds::Type::Headline, ink, cost, b.x + b.width - 12, b.y + 6, 0, top_right, fill);
  if (!when.isEmpty()) ds::text(ds::Type::Caption, soft, when, b.x + b.width - 12, b.y + 26, 112, top_right, fill);
  ds::text(ds::Type::Headline, ink, plain(place), b.x + 12, b.y + 6, b.width - 24 - costW, top_left, fill);
  const int itemsW = b.width - 24 - whenW, lines = std::max(1, (b.height - 25) / 14);  // one line on the smallest row
  if (static_cast<int>(ds::wrap(ds::Type::Caption, plain(items), itemsW).size()) > lines) {
    // More changes than the row has lines: they slide on one line, like a long chat name, so every one of them can be
    // read before you pick (Dec 3: you confirm exactly what you get; Dec 4: slide, don't cut).
    namesMoving |= ds::marquee(ds::Type::Caption, ink, plain(items), b.x + 12, b.y + 25, itemsW, top_left, fill, now);
  } else {
    ds::paragraph(ds::Type::Caption, ink, plain(items), b.x + 12, b.y + 25, itemsW, lines, 14, fill);
  }
}

// A past order counting down (Dec 9): orange like every countdown, its restaurant so you see which one goes (the switch
// above it took the line that used to name it), and the seconds left with how to undo.
void pastOrderCountdown(const ui::Box& b, const String& place, const ui::Countdown& timer, uint32_t now) {
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, 12, ds::kOrange);
  const int cy = b.y + b.height / 2;
  const String left = String(secondsLeft(timer, now)) + "s, tap to undo";
  const int leftW = ds::width(ds::Type::Subhead, left);
  ds::text(ds::Type::Subhead, 0x000000, left, b.x + b.width - 12, cy, 0, middle_right, ds::kOrange);
  ds::text(ds::Type::Headline, 0x000000, plain(place), b.x + 12, cy, b.width - 36 - leftW, middle_left, ds::kOrange);
}
}  // namespace

// The card whose text the screen cut: its approving buttons are neither drawn nor touchable (round-2 user test, Dec 3:
// a 160-character question or a 15 s spoken draft ended in "..." with Yes or Send still live).
String cutCard;
int ui::textPages = 1;

ui::Box ui::pageTextBox(const Choice& c) {
  if (c.dismissable || c.instant || c.reorder || c.food) return {0, 0, 0, 0};
  if (c.compact) return {8, 30, 304, 104};  // a draft's text box
  return {0, 26, ds::kW, c.count <= 2 ? 86 : 62};  // a question's text, above its buttons
}

bool approves(const ui::Choice& c, int i) {
  if (i >= c.count || c.reorder || c.food || c.instant || c.dismissable) return false;
  const String& label = c.options[i];
  if (ui::lowRisk(c, label)) return false;  // a dismissal (the signed-out OK) is never hidden (Codex, Dec 4)
  return c.compact ? label == "Send" : label != "No";
}

ui::Box ui::choiceButton(const Choice& c, int i) {
  if (i == kSuggestion) return c.suggestionBox;
  if (!cutCard.isEmpty() && c.id == cutCard && approves(c, i)) return {0, 0, 0, 0};
  if (c.suggestionBox.width) {
    // The same boxes serve drawing, pressing and sliding off a button. Other stays last.
    if (c.count > 2) {
      if (i >= c.count) return {12, 194, 296, 40};
      if (c.count == 3 && !c.other) return {12, 106 + i * 44, 296, 40};
      return {12 + (i % 2) * 152, 106 + (i / 2) * 44, 144, 40};
    }
    if (i >= c.count && c.count) return {12, 188, 296, 40};
    const int top = c.suggestionBox.y + 50;
    const int bottom = c.count && c.other ? 182 : 214;
    return {12 + i * 152, top, c.count == 2 ? 144 : 296, bottom - top};
  }
  switch (kindOf(c)) {
    case CardKind::Controls:  // four tiles: two by two; more: three a row
      if (c.count == 3) return {12 + i * 100, 42, 96, 96};  // Mute, Usage, DevinDash: one row (Dec 4)
      if (c.count <= 4) return {12 + (i % 2) * 152, 42 + (i / 2) * 96, 144, 88};
      return {12 + (i % 3) * 100, 42 + (i / 3) * 96, 96, 88};
    case CardKind::Draft:
      if (i >= c.count) return {112, 146, 96, 44};           // Redo: hold to speak
      if (c.options[i] == "Delete") return {12, 146, 92, 44};
      return {216, 146, 92, 44};                              // Send
    case CardKind::Decision:
      if (c.reorder && c.count >= 1) {  // past orders: full-width rows from under the question; hold anywhere for more
        if (i >= c.count) return {0, 0, 0, 0};
        // "Not now" last: a way out of the list without speaking (round-2 user test, Dec 3).
        const bool out = c.options[c.count - 1] == "Not now";
        const int rows = out ? c.count - 1 : c.count;
        if (out && i == c.count - 1) return {12, 200, 296, 28};
        // From y 54, under the question's line, where the Pickup / Delivery switch shows (Dec 9; was 48).
        const int h = rows <= 1 ? (out ? 90 : 100) : rows == 2 ? (out ? 66 : 80) : (out ? 44 : 52), gap = rows == 2 ? 6 : (out ? 4 : 5);
        return {12, 54 + i * (h + gap), 296, h};
      }
      if (c.food && c.count >= 1) {  // a menu: one full-width row per option, "Other: hold to speak" under them
        if (i >= c.count) return {12, 188, 296, 40};
        const int h = c.count <= 2 ? 52 : 38, gap = c.count <= 2 ? 8 : 4, top = c.count <= 2 ? 66 : 62;
        return {12, top + i * (h + gap), 296, h};
      }
      if (i >= c.count && c.count == 0) return {12, 150, 296, 64};  // an open question: one big Reply
      if (i >= c.count) return {12, 188, 296, 40};           // Other: hold to speak
      if (c.count <= 1) return {12, 116, 296, 64};
      if (c.count == 2) return {12 + i * 152, 116, 144, 64};
      if (c.count == 3 && !c.other) return {12, 84 + i * 48, 296, 44};  // three choices (Ask me): a row each
      return {12 + (i % 2) * 152, 92 + (i / 2) * 48, 144, 44};
  }
  return {0, 0, 0, 0};
}

// Later's touch area (Dec 5 review): the right end of the card's top line, 84 x 36. The chip drawn in it is smaller, so
// it does not crowd the question under it.
ui::Box ui::laterButton() { return {236, 0, 84, 36}; }

const char* const ui::kMethods[2] = {"pickup", "delivery"};
// The switch fills the question's line, from under the top line (and its test tag, which ends at y 24) to the rows.
ui::Box ui::methodSegment(int i) { return {12 + 152 * i, 24, 144, 28}; }

namespace {
// The lowest edge of a card's buttons, its talk button too (0: none on screen): what goes under them starts there.
int buttonsBottom(const ui::Choice& c) {
  int bottom = 0;
  for (int i = 0; i < c.count + (c.other ? 1 : 0); ++i) {
    const ui::Box b = ui::choiceButton(c, i);
    if (b.width) bottom = std::max(bottom, b.y + b.height);
  }
  return bottom;
}
}  // namespace

// The touched button: orange, a ring that empties and the seconds left, nothing else (Dec 2).
void ui::countdownButton(const Box& b, const String&, const Countdown& timer, uint32_t now) {
  canvas.fillRoundRect(b.x, b.y, b.width, b.height, b.height >= 80 ? 16 : 12, ds::kOrange);
  const int r = std::max(10, std::min(22, std::min(b.width, b.height) / 2 - 8));
  const int cx = b.x + b.width / 2, cy = b.y + b.height / 2;
  ds::ring(cx, cy, r, 4, timer.left(now), 0x000000, 0xB86E00);
  ds::text(r >= 16 ? ds::Type::Title : ds::Type::Subhead, 0x000000, String(secondsLeft(timer, now)), cx, cy, 0,
           middle_center, ds::kOrange);
}

bool ui::drawNotice(const String& title, const String& body) {
  namesMoving = usageMoving = false;  // only the main list slides
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  canvas.fillRoundRect(12, 52, ds::kW - 24, 120, 16, ds::kGroup);
  ds::text(ds::Type::Title, ds::kOrange, title, ds::kW / 2, 84, 0, middle_center, ds::kGroup);
  ds::paragraph(ds::Type::Body, ds::kLabel, body, 28, 106, ds::kW - 56, 2, 20, ds::kGroup);
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

// While Devin works on your food (minutes, from the DevinDash transcript): progress you can trust. What you asked for,
// Devin's latest real step, the time so far against the usual range, what has not happened yet (nothing ordered while
// it works), and Cancel always there. Placing or discarding: no Cancel, and no promise it cannot keep.
// Listing (Dec 9): your past orders are being fetched. Nothing can be ordered from it, so Close, never Cancel.
bool ui::drawFoodWorking(const Board& b, uint32_t now, const String& message, bool settling) {
  namesMoving = usageMoving = false;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  const int cx = ds::kW / 2;
  const uint32_t fill = settling ? ds::kGroup : ds::kFill, ink = settling ? ds::kLabel3 : ds::kLabel;  // dim: not yet
  canvas.fillCircle(17, 16, 5, ds::agentColor("Devin"));
  int room = ds::kW - 28 - ds::kMargin;
  if (ordersTest) {  // a test says so before, during and after
    const String tag = "Test, no charge";
    const int w = ds::width(ds::Type::Caption, tag) + 14;
    canvas.fillRoundRect(ds::kW - ds::kMargin - w, 6, w, 18, 6, ds::kOrange);
    ds::text(ds::Type::Caption, 0x000000, tag, ds::kW - ds::kMargin - w / 2, 15, 0, middle_center, ds::kOrange);
    room -= w + 8;
  }
  ds::text(ds::Type::Caption, ds::kLabel2, "DevinDash \xC2\xB7 Food order", 28, 9, room);
  if (!message.isEmpty()) {  // DevinDash said something and is not working: its words, and Close
    ds::group(8, 30, ds::kW - 16, 146);
    ds::paragraph(ds::Type::Title, ds::kLabel, plain(message), 20, 42, ds::kW - 40, 5, 24, ds::kGroup);
    if (cartTimer && cartTimer->running() && cartTimer->index == 1) countdownButton(kWorkCancel, "Close", *cartTimer, now);
    else ds::button(kWorkCancel, "Close", fill, ink, ds::Type::Headline);
    pushFrame();
    M5.Display.waitDMA();
    return true;
  }
  ds::group(8, 30, ds::kW - 16, 52);
  ds::text(ds::Type::Footnote, ds::kLabel2, "YOU ASKED FOR", 20, 38, 0, top_left, ds::kGroup);
  ds::text(ds::Type::Headline, ds::kLabel, b.foodAsked.isEmpty() ? String("Food") : plain(b.foodAsked), 20, 56, ds::kW - 40,
           top_left, ds::kGroup);
  const bool working = b.foodPhase == "working", placing = b.foodPhase == "placing", listing = b.foodPhase == "listing";
  if (working || listing || placing) fetching(cx, 98, now);
  else ds::spinner(cx, 98, 10, now / 125, ds::kLabel);
  ds::text(ds::Type::Headline, ds::kLabel,
           working ? "Devin is working on it" : placing ? "Placing your order" : listing ? "Getting your past orders" : "Removing the cart",
           cx, 118, 0, top_center);
  const uint32_t seconds = b.foodElapsed + (now - b.foodAt) / 1000;
  char clock[12];
  snprintf(clock, sizeof clock, "%lu:%02lu", (unsigned long)(seconds / 60), (unsigned long)(seconds % 60));
  // The step on its own line, the time in the note under it: no separator before the time (Dec 4).
  if (!b.foodStep.isEmpty()) ds::text(ds::Type::Caption, ds::kLabel2, plain(b.foodStep), cx, 142, ds::kW - 24, top_center);
  if (listing) {  // two lines: one is wider than the screen
    ds::text(ds::Type::Footnote, ds::kLabel3, String(clock) + " so far. Usually 1 to 2 minutes.", cx, 158, ds::kW - 24, top_center);
    ds::text(ds::Type::Footnote, ds::kLabel3, "Nothing will be ordered.", cx, 170, ds::kW - 24, top_center);
  } else {
    const String note = working ? String(clock) + (seconds < 300 ? " so far. Nothing is ordered yet."
                                                                 : " so far, longer than usual. Nothing is ordered yet.")
                        : placing ? String("Devin is placing it on DoorDash.") : String("Nothing will be ordered.");
    ds::text(ds::Type::Footnote, ds::kLabel3, note, cx, 160, ds::kW - 24, top_center);
  }
  if (working) {
    if (cartTimer && cartTimer->running() && cartTimer->index == 1) countdownButton(kWorkCancel, "Cancel", *cartTimer, now);
    else ds::button(kWorkCancel, "Cancel", fill, ink, ds::Type::Headline);
  } else if (!placing) {  // removing the cart: the beaver can go back now; DevinDash still empties it (Codex, Dec 4)
    ds::button(kWorkCancel, "Close", fill, ink, ds::Type::Headline);
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

bool ui::drawChoice(Choice& c, uint32_t now, const Board* board) {
  namesMoving = usageMoving = false;  // only the main list slides
  textPages = 1;
  if (!canvasReady) return false;
  canvas.fillSprite(ds::kBg);
  const CardKind kind = kindOf(c);
  const bool counting = c.countdown.running();
  const bool settling = c.settling(now);  // the new-card touch guard: buttons dim until touches count (main.cpp press)
  c.suggestionBox = {};
  if (kind == CardKind::Controls) {
    ds::grabber();
    ds::text(ds::Type::Title, ds::kLabel, "Control Center", ds::kMargin, 16);
    for (int i = 0; i < c.count; ++i) {
      const Box b = choiceButton(c, i);
      if (c.countdown.index == i) {
        countdownButton(b, c.options[i], c.countdown, now);
        continue;
      }
      const Tile t = tileFor(c.options[i]);
      const uint32_t fill = t.on ? ds::kIndigo : ds::kGroup;
      const uint32_t ink = counting ? ds::kLabel3 : ds::kLabel;
      canvas.fillRoundRect(b.x, b.y, b.width, b.height, 16, fill);
      ds::icon(t.icon, b.x + 10, b.y + 10, 22, ink, fill);
      ds::paragraph(ds::Type::Subhead, ink, t.name, b.x + 10, b.y + 42, b.width - 16, 2, 16, fill);
      // No "On"/"Off": the tile's color says it (indigo = on), like a phone's control center (Dec 2).
    }
    pushFrame();
    M5.Display.waitDMA();
    return true;
  }
  // While an answer counts down, the question or your words stay where they are (Dec 5 review: "Sending in 3 seconds"
  // took their place) and one line says how to undo: in place of the dimmed talk button, else under the buttons, else
  // on the top line. The ring counts in the chosen button. Past orders and food keep their own line above their rows.
  const bool hint = counting && !c.reorder && !c.food;
  const bool hintInTalk = hint && kind == CardKind::Decision && c.other;
  const bool hintUnder = hint && !hintInTalk && buttonsBottom(c) + 24 <= ds::kH;
  const bool hintOnTop = hint && !hintInTalk && !hintUnder;
  // Who asks (a decision) or whose draft it is.
  if (kind == CardKind::Draft) {
    ds::text(ds::Type::Caption, ds::kLabel2, c.title, ds::kMargin, 10, ds::kW - 2 * ds::kMargin);
  } else {
    const String agent = c.agent.isEmpty() ? String("Claude Code") : c.agent;
    canvas.fillCircle(17, 16, 5, ds::agentColor(agent));
    int room = ds::kW - 28 - ds::kMargin;
    if ((c.food || c.reorder) && ordersTest) {  // a test order says so before anything is touched, like the cart (Dec 3)
      const String tag = "Test, no charge";
      const int w = ds::width(ds::Type::Caption, tag) + 14;
      canvas.fillRoundRect(ds::kW - ds::kMargin - w, 6, w, 18, 6, ds::kOrange);
      ds::text(ds::Type::Caption, 0x000000, tag, ds::kW - ds::kMargin - w / 2, 15, 0, middle_center, ds::kOrange);
      room -= w + 8;
    }
    if (hintOnTop) {
      ds::text(ds::Type::Footnote, ds::kLabel2, kUndoHint, ds::kW - ds::kMargin, 11, 0, top_right);
      room -= ds::width(ds::Type::Footnote, kUndoHint) + 8;
    } else if (canLater(c)) {
      // Later: a small chip at the line's right end, away from the question and its answers. Gone while an answer
      // counts down (a touch anywhere undoes then), is sending or is being written down; dim while the card settles.
      const Box chip{laterButton().x + 8, 5, laterButton().width - 8 - ds::kMargin, 24};
      if (!counting && c.sent < 0 && !(c.answeringAt && now - c.answeringAt < 8000)) {
        ds::button(chip, "Later", settling ? ds::kGroup : ds::kFill, settling ? ds::kLabel3 : ds::kLabel, ds::Type::Subhead);
      }
      room = chip.x - 8 - 28;
    }
    ds::text(ds::Type::Caption, ds::kLabel2, agent + " \xC2\xB7 " + c.title, 28, 9, room);
  }
  if (c.answeringAt && now - c.answeringAt < 8000) {  // your words are on their way
    ds::spinner(ds::kW / 2, 96, 10, now / 125, ds::kLabel);
    ds::text(ds::Type::Headline, ds::kLabel, "Writing down what you said...", ds::kW / 2, 128, 0, top_center);
    pushFrame();
    M5.Display.waitDMA();
    return true;
  }
  if (c.redo) {  // a quick tap on a talk button: the talk screen
    if (kind == CardKind::Draft) return drawTalk("It replaces your draft");
    const String agent = c.agent.isEmpty() ? String("Claude Code") : c.agent;
    if (taskCard(c.id)) return drawTalk("Your task goes to " + agent);  // Redo on the New task card
    return drawTalk("Your answer goes to " + agent);
  }
  const bool countingOther = counting && c.countdown.index >= c.count;
  if (c.pendingRow >= 0 || (counting && pastOrderRow(c, c.countdown.index))) {
    // A past order waits for its method or counts down (Dec 9): Pickup / Delivery in the question's line, the chosen one
    // filled. Its row names it and counts.
    for (int i = 0; i < 2; ++i) {
      const bool on = c.method == kMethods[i];
      ds::button(methodSegment(i), i ? "Delivery" : "Pickup", on ? ds::kIndigo : ds::kFill, ds::kLabel, ds::Type::Headline);
    }
  } else if (counting && (c.reorder || c.food)) {  // the one thing to know now, on one line above their rows
    if (c.reorder) {  // "Not now" (a past order has the switch): it closes on the next frame
      const int undo = ds::width(ds::Type::Subhead, "Tap to undo");
      ds::text(ds::Type::Headline, ds::kLabel, "Closing", ds::kMargin, 28, ds::kW - 2 * ds::kMargin - undo - 10);
      ds::text(ds::Type::Subhead, ds::kLabel2, "Tap to undo", ds::kW - ds::kMargin, 29, 0, top_right);
    } else {  // one line, the rows start right under it; it names the food, the ring on its row counts
      const String head = countingOther ? "Other in " + String(secondsLeft(c.countdown, now)) + " seconds"
                                        : "Sending " + plain(c.options[c.countdown.index]);
      const int undo = ds::width(ds::Type::Subhead, "Tap to undo");
      ds::text(ds::Type::Title, ds::kLabel, head, ds::kMargin, 32, ds::kW - 2 * ds::kMargin - undo - 10);
      ds::text(ds::Type::Subhead, ds::kLabel2, "Tap to undo", ds::kW - ds::kMargin, 35, 0, top_right);
    }
  } else if (kind == CardKind::Draft) {
    // Four lines at a time; a tap on the text shows the next four. Send waits until the last lines have been on screen:
    // you never send words you did not see, and a long answer is not thrown away either (Dec 4).
    ds::group(8, 30, ds::kW - 16, 104);
    const std::vector<String> lines = ds::wrap(ds::Type::Body, c.question, ds::kW - 40);
    textPages = std::max<int>(1, (static_cast<int>(lines.size()) + 3) / 4);
    const int page = std::min<int>(c.page, textPages - 1);
    for (int i = 0; i < 4 && page * 4 + i < static_cast<int>(lines.size()); ++i) {
      ds::text(ds::Type::Body, ds::kLabel, lines[page * 4 + i], 20, 40 + i * 21, ds::kW - 40, top_left, ds::kGroup);
    }
    cutCard = "";  // Send is always there on your own words (Dec 4)
    if (textPages > 1 && !counting) {
      ds::text(ds::Type::Footnote, ds::kLabel2, "Tap the text for more \xC2\xB7 " + String(page + 1) + " of " + String(textPages),
               ds::kW / 2, 198, 0, top_center);
    }
  } else if (c.reorder && c.loading) {
    // Saved past orders while DoorDash is asked for newer ones (Dec 9): a spinner, what is happening and the time so far
    // in the question's line; the rows under it stay dim until the fresh list replaces this card.
    const uint32_t seconds = (now - c.shownAt) / 1000;
    char clock[12];
    snprintf(clock, sizeof clock, "%lu:%02lu", (unsigned long)(seconds / 60), (unsigned long)(seconds % 60));
    const int clockW = ds::width(ds::Type::Subhead, clock);
    ds::spinner(ds::kMargin + 7, 39, 7, now / 125, ds::kLabel2);
    ds::text(ds::Type::Subhead, ds::kLabel2, clock, ds::kW - ds::kMargin, 31, 0, top_right);
    ds::text(ds::Type::Subhead, ds::kLabel, "Checking DoorDash for newer orders", ds::kMargin + 20, 31,
             ds::kW - 2 * ds::kMargin - 20 - clockW - 8);
  } else if (c.reorder) {  // the question, one line, above the past orders
    ds::text(ds::Type::Headline, ds::kLabel, plain(c.question), ds::kMargin, 28, ds::kW - 2 * ds::kMargin);
  } else if (c.food) {  // the menu's question: one line above three rows, two above two
    const int width = ds::kW - 2 * ds::kMargin;
    if (ds::width(ds::Type::Title, plain(c.question)) <= width) {
      ds::text(ds::Type::Title, ds::kLabel, plain(c.question), ds::kMargin, 32, width);
    } else {
      ds::paragraph(ds::Type::Subhead, ds::kLabel, plain(c.question), ds::kMargin, 32, width, c.count <= 2 ? 2 : 1, 16);
    }
  } else {
    // A question with its context ("I updated the newsletter. Can I push?") takes the body size, so all of it fits.
    const bool longText = c.question.length() > 80;
    const ds::Type type = longText ? ds::Type::Body : ds::Type::Title;
    const int lineH = longText ? 19 : 22, width = ds::kW - 2 * ds::kMargin;
    const int fit = c.count <= 2 ? (longText ? 4 : 3) : (longText ? 3 : 2);
    const std::vector<String> lines = ds::wrap(type, c.question, width);
    const bool paged = kind == CardKind::Decision && !c.instant && !c.dismissable && static_cast<int>(lines.size()) > fit;
    // Never take a line from the question or make its unread pages actionable. A crowded card keeps its old layout.
    const String& suggestion = previewingSuggestion() ? forcedSuggestion : c.suggestion;
    if (!suggestion.isEmpty() && !c.instant && !c.refused && !taskCard(c.id) && !paged && c.count <= 4) {
      const int questionEnd = 32 + lineH * static_cast<int>(lines.size());
      const int top = c.count > 2 ? 58 : c.count && c.other ? 92 : 112;
      if (questionEnd + 3 <= top) c.suggestionBox = {12, top, 296, 44};
    }
    if (!paged) {
      if (c.suggestionBox.width) {
        // wrap() also splits long unbroken words, which paragraph() would clip.
        for (int i = 0; i < static_cast<int>(lines.size()); ++i) {
          ds::text(type, ds::kLabel, lines[i], ds::kMargin, 32 + i * lineH, width);
        }
        if (c.sent == kSuggestion) ds::button(c.suggestionBox, "Sending...", ds::kOrange, 0x000000);
        else suggestionButton(c.suggestionBox, suggestion, &c.countdown, now, counting || settling || !answerFits(c, kSuggestion, now));
      } else {
        ds::paragraph(type, ds::kLabel, c.question, ds::kMargin, 32, width, fit, lineH);
      }
      cutCard = "";
    } else {
      // A long request (an edit and its change) pages like a long draft: the last line says how to see the rest, and
      // Yes shows once the last page has been seen (Dec 4: the same experience for every request).
      const int per = fit - 1;
      textPages = (static_cast<int>(lines.size()) + per - 1) / per;
      const int page = std::min<int>(c.page, textPages - 1);
      for (int i = 0; i < per && page * per + i < static_cast<int>(lines.size()); ++i) {
        ds::text(type, ds::kLabel, lines[page * per + i], ds::kMargin, 32 + i * lineH, width);
      }
      if (!counting) {  // while an answer counts down, a tap undoes it: no page turn to offer
        // On the New task card the approving button is Start.
        const String after = taskCard(c.id) ? String(" \xC2\xB7 Start after the last") : String(" \xC2\xB7 Yes after the last");
        ds::text(ds::Type::Footnote, ds::kLabel2, "Tap the text for more \xC2\xB7 " + String(page + 1) + " of " +
                 String(textPages) + (c.seenAll ? String("") : after), ds::kMargin, 32 + per * lineH + 4, width);
      }
      cutCard = c.seenAll ? String("") : c.id;
    }
  }
  for (int i = 0; i < c.count; ++i) {
    const Box b = choiceButton(c, i);
    if (b.width == 0) continue;  // hidden: the screen cut the text it would approve
    if (c.countdown.index == i) {
      if (pastOrderRow(c, i)) pastOrderCountdown(b, c.options[i], c.countdown, now);
      else countdownButton(b, c.options[i], c.countdown, now);
      continue;
    }
    const String& label = c.options[i];
    uint32_t fill = ds::kFill, ink = ds::kLabel;
    if (kind == CardKind::Draft && label == "Send") fill = ds::kBlue;
    if (kind == CardKind::Draft && label == "Delete") ink = ds::kRed;
    if (kind == CardKind::Decision && label == "Yes") fill = ds::kGreen, ink = 0x000000;
    // The others step back while one counts down or waits for its method; all of them while the card settles, or once
    // its deadline leaves no time for their undo (they do nothing then). Saved past orders stay dim while loading.
    const bool waiting = c.pendingRow == i;
    const bool dim = counting || settling || !answerFits(c, i, now) || (c.pendingRow >= 0 && !waiting) ||
                     (c.loading && pastOrderRow(c, i));
    if (dim) fill = ds::kGroup, ink = ds::kLabel3;
    if (c.sent == i) fill = ds::kOrange, ink = 0x000000;
    const int at = i < static_cast<int>(c.prices.size()) ? i : 0;
    if (c.reorder && kind == CardKind::Decision && label != "Not now") {
      // The row waiting for its method asks for it where its items were.
      reorderRow(b, label, waiting ? String("Pickup or delivery?") : c.details[at], c.prices[at], c.dates[at], c.methods[at],
                 fill, ink, c.sent == i, now);
      continue;
    }
    if (c.reorder && label == "Not now") {
      ds::button(b, label, dim ? ds::kGroup : ds::kFill, dim ? ds::kLabel3 : ds::kLabel, ds::Type::Subhead);
      continue;
    }
    if (c.food && kind == CardKind::Decision) {
      foodRow(b, label, c.prices[at], fill, ink, c.sent == i);
      continue;
    }
    const ds::Type type = kind == CardKind::Decision && c.count <= 2 ? ds::Type::Button : ds::Type::Headline;
    // "Sending...", not "Sent": the card closes when the Mac has the answer, so a card that stays means it did not
    // arrive (a dropped connection), and the device never claims more than it knows. "Ask me" keeps the question.
    const String done = label == "Delete" ? String("Deleting...") : String("Sending...");
    ds::button(b, c.sent == i && !c.instant ? done : label, fill, ink, type);
  }
  if (c.other) {  // Other, Reply or Redo: the talk button, which says what holding it does
    const Box talk = choiceButton(c, c.count);
    if (hintInTalk) {  // an answer counts down: how to undo it, where the dimmed talk button was
      ds::text(ds::Type::Subhead, ds::kLabel2, kUndoHint, talk.x + talk.width / 2, talk.y + talk.height / 2, talk.width - 16,
               middle_center);
    } else {
      const String label = c.otherLabel == "Reply" ? String("Hold to reply") : c.otherLabel == "Redo" ? String("Redo")
                         : c.otherLabel.isEmpty() || c.otherLabel == "Other" || c.food ? String("Hold to say something else")
                         : c.otherLabel;
      talkButton(talk, label, false, counting || settling);
    }
  }
  if (hintUnder) ds::text(ds::Type::Subhead, ds::kLabel2, kUndoHint, ds::kW / 2, buttonsBottom(c) + 8, ds::kW - 24, top_center);
  if (c.timed && !counting && c.sent < 0) {
    // The Mac's deadline, under the buttons where there is room: "Answer within N s" counts the time left to touch
    // one (its undo must end before the deadline); then only the Mac can answer (Dec 4).
    const int bottom = buttonsBottom(c);
    const uint32_t left = answerSeconds(c, now);
    if (bottom && bottom + 24 <= ds::kH) {
      ds::text(ds::Type::Subhead, left ? ds::kLabel2 : ds::kOrange,
               left ? "Answer within " + String(left) + " s" : String("Time ran out. Answer on your Mac."), ds::kW / 2,
               bottom + 8, ds::kW - 24, top_center);
    }
  }
  if (c.reorder && !counting && c.count >= 1 && c.options[c.count - 1] != "Not now") {  // no room under "Not now"
    ds::text(ds::Type::Footnote, ds::kLabel3, "Hold anywhere to ask for another past order", ds::kW / 2, 224, 0, top_center);
  }
  pushFrame();
  M5.Display.waitDMA();
  return true;
}

void ui::kit::present() {
  ::pushFrame();
  M5.Display.waitDMA();
}

void ui::kit::beaver(const Box& box, Mood mood, bool speaking, uint32_t frame, bool sky) {
  art = box;
  ::beaver(mood, speaking, frame, sky);
  art = kBeaver;
}

void ui::kit::usageBar(const Board& board) { ::usageBar(board); }

void ui::kit::statusIcon(RowState state, int cx, int cy, uint32_t frame) { ::statusIcon(state, cx, cy, frame); }

bool ui::kit::logo(const char* name, int x, int y) {
  const uint32_t* pixels = logoPixels(name);
  if (pixels) drawLogo(pixels, x, y);
  return pixels != nullptr;
}

uint32_t ui::kit::toneColor(Tone tone) { return ::toneColor(tone, false); }
String ui::kit::plain(const String& text) { return ::plain(text); }
void ui::kit::fittedLine(const String& text, int x, int y, int width) { ::fittedLine(text, x, y, width); }

int ui::kit::wrap(const String& text, int width, String* lines, int maxLines) {
  return ::wrap(text, width, lines, std::min(maxLines, kMaxLines));
}

bool ui::animating() { return shownLayout != Layout::Other || namesMoving || usageMoving; }

void ui::setOrdersTest(bool test) { ordersTest = test; }
void ui::setCacheWarn(uint32_t seconds) { cacheWarnSeconds = seconds ? seconds : 600; }
