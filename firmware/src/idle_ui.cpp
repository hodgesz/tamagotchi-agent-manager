#include "idle_ui.h"

#include <M5Unified.h>
#include <algorithm>
#include <cstdio>
#include <cstring>
#include <type_traits>

#include "ds.h"
#include "ui_kit.h"

namespace idle {
namespace {
using namespace ui::kit;

constexpr int kWidth = 320;
constexpr int kHeight = 240;
// Colors from the approved mockups (the lab page's lcd palette).
constexpr uint32_t kNightScreen = 0x061013;
constexpr uint32_t kClock = 0xC9BFA6;
constexpr uint32_t kWork = 0x6CBAD3;    // busy minutes in the hourly bars
constexpr uint32_t kTrack = 0x24363A;   // meter tracks and the stubs of hours still to come
constexpr uint32_t kAxis = 0x2C3B3E;
constexpr uint32_t kWater = 0x1F5868;
constexpr uint32_t kWaterHigh = 0x3F8AA0;
constexpr uint32_t kRipple = 0x3A8199;
constexpr uint32_t kDashed = 0x4A5D60;
constexpr uint32_t kGood = 0x66E68C;
constexpr uint32_t kWarn = 0xFFBA52;
constexpr uint32_t kOver = 0xFF7D7D;
constexpr uint32_t kIconInk = 0x0E1A1D;

constexpr ui::Box kBigBeaver = ui::kBeaver;  // 96x72 at (8, 8)
constexpr ui::Box kSmallBeaver{8, 8, 48, 36};
constexpr ui::Box kDamBeaver{96, 91, 96, 72};  // feet on the water line
constexpr ui::Box kNightBeaver{128, 172, 64, 48};
constexpr int kBesideBig = 116;   // text beside the 96x72 beaver
constexpr int kBesideSmall = 66;  // text beside the 48x36 beaver
using ui::kDotsRight, ui::kDotsGap, ui::kDotsY, ui::kDotRadius;  // the same dots as the main board
constexpr int kLimitsTop = 56, kQueueTop = 58, kQueueStep = 42;

// ---- Decoding ----

template <size_t N>
void copyText(char (&dest)[N], JsonVariantConst value) {
  dest[0] = '\0';
  const char* raw = value.as<const char*>();
  if (!raw || !*raw) return;
  const String text = plain(String(raw));  // the lab sends ASCII already; this keeps a stray accent readable
  const size_t length = std::min<size_t>(text.length(), N - 1);
  memcpy(dest, text.c_str(), length);
  dest[length] = '\0';
  if (text.length() > N - 1) memcpy(dest + N - 4, "...", 4);
  for (size_t i = 0; dest[i]; ++i) {
    if (static_cast<uint8_t>(dest[i]) < 0x20 || static_cast<uint8_t>(dest[i]) > 0x7E) dest[i] = ' ';
  }
}

int number(JsonVariantConst value, int fallback, int low, int high) {
  if (!value.is<int32_t>()) return fallback;
  return std::clamp<int32_t>(value.as<int32_t>(), low, high);
}

bool viewNamed(JsonVariantConst value, View& view) {
  const JsonString name = value.as<JsonString>();
  if (name == "today") view = View::Today;
  else if (name == "limits") view = View::Limits;
  else if (name == "queue") view = View::Queue;
  else if (name == "dam") view = View::Dam;
  else if (name == "hungry") view = View::Hungry;
  else return false;
  return true;
}

ui::Tone toneNamed(JsonVariantConst value) {
  const JsonString tone = value.as<JsonString>();
  if (tone == "good") return ui::Tone::Good;
  if (tone == "warn" || tone == "ahead") return ui::Tone::Ahead;
  if (tone == "over") return ui::Tone::Over;
  if (tone == "dim") return ui::Tone::Dim;
  return ui::Tone::Normal;
}

Icon iconNamed(JsonVariantConst value) {
  const JsonString icon = value.as<JsonString>();
  if (icon == "fail") return Icon::Fail;
  if (icon == "you") return Icon::You;
  if (icon == "ready") return Icon::Ready;
  if (icon == "run") return Icon::Run;
  return Icon::Wait;
}

void decodeToday(JsonObjectConst in, Today& out) {
  copyText(out.busy, in["busy"]);
  copyText(out.peak, in["peak"]);
  copyText(out.line, in["line"]);
  out.start = number(in["start"], 8, 0, 23);
  for (JsonVariantConst minutes : in["hours"].as<JsonArrayConst>()) {
    if (out.hourCount == out.hours.size()) break;
    out.hours[out.hourCount++] = number(minutes, 0, 0, 60);
  }
  out.slots = number(in["slots"], 12, std::max<int>(out.hourCount, 1), out.hours.size());
}

void decodeLimits(JsonObjectConst in, Limits& out) {
  copyText(out.title, in["title"]);
  copyText(out.sub, in["sub"]);
  for (JsonVariantConst group : in["groups"].as<JsonArrayConst>()) {
    if (out.count == out.groups.size()) break;
    LimitGroup& next = out.groups[out.count];
    copyText(next.logo, group["logo"]);
    for (JsonVariantConst row : group["rows"].as<JsonArrayConst>()) {
      if (next.count == next.rows.size()) break;
      LimitRow& item = next.rows[next.count++];
      copyText(item.label, row["label"]);
      item.pct = number(row["pct"], 0, 0, 100);
      item.tone = toneNamed(row["tone"]);
      copyText(item.note, row["note"]);
      copyText(item.value, row["value"]);
    }
    if (next.count) ++out.count;
  }
}

void decodeQueue(JsonObjectConst in, Queue& out) {
  copyText(out.title, in["title"]);
  copyText(out.sub, in["sub"]);
  copyText(out.empty, in["empty"]);
  copyText(out.footer, in["footer"]);
  for (JsonVariantConst row : in["rows"].as<JsonArrayConst>()) {
    if (out.count == out.rows.size()) break;
    QueueRow& item = out.rows[out.count++];
    item.icon = iconNamed(row["icon"]);
    copyText(item.title, row["title"]);
    copyText(item.where, row["where"]);
    item.age = row["age"] | 0u;
  }
}

void decodeDam(JsonObjectConst in, Dam& out) {
  copyText(out.title, in["title"]);
  copyText(out.sub, in["sub"]);
  copyText(out.ticker, in["ticker"]);
  copyText(out.empty, in["empty"]);
  out.logs = number(in["logs"], 0, 0, 999);
}

void decodeHungry(JsonObjectConst in, Hungry& out) {
  out.stale = in["stale"] == true;
  copyText(out.title, in["title"]);
  copyText(out.line, in["line"]);
  copyText(out.hint, in["hint"]);
  copyText(out.last, in["last"]);
  copyText(out.note, in["note"]);
  out.orderCount = 0;
  for (JsonObjectConst order : in["orders"].as<JsonArrayConst>()) {
    if (out.orderCount >= 3) break;
    PastOrder& o = out.orders[out.orderCount++];
    copyText(o.restaurant, order["restaurant"]);
    copyText(o.items, order["items"]);
    copyText(o.when, order["when"]);
  }
}

// ---- Drawing helpers ----

void pen(const lgfx::IFont* font, uint32_t color, textdatum_t datum = top_left) {
  M5Canvas& g = canvas();
  g.setFont(font);
  g.setTextSize(1);
  g.setTextColor(color);
  g.setTextDatum(datum);
}

void line(const char* text, int x, int y, int width) {
  if (*text) fittedLine(String(text), x, y, width);
}

// Up to three wrapped lines from y, `step` pixels apart, in the current pen; returns how many were drawn.
int lines(const char* text, int x, int y, int width, int maxLines, int step) {
  if (!*text) return 0;
  String out[3];
  const int count = wrap(String(text), width, out, std::min(maxLines, 3));
  for (int i = 0; i < count; ++i) canvas().drawString(out[i], x, y + i * step);
  return count;
}

int dotsLeft(const Board& idle) { return kDotsRight - idle.count * kDotsGap - kDotRadius; }

// Page dots, top right: the main board first, then one per view in the swipe order; the one on screen filled.
void dots(const Board& idle, View view) {
  M5Canvas& g = canvas();
  for (int i = 0; i <= idle.count; ++i) {
    const int x = kDotsRight - (idle.count - i) * kDotsGap;
    if (i > 0 && idle.order[i - 1] == view) g.fillCircle(x, kDotsY, kDotRadius, kInk);
    else g.drawCircle(x, kDotsY, kDotRadius, kDim);
  }
}

// The big bold line beside the big beaver (busy time, "Hungry?"): 18 pt, 12 pt when that is too wide, then cut.
void bigLine(const char* text, int baseline, const Board& idle) {
  const int width = dotsLeft(idle) - 6 - kBesideBig;
  pen(&lgfx::fonts::FreeSansBold18pt7b, kInk, baseline_left);
  if (canvas().textWidth(text) > width) canvas().setFont(&lgfx::fonts::FreeSansBold12pt7b);
  line(text, kBesideBig, baseline, width);
}

// Small beaver, title and sub: the header of Limits and Queue.
void smallHeader(const Board& idle, const char* title, const char* sub, uint32_t frame) {
  beaver(kSmallBeaver, Mood::Idle, false, frame);
  pen(&lgfx::fonts::FreeSansBold9pt7b, kInk, baseline_left);
  line(title, kBesideSmall, 25, dotsLeft(idle) - 6 - kBesideSmall);
  pen(&lgfx::fonts::efontJA_12, kDim);
  line(sub, kBesideSmall, 31, kWidth - 8 - kBesideSmall);
}

// Font2 has no bold: two strikes a pixel apart, like the mockups' bold numbers.
void boldString(const String& text, int x, int y) {
  canvas().drawString(text, x, y);
  canvas().drawString(text, x + 1, y);
}

uint32_t mix(uint32_t from, uint32_t to, int num, int den) {
  uint32_t out = 0;
  for (int shift = 0; shift <= 16; shift += 8) {
    const int a = (from >> shift) & 0xFF, b = (to >> shift) & 0xFF;
    out |= static_cast<uint32_t>(a + (b - a) * num / den) << shift;
  }
  return out;
}

String ago(uint32_t seconds) {
  if (seconds < 60) return "now";
  if (seconds < 3600) return String(seconds / 60) + "m";
  if (seconds < 86400) return String(seconds / 3600) + "h";
  return String(seconds / 86400) + "d";
}

// ---- Today ----

String hourLabel(int hour) {
  hour %= 24;
  return String(hour % 12 == 0 ? 12 : hour % 12) + (hour < 12 ? "a" : "p");
}

// Busy minutes per hour as bars on one axis: past hours solid, this hour hollow, hours to come as flat stubs.
void hourBars(const Today& today) {
  M5Canvas& g = canvas();
  constexpr int kLeft = 12, kSpan = 296, kGap = 4, kAxisY = 161, kTall = 64, kStub = 3;
  const int slots = today.slots;
  const auto left = [slots](int i) { return kLeft + i * (kSpan + kGap) / slots; };
  const int shown = std::min<int>(today.hourCount, slots);
  for (int i = 0; i < shown; ++i) {
    const int x = left(i), width = left(i + 1) - kGap - x;
    const int height = (today.hours[i] * kTall + 30) / 60;
    if (i == shown - 1) {
      const int top = kAxisY - std::max(height, 4);
      g.fillRoundRect(x, top, width, kAxisY - top + 3, 2, kWork);
      g.fillRect(x + 2, top + 2, width - 4, kAxisY - top + 1, kScreen);
    } else if (height > 0) {
      g.fillRoundRect(x, kAxisY - height, width, height + 3, 2, kWork);  // rounded top; the feet go under the axis
    }
  }
  g.fillRect(kLeft, kAxisY, kSpan, 4, kScreen);
  g.drawFastHLine(kLeft, kAxisY, kSpan, kAxis);
  for (int i = shown; i < slots; ++i) g.fillRect(left(i), kAxisY - kStub, left(i + 1) - kGap - left(i), kStub, kTrack);
  pen(&lgfx::fonts::efontJA_12, kDim);
  for (int i = 0; i < slots; i += 2) g.drawString(hourLabel(today.start + i), left(i), 165);
}

void todayView(const Board& idle, const ui::Board& board, uint32_t frame) {
  const Today& today = idle.today;
  beaver(kBigBeaver, Mood::Idle, false, frame);
  bigLine(today.busy, 40, idle);
  pen(&lgfx::fonts::Font2, kDim);
  if (today.busy[0]) canvas().drawString("of agent work today", kBesideBig + 1, 48);
  line(today.peak, kBesideBig + 1, 64, kWidth - 8 - kBesideBig - 1);
  hourBars(today);
  pen(&lgfx::fonts::Font2, kInk);
  line(today.line, 12, 181, kWidth - 24);
  if (board.usageCount) usageBar(board);
}

// ---- Limits ----

void meter(int x, int y, int width, uint8_t pct, uint32_t color) {
  M5Canvas& g = canvas();
  g.fillRoundRect(x, y, width, 7, 3, kTrack);
  const int fill = width * std::min<int>(pct, 100) / 100;
  if (fill > 0) g.fillRoundRect(x, y, std::max(fill, 3), 7, fill >= 6 ? 3 : 1, color);
}

void limitsView(const Board& idle, uint32_t frame) {
  const Limits& limits = idle.limits;
  smallHeader(idle, limits.title, limits.sub, frame);
  // The mockup's spacing (32 px with a note, 24 without, 8 between agents), tighter when that runs off the screen.
  int needed = 0;
  for (int g = 0; g < limits.count; ++g) {
    for (int r = 0; r < limits.groups[g].count; ++r) needed += limits.groups[g].rows[r].note[0] ? 32 : 24;
    needed += 8;
  }
  const bool tight = kLimitsTop + needed > kHeight + 4;
  const int noteStep = tight ? 27 : 32, plainStep = tight ? 20 : 24, groupGap = tight ? 4 : 8;
  int y = kLimitsTop;
  for (int gi = 0; gi < limits.count && y + 16 <= kHeight; ++gi) {
    const LimitGroup& group = limits.groups[gi];
    logo(group.logo, 9, y - 1);
    for (int ri = 0; ri < group.count && y + 16 <= kHeight; ++ri) {
      const LimitRow& row = group.rows[ri];
      const uint32_t color = toneColor(row.tone);
      pen(&lgfx::fonts::Font2, kInk);
      line(row.label, 38, y, 62);
      meter(104, y + 5, 150, row.pct, color);
      pen(&lgfx::fonts::Font2, color);
      boldString(String(row.pct) + "%", 262, y);
      int step = plainStep;
      if (row.note[0] && y + 26 <= kHeight) {
        pen(&lgfx::fonts::efontJA_12, kDim);
        line(row.note, 104, y + 13, kWidth - 8 - 104);
        step = noteStep;
      }
      y += step;
    }
    y += groupGap;
  }
}

// ---- Queue ----

// The mockup's row icons: a red cross (CI failed), an amber "!" (needs you), a green check (ready), the working
// spinner (CI running), a dim ring (waiting on someone else).
void queueIcon(Icon icon, int cx, int cy, uint32_t frame) {
  M5Canvas& g = canvas();
  switch (icon) {
    case Icon::Fail:
      g.fillCircle(cx, cy, 7, kOver);
      g.drawWideLine(cx - 3, cy - 3, cx + 3, cy + 3, 1.2f, kIconInk);
      g.drawWideLine(cx - 3, cy + 3, cx + 3, cy - 3, 1.2f, kIconInk);
      break;
    case Icon::You:
      g.fillCircle(cx, cy, 7, kWarn);
      g.fillRect(cx - 1, cy - 4, 2, 5, kIconInk);
      g.fillRect(cx - 1, cy + 2, 2, 2, kIconInk);
      break;
    case Icon::Ready:
      g.fillCircle(cx, cy, 7, kGood);
      g.drawWideLine(cx - 4, cy, cx - 1, cy + 3, 1.2f, kIconInk);
      g.drawWideLine(cx - 1, cy + 3, cx + 4, cy - 3, 1.2f, kIconInk);
      break;
    case Icon::Run:
      statusIcon(ui::RowState::Working, cx, cy, frame);
      break;
    case Icon::Wait:
      g.drawCircle(cx, cy, 6, kDim);
      break;
  }
}

void queueView(const Board& idle, uint32_t now, uint32_t frame) {
  const Queue& queue = idle.queue;
  smallHeader(idle, queue.title, queue.sub, frame);
  M5Canvas& g = canvas();
  if (!queue.count && queue.empty[0]) {
    pen(&lgfx::fonts::Font2, kDim, top_center);
    String out[2];
    const int count = wrap(String(queue.empty), kWidth - 40, out, 2);
    const int top = 121 - count * 17 / 2;
    for (int i = 0; i < count; ++i) g.drawString(out[i], kWidth / 2, top + i * 17);
  }
  const uint32_t extra = (now - idle.receivedAt) / 1000;
  for (int i = 0; i < queue.count; ++i) {
    const QueueRow& row = queue.rows[i];
    const int y = kQueueTop + i * kQueueStep;
    queueIcon(row.icon, 17, y + 11, frame);
    pen(&lgfx::fonts::efontJA_12, kDim, top_right);
    const String age = ago(row.age + extra);
    g.drawString(age, kWidth - 12, y + 2);
    const int titleRight = kWidth - 12 - g.textWidth(age) - 8;
    pen(&lgfx::fonts::efontJA_16, kInk);
    line(row.title, 32, y, titleRight - 32);
    pen(&lgfx::fonts::efontJA_12, kDim);
    line(row.where, 32, y + 18, kWidth - 12 - 32);
  }
  pen(&lgfx::fonts::efontJA_12, kDim);
  line(queue.footer, 12, 214, kWidth - 24);
}

// ---- The dam ----

void damLog(int x, int y, int width, int height) {
  M5Canvas& g = canvas();
  g.fillRoundRect(x, y, width, height, 4, kLog);
  g.fillRect(x + 3, y, width - 6, 2, kLightLog);
  g.fillRect(x + 3, y + height - 2, width - 6, 2, kDarkLog);
  const int ex = x + width - 6, ey = y + height / 2;  // the cut end
  g.fillEllipse(ex, ey, 3, height / 4, kLightLog);
  g.drawEllipse(ex, ey, 3, height / 4, kDarkLog);
}

void dashedBox(int x, int y, int width, int height) {
  M5Canvas& g = canvas();
  for (int i = 2; i < width - 2; i += 7) {
    const int run = std::min(4, width - 2 - i);
    g.drawFastHLine(x + i, y, run, kDashed);
    g.drawFastHLine(x + i, y + height - 1, run, kDashed);
  }
  for (int j = 3; j < height - 3; j += 7) {
    const int run = std::min(4, height - 3 - j);
    g.drawFastVLine(x, y + j, run, kDashed);
    g.drawFastVLine(x + width - 1, y + j, run, kDashed);
  }
}

void damView(const Board& idle, uint32_t frame) {
  const Dam& dam = idle.dam;
  M5Canvas& g = canvas();
  pen(&lgfx::fonts::FreeSansBold9pt7b, kInk, baseline_left);
  line(dam.title, 12, 26, dotsLeft(idle) - 6 - 12);
  pen(&lgfx::fonts::efontJA_12, kDim);
  line(dam.sub, 12, 32, kWidth - 24);

  // The river: lighter at the surface, then deep water, with a few slow ripples.
  constexpr int kSurface = 150, kDepth = 56, kShallow = 20;
  for (int y = 0; y < kDepth; ++y) {
    g.drawFastHLine(0, kSurface + y, kWidth, y < kShallow ? mix(kWaterHigh, kWater, y, kShallow) : kWater);
  }
  const int drift = (frame / 8) % 2 * 2;
  g.fillRect(24 + drift, 166, 40, 2, kRipple);
  g.fillRect(96 - drift, 180, 28, 2, kRipple);
  g.fillRect(40 + drift, 194, 34, 2, kRipple);

  // One log per merged PR, stacked like a dam (at most 8), and the next log's place dashed above them.
  const int logs = std::min<int>(dam.logs, 8);
  const bool crowded = logs > 4;
  const int height = crowded ? 14 : 16, step = crowded ? 16 : 18, shrink = crowded ? 10 : 14;
  for (int i = 0; i <= logs && i < 8; ++i) {
    const int right = 302 - 4 * i, width = 124 - shrink * i, y = 162 - step * i;
    if (i < logs) damLog(right - width, y, width, height);
    else if (logs) dashedBox(right - width + 6, y, width - 12, height);
  }
  beaver(kDamBeaver, logs ? Mood::Ordered : Mood::Idle, false, frame, false);

  if (logs) {
    statusIcon(ui::RowState::Finished, 17, 220, frame);
    pen(&lgfx::fonts::Font2, kInk);
    line(dam.ticker, 28, 212, kWidth - 8 - 28);
  } else {
    // An empty riverbank: the lab's "empty" line, and a recent mention under it when there is one.
    pen(&lgfx::fonts::efontJA_12, kDim);
    line(dam.empty, 12, dam.ticker[0] ? 210 : 216, kWidth - 24);
    pen(&lgfx::fonts::efontJA_12, kInk);
    line(dam.ticker, 12, 225, kWidth - 24);
  }
}

// ---- Hungry ----

// A pixel burrito in 3 px cells: a tan wrap, closed on the left, the open end striped with its filling.
void burrito(int x, int y) {
  constexpr int k = 3;
  constexpr uint32_t kWrap = 0xE8C58C, kShade = 0xC4955A, kLight = 0xF6E0B6;
  const auto cell = [x, y](int cx, int cy, int w, int h, uint32_t color) {
    canvas().fillRect(x + cx * k, y + cy * k, w * k, h * k, color);
  };
  cell(2, 0, 15, 1, kWrap);
  cell(1, 1, 17, 8, kWrap);
  cell(0, 2, 1, 6, kWrap);
  cell(3, 1, 12, 1, kLight);
  cell(1, 8, 17, 1, kShade);
  cell(2, 9, 15, 1, kShade);
  cell(0, 6, 1, 2, kShade);
  cell(6, 2, 1, 4, kShade);   // folds of the wrap
  cell(12, 4, 1, 4, kShade);
  cell(17, 0, 1, 10, kShade);  // the rim of the open end
  cell(18, 1, 1, 8, 0x6CC24A);  // lettuce
  cell(19, 1, 1, 8, 0xE2533C);  // tomato
  cell(20, 2, 1, 6, 0xF2C744);  // cheese
  cell(21, 3, 1, 4, 0x6B3A22);  // beans
}

// A small microphone: capsule, cradle, stem and base, centred on cx - 0.5.
void mic(int cx, int cy, uint32_t color) {
  M5Canvas& g = canvas();
  g.fillRoundRect(cx - 3, cy - 11, 6, 10, 3, color);
  g.fillRect(cx - 6, cy - 5, 2, 5, color);
  g.fillRect(cx + 4, cy - 5, 2, 5, color);
  g.fillRect(cx - 5, cy, 10, 2, color);
  g.fillRect(cx - 1, cy + 2, 2, 3, color);
  g.fillRect(cx - 4, cy + 5, 8, 2, color);
}

void hungryView(const Board& idle, uint32_t frame) {
  const Hungry& hungry = idle.hungry;
  beaver(kBigBeaver, Mood::Idle, true, frame / 3);  // chomping
  bigLine(hungry.title, 40, idle);
  burrito(kBesideBig + 2, 49);
  pen(&lgfx::fonts::Font2, kInk);
  lines(hungry.line, 12, 88, kWidth - 24, 2, 16);
  if (hungry.hint[0]) {
    M5Canvas& g = canvas();
    constexpr int x = 12, y = 126, w = kWidth - 24, h = 34;
    g.drawRoundRect(x, y, w, h, 8, kTooth);
    g.drawRoundRect(x + 1, y + 1, w - 2, h - 2, 7, kTooth);
    mic(30, y + h / 2 + 3, kTooth);
    pen(&lgfx::fonts::Font2, kInk, middle_left);
    line(hungry.hint, 44, y + h / 2, x + w - 10 - 44);
  }
  pen(&lgfx::fonts::efontJA_12, kDim);
  lines(hungry.last, 12, 172, kWidth - 24, 2, 14);
  line(hungry.note, 12, 214, kWidth - 24);
}

// ---- Night ----

void nightView(const Board& idle, uint32_t now, uint32_t frame) {
  M5Canvas& g = canvas();
  g.fillSprite(kNightScreen);
  if (idle.clock >= 0) {
    const uint32_t seconds = clockNow(idle, now);
    const int hour = seconds / 3600, minute = seconds / 60 % 60;
    char time[8];
    snprintf(time, sizeof time, "%d:%02d", hour % 12 == 0 ? 12 : hour % 12, minute);
    const char* half = hour < 12 ? "AM" : "PM";
    pen(&lgfx::fonts::FreeSansBold9pt7b, kClock, baseline_left);
    const int halfWidth = g.textWidth(half);
    pen(&lgfx::fonts::FreeSansBold24pt7b, kClock, baseline_left);
    const int timeWidth = g.textWidth(time);
    const int x = (kWidth - timeWidth - 6 - halfWidth) / 2;
    g.drawString(time, x, 100);
    pen(&lgfx::fonts::FreeSansBold9pt7b, kClock, baseline_left);
    g.drawString(half, x + timeWidth + 6, 100);
  }
  pen(&lgfx::fonts::Font2, kDim, top_center);
  line(idle.night.line1, kWidth / 2, 122, kWidth - 24);
  line(idle.night.line2, kWidth / 2, 140, kWidth - 24);
  beaver(kNightBeaver, Mood::Asleep, false, frame);
  const int rise = (frame / 8) % 2;
  pen(&lgfx::fonts::efontJA_12, kDim);
  g.drawString("z", 196, 170 - rise);
  pen(&lgfx::fonts::Font2, kDim);
  g.drawString("z", 204, 156 - rise);
}
}  // namespace

bool Board::inOrder(View view) const { return indexOf(view) >= 0; }

int Board::indexOf(View view) const {
  for (int i = 0; i < count; ++i) {
    if (order[i] == view) return i;
  }
  return -1;
}

void decode(JsonVariantConst in, Board& out) {
  static_assert(std::is_trivially_copyable<Board>::value, "reset by copy, never a large temporary on the stack");
  static const Board kEmpty{};
  out = kEmpty;
  const JsonObjectConst idle = in.as<JsonObjectConst>();
  if (idle.isNull()) return;
  out.active = idle["active"] == true;

  bool present[kCarouselViews] = {};
  const auto part = [&idle](const char* name) { return idle[name].as<JsonObjectConst>(); };
  if (const auto today = part("today"); !today.isNull()) {
    decodeToday(today, out.today);
    present[static_cast<int>(View::Today)] = true;
  }
  if (const auto limits = part("limits"); !limits.isNull()) {
    decodeLimits(limits, out.limits);
    present[static_cast<int>(View::Limits)] = true;
  }
  if (const auto queue = part("queue"); !queue.isNull()) {
    decodeQueue(queue, out.queue);
    present[static_cast<int>(View::Queue)] = true;
  }
  if (const auto dam = part("dam"); !dam.isNull()) {
    decodeDam(dam, out.dam);
    present[static_cast<int>(View::Dam)] = true;
  }
  if (const auto hungry = part("hungry"); !hungry.isNull()) {
    decodeHungry(hungry, out.hungry);
    present[static_cast<int>(View::Hungry)] = true;
  }
  if (const auto night = part("night"); !night.isNull()) {
    copyText(out.night.line1, night["line1"]);
    copyText(out.night.line2, night["line2"]);
    out.hasNight = true;
  }

  for (JsonVariantConst name : idle["order"].as<JsonArrayConst>()) {
    View view;
    if (out.count == kCarouselViews) break;
    if (viewNamed(name, view) && present[static_cast<int>(view)] && !out.inOrder(view)) out.order[out.count++] = view;
  }
  View home;
  out.home = viewNamed(idle["home"], home) && out.inOrder(home) ? home : out.order[0];
  out.clock = number(idle["clock"], -1, -1, 86399);
  out.nightIn = number(idle["night_in"], -1, -1, INT32_MAX);
}

uint32_t clockNow(const Board& idle, uint32_t now) {
  if (idle.clock < 0) return 0;
  return (static_cast<uint32_t>(idle.clock) + (now - idle.receivedAt) / 1000) % 86400;
}


// ---- Limits and Food in the approved design (ds.h). The other views (Today, Queue, Dam, Night) are not in v1.
uint32_t limitTone(ui::Tone tone) {
  switch (tone) {
    case ui::Tone::Good:  return ds::kGreen;
    case ui::Tone::Ahead: return ds::kOrange;
    case ui::Tone::Over:  return ds::kRed;
    case ui::Tone::Dim:   return ds::kLabel2;
    case ui::Tone::Normal: break;
  }
  return ds::kLabel;
}

int limitsFirst = 0;
bool limitsMore = false;

void limitsViewV1(const Board& idle) {
  // Every agent's limits on one screen (Claude has three windows, Codex two): a title, then per agent a group with
  // one 30 px row per window: name and when it resets, the percent, a thin bar. Dec 2: it was cut off.
  ds::text(ds::Type::Title, ds::kLabel, idle.limits.title[0] ? idle.limits.title : "Usage", ds::kMargin, 8);
  constexpr int kRow = 30, kPad = 5, kGap = 6, kBottom = 224;
  int y = 34;
  limitsMore = false;
  if (!idle.limits.count) {  // no reading yet: say so, never a zero bar (missing data is not zero use)
    ds::paragraph(ds::Type::Body, ds::kLabel2, idle.limits.sub[0] ? idle.limits.sub : "No usage readings yet.",
                  ds::kMargin, y + 6, ds::kW - 2 * ds::kMargin, 3, 20);
    return;
  }
  // Whole agents only, from limitsFirst: one that does not fit waits for a swipe up, with an arrow saying so.
  limitsFirst = std::max(0, std::min<int>(limitsFirst, idle.limits.count - 1));
  if (limitsFirst > 0) ds::chevron(ds::kW - 26, 16, false, ds::kLabel2);
  for (int gi = limitsFirst; gi < idle.limits.count; ++gi) {
    const LimitGroup& group = idle.limits.groups[gi];
    if (!group.count) continue;
    const int rows = group.count;
    if (y + rows * kRow + 2 * kPad > kBottom) {
      limitsMore = true;
      ds::chevron(ds::kW - 26, 228, true, ds::kLabel2);
      break;
    }
    ds::group(8, y, ds::kW - 16, rows * kRow + 2 * kPad);
    ds::logo(group.logo, 16, y + kPad + 5, 16, ds::kGroup);
    for (int i = 0; i < rows; ++i) {
      const LimitRow& row = group.rows[i];
      const int ry = y + kPad + i * kRow;
      const uint32_t color = limitTone(row.tone);
      ds::text(ds::Type::Subhead, ds::kLabel, row.label, 42, ry + 3, 0, top_left, ds::kGroup);
      const int labelEnd = 42 + ds::width(ds::Type::Subhead, row.label) + 8;
      const int right = row.value[0] ? ds::width(ds::Type::Subhead, row.value) + 26 : 64;  // room for "$12.40" or "100%"
      ds::text(ds::Type::Footnote, ds::kLabel2, row.note, labelEnd, ry + 5, ds::kW - right - labelEnd, top_left, ds::kGroup);
      if (row.value[0]) {  // an amount, no limit to measure it against: no bar
        ds::text(ds::Type::Subhead, color, row.value, ds::kW - 18, ry + 3, 0, top_right, ds::kGroup);
      } else {
        ds::text(ds::Type::Subhead, color, String(row.pct) + "%", ds::kW - 18, ry + 3, 0, top_right, ds::kGroup);
        ds::bar(42, ry + 21, ds::kW - 60, 4, row.pct, color);
      }
      if (i + 1 < rows) ds::separator(42, ry + kRow - 1, ds::kW - 50);
    }
    y += rows * kRow + 2 * kPad + kGap;
  }
}

bool sliding = false;  // a long last order is sliding on the food page: frames come faster (idle::animating)

bool animating() { return sliding; }

void hungryViewV1(const Board& idle, uint32_t frame, uint32_t now) {
  ds::text(ds::Type::LargeTitle, ds::kLabel, idle.hungry.title[0] ? idle.hungry.title : "DevinDash", ds::kMargin, 10);
  if (idle.hungry.stale) {
    const auto& b = kFoodRefresh;
    canvas().fillRoundRect(b.x, b.y, b.width, b.height, b.height / 2, ds::kFill);
    ds::text(ds::Type::Headline, ds::kLabel, "Refresh", b.x + b.width / 2, b.y + b.height / 2, 0, middle_center, ds::kFill);
  } else {
    ui::kit::beaver(ui::Box{204, 6, 96, 72}, Mood::Idle, false, frame);
  }
  ds::paragraph(ds::Type::Body, ds::kLabel2, idle.hungry.hint[0] ? idle.hungry.hint : "Tap to load your past orders.",
                ds::kMargin, 44, 184, 2, 20);
  if (idle.hungry.orderCount > 0) {
    // The real past orders, newest first, one row each: restaurant and when, then every item (a long one slides).
    const int rows = idle.hungry.orderCount, top = 92, rowH = 42;
    ds::group(8, top, ds::kW - 16, rows * rowH + 6);
    for (int i = 0; i < rows; ++i) {
      const PastOrder& o = idle.hungry.orders[i];
      const int y = top + 5 + i * rowH;
      const int whenW = o.when[0] ? ds::width(ds::Type::Caption, o.when) + 8 : 0;
      ds::text(ds::Type::Headline, ds::kLabel, o.restaurant, 20, y, ds::kW - 40 - whenW, top_left, ds::kGroup);
      if (o.when[0]) ds::text(ds::Type::Caption, ds::kLabel2, o.when, ds::kW - 20, y + 2, 0, top_right, ds::kGroup);
      sliding |= ds::marquee(ds::Type::Caption, ds::kLabel2, o.items, 20, y + 20, ds::kW - 40, top_left, ds::kGroup, now);
      if (i + 1 < rows) ds::separator(20, y + rowH - 4, ds::kW - 40);
    }
    return;  // no note under the list: the rows take the room
  }
  // The last order: "Last time: <items> - <store>" from the lab, shown as a card.
  String last = idle.hungry.last, item = last, store;
  if (last.startsWith("Last time: ")) item = last.substring(11);
  const int dash = item.lastIndexOf(" - ");
  if (dash > 0) {
    store = item.substring(dash + 3);
    item = item.substring(0, dash);
  }
  if (item.length()) {
    item.setCharAt(0, toupper(item[0]));
    ds::group(8, 102, ds::kW - 16, 68);
    ds::text(ds::Type::Footnote, ds::kLabel2, "LAST ORDER", 20, 110, 0, top_left, ds::kGroup);
    // A long dish slides like a long chat name, so the whole order can be read (Dec 4).
    sliding = ds::marquee(ds::Type::Headline, ds::kLabel, item, 20, 126, ds::kW - 40, top_left, ds::kGroup, now);
    ds::text(ds::Type::Caption, ds::kLabel2, store, 20, 148, ds::kW - 40, top_left, ds::kGroup);
  }
  if (idle.hungry.note[0]) ds::paragraph(ds::Type::Caption, ds::kLabel3, idle.hungry.note, ds::kMargin, 184, ds::kW - 24, 2, 16);
}

bool draw(View view, const Board& idle, const ui::Board& board, uint32_t now) {
  if (!ready()) return false;
  const uint32_t frame = now / kFrameMs;
  sliding = false;
  if (view == View::Night) {
    nightView(idle, now, frame);
  } else {
    const bool v1 = view == View::Limits || view == View::Hungry;  // the approved design
    canvas().fillSprite(v1 ? ds::kBg : kScreen);
    switch (view) {
      case View::Today:  todayView(idle, board, frame); break;
      case View::Limits: limitsViewV1(idle); break;
      case View::Queue:  queueView(idle, now, frame); break;
      case View::Dam:    damView(idle, frame); break;
      case View::Hungry: hungryViewV1(idle, frame, now); break;
      case View::Night:  break;
    }
    if (v1) ds::pageDots(idle.count + 1, idle.indexOf(view) + 1, 230);  // the board is page 0
    else dots(idle, view);
  }
  present();
  return true;
}
}  // namespace idle
