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
using ds::Type;
bool sliding = false;

constexpr int kWidth = 320;
constexpr uint32_t kNightScreen = 0x061013;
constexpr uint32_t kClock = 0xC9BFA6;
constexpr uint32_t kWater = 0x1F5868;
constexpr uint32_t kWaterHigh = 0x3F8AA0;
constexpr uint32_t kRipple = 0x3A8199;
constexpr uint32_t kDashed = 0x4A5D60;
constexpr ui::Box kBigBeaver = ui::kBeaver;  // 96x72 at (8, 8)
constexpr ui::Box kDamBeaver{96, 91, 96, 72};  // feet on the water line
constexpr ui::Box kNightBeaver{128, 172, 64, 48};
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
    next.stale = group["stale"] == true;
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
  constexpr int kLeft = 12, kSpan = 296, kGap = 4, kAxisY = 160, kTall = 64, kStub = 3;
  const int slots = today.slots;
  const auto left = [slots](int i) { return kLeft + i * (kSpan + kGap) / slots; };
  const int shown = std::min<int>(today.hourCount, slots);
  for (int i = 0; i < shown; ++i) {
    const int x = left(i), width = left(i + 1) - kGap - x;
    const int height = (today.hours[i] * kTall + 30) / 60;
    if (i == shown - 1) {
      const int top = kAxisY - std::max(height, 4);
      g.fillRoundRect(x, top, width, kAxisY - top + 3, 2, ds::kWater);
      g.fillRect(x + 2, top + 2, width - 4, kAxisY - top + 1, ds::kBg);
    } else if (height > 0) {
      g.fillRoundRect(x, kAxisY - height, width, height + 3, 2, ds::kWater);  // rounded top; the feet go under the axis
    }
  }
  g.fillRect(kLeft, kAxisY, kSpan, 4, ds::kBg);
  g.drawFastHLine(kLeft, kAxisY, kSpan, ds::kSep);
  for (int i = shown; i < slots; ++i) g.fillRect(left(i), kAxisY - kStub, left(i + 1) - kGap - left(i), kStub, ds::kFill);
  for (int i = 0; i < slots; i += 2)
    ds::line(Type::Footnote, ds::kLabel2, hourLabel(today.start + i), left(i), 169, 32);
}

void todayView(const Board& idle, const ui::Board& board, uint32_t frame, uint32_t now) {
  const Today& today = idle.today;
  beaver(kBigBeaver, Mood::Idle, false, frame);
  ds::line(Type::LargeTitle, ds::kLabel, today.busy, 116, 22, 192);
  if (today.busy[0]) ds::line(Type::Body, ds::kLabel2, "of agent work today", 116, 48, 192);
  sliding |= ds::reveal(Type::Subhead, ds::kLabel2, today.peak, 116, 70, 192);
  hourBars(today);
  sliding |= ds::reveal(Type::Subhead, ds::kLabel, today.line, 12, 190, 296);
  usageBar(board, now);
}

void queueView(const Board& idle, uint32_t now, uint32_t frame) {
  const auto& q = idle.queue;
  beaver({8, 4, 48, 36}, Mood::Idle, false, frame);
  ds::line(Type::Title, ds::kLabel, q.title, 66, 12, 242);
  sliding |= ds::reveal(Type::Caption, ds::kLabel2, q.sub, 66, 32, 242);
  if (!q.count) sliding |= ds::reveal(Type::Body, ds::kLabel2, q.empty, 12, 104, 296, ds::kBg, 3);
  else ds::group(8, 44, 304, 48 * q.count);
  for (int i = 0; i < q.count; ++i) {
    const auto& row = q.rows[i];
    const int y = 44 + 48 * i;
    if (i) ds::separator(42, y, 258);
    if (row.icon == Icon::Wait) canvas().drawCircle(24, y + 24, 6, ds::kLabel2);
    else ds::status(row.icon == Icon::Fail ? ui::RowState::Error : row.icon == Icon::You ? ui::RowState::Waiting :
                    row.icon == Icon::Ready ? ui::RowState::Finished : ui::RowState::Working, 24, y + 24, frame);
    const String age = ago(row.age + (now - idle.receivedAt) / 1000);
    const int w = ds::width(Type::Caption, age);
    ds::line(Type::Caption, ds::kLabel2, age, 300, y + 14, w, baseline_right, ds::kGroup);
    sliding |= ds::reveal(Type::Headline, ds::kLabel, row.title, 42, y + 14, 250 - w, ds::kGroup);
    sliding |= ds::reveal(Type::Caption, ds::kLabel2, row.where, 42, y + 34, 258, ds::kGroup);
  }
  sliding |= ds::reveal(Type::Caption, ds::kLabel2, q.footer, 12, 208, 296);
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
  ds::line(Type::Button, ds::kLabel, dam.title, 12, 16, 296);
  sliding |= ds::reveal(Type::Caption, ds::kLabel2, dam.sub, 12, 38, 296);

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

  // Dec 16: back the footer with the screen color, keeping the waterline and log pile in place.
  g.fillRect(0, 192, 320, 48, ds::kBg);
  if (logs) {
    ds::status(ui::RowState::Finished, 20, 202, frame, 16, ds::kBg);
    sliding |= ds::reveal(Type::Caption, ds::kLabel, dam.ticker, 36, 202, 272, ds::kBg, 2, 16);
  } else {
    sliding |= ds::reveal(Type::Caption, ds::kLabel2, dam.empty, 12, 202, 296);
    sliding |= ds::reveal(Type::Caption, ds::kLabel, dam.ticker, 12, 218, 296);
  }
}

// ---- Night ----

void nightView(const Board& idle, uint32_t now, uint32_t frame) {
  M5Canvas& g = canvas();
  g.fillSprite(kNightScreen);
  const int32_t seconds = idle.clock.at(now);
  if (seconds >= 0) {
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

void decode(JsonVariantConst in, Board& out, uint32_t now) {
  static_assert(std::is_trivially_copyable<Board>::value, "reset by copy, never a large temporary on the stack");
  static const Board kEmpty{};
  const Clock last = out.clock;
  out = kEmpty;
  out.receivedAt = now;
  out.clock = last;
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
  if (idle["clock"].is<uint32_t>() && idle["clock"].as<uint32_t>() < 86400)
    out.clock = {idle["clock"].as<int32_t>(), now};
  out.nightIn = number(idle["night_in"], -1, -1, INT32_MAX);
}

int limitsFirst = 0;
bool limitsMore = false;

namespace {
String amount(const LimitRow& row) {
  return row.value[0] ? String(row.value) : String(row.pct) + "%";
}

// Dec 16: match the board by agent. A dim tone alone can also mean there is no weekly pace.
bool staleReading(const LimitGroup& group, const ui::Board& board) {
  for (int i = 0; i < board.usageCount; ++i)
    if (board.usage[i].logo == group.logo && board.usage[i].stale) return true;
  return group.stale;
}

void limitsView(const Limits& limits, const ui::Board& board) {
  ds::line(Type::Button, ds::kLabel, limits.title[0] ? limits.title : "Usage", 12, 18, 268);
  limitsFirst = std::clamp(limitsFirst, 0, std::max(0, limits.count - 1));
  limitsMore = false;
  if (!limits.count) {
    sliding |= ds::reveal(Type::Body, ds::kLabel2, limits.sub[0] ? limits.sub : "No usage readings yet.",
                          12, 66, 296, ds::kBg, 3);
    return;
  }
  if (limitsFirst) ds::chevron(293, 15, false, ds::kLabel2);
  int y = 36;
  for (int gi = limitsFirst; gi < limits.count; ++gi) {
    const auto& group = limits.groups[gi];
    const int h = group.count * 32 + 8;
    if (y + h > 220) {
      limitsMore = true;
      ds::chevron(293, 227, true, ds::kLabel2);
      break;
    }
    ds::group(8, y, 304, h);
    ds::logo(group.logo, 16, y + 8, 22, ds::kGroup);
    int labelW = 0, valueW = 0;
    for (int i = 0; i < group.count; ++i) {
      labelW = std::max(labelW, ds::width(Type::Subhead, group.rows[i].label));
      valueW = std::max(valueW, ds::width(Type::Subhead, amount(group.rows[i])));
    }
    const bool stale = staleReading(group, board);
    const int noteX = 46 + labelW + 8;
    for (int i = 0; i < group.count; ++i) {
      const auto& row = group.rows[i];
      const int r = y + 4 + 32 * i;
      const uint32_t ink = ds::usageTone(row.tone, stale);
      ds::line(Type::Subhead, ds::kLabel, row.label, 46, r + 10, labelW, baseline_left, ds::kGroup);
      const String note = stale ? String("Stale   ") + row.note : String(row.note);
      sliding |= ds::reveal(Type::Caption, stale ? ds::kOrange : ds::kLabel2, note, noteX, r + 10,
                            300 - valueW - 8 - noteX, ds::kGroup);
      ds::line(Type::Subhead, ink, amount(row), 300, r + 10, valueW, baseline_right, ds::kGroup);
      if (!row.value[0]) ds::bar(46, r + 22, 254, 4, row.pct, ink);
    }
    y += h + 8;
  }
}

void hungryView(const Hungry& h, uint32_t frame, bool refreshDown) {
  ds::line(Type::Button, ds::kLabel, h.title[0] ? h.title : "DevinDash", 12, 24, 184);
  if (h.stale) {
    const auto& b = kFoodRefresh;
    ds::button({b.x + 4, b.y + 6, b.width - 8, 32}, "Refresh", refreshDown ? ds::kSep : ds::kFill,
               ds::kLabel, Type::Subhead);
  } else beaver({208, 8, 96, 72}, Mood::Idle, false, frame);
  const String hint = h.hint[0] ? h.hint : "Tap to load your past orders.";
  const bool empty = !h.orderCount && !h.last[0];
  sliding |= ds::reveal(Type::Body, ds::kLabel2, hint, 12, 54, 184, ds::kBg, empty ? 5 : 2);
  if (h.orderCount) {
    ds::group(8, 88, 304, 44 * h.orderCount);
    for (int i = 0; i < h.orderCount; ++i) {
      const PastOrder& o = h.orders[i];
      const int y = 88 + i * 44;
      const int w = ds::width(Type::Caption, o.when);
      if (i) ds::separator(20, y, 280);
      sliding |= ds::reveal(Type::Headline, ds::kLabel, o.restaurant, 20, y + 12, 272 - w, ds::kGroup);
      ds::line(Type::Caption, ds::kLabel2, o.when, 300, y + 12, w, baseline_right, ds::kGroup);
      sliding |= ds::reveal(Type::Caption, ds::kLabel2, o.items, 20, y + 31, 280, ds::kGroup);
    }
    return;
  }
  if (!empty) {
    String item = h.last, store;
    if (item.startsWith("Last time: ")) item.remove(0, 11);
    const int dash = item.lastIndexOf(" - ");
    if (dash > 0) {
      store = item.substring(dash + 3);
      item.remove(dash);
    }
    ds::group(12, 92, 296, 84);
    const int labelW = ds::width(Type::Caption, "Last order");
    if (ds::width(Type::Subhead, store) + labelW + 8 <= 272)
      ds::line(Type::Caption, ds::kLabel2, "Last order", 296, 110, labelW, baseline_right, ds::kGroup);
    sliding |= ds::reveal(Type::Subhead, ds::kLabel2, store, 24, 110, 272, ds::kGroup);
    sliding |= ds::reveal(Type::Body, ds::kLabel, item, 24, 134, 272, ds::kGroup, 2);
  }
  sliding |= ds::reveal(Type::Caption, ds::kLabel2, h.note, 12, 194, 296, ds::kBg, 2, 16);
}
}  // namespace

bool draw(View view, const Board& idle, const ui::Board& board, uint32_t now, bool refreshDown) {
  if (!ready()) return false;
  const uint32_t frame = now / kFrameMs;
  sliding = false;
  if (view == View::Night) {
    nightView(idle, now, frame);
  } else {
    canvas().fillSprite(ds::kBg);
    switch (view) {
      case View::Today:  todayView(idle, board, frame, now); break;
      case View::Limits: limitsView(idle.limits, board); break;
      case View::Queue:  queueView(idle, now, frame); break;
      case View::Dam:    damView(idle, frame); break;
      case View::Hungry: hungryView(idle.hungry, frame, refreshDown); break;
      case View::Night:  break;
    }
    ds::pageDots(idle.count + 1, idle.indexOf(view) + 1, 230);  // the board is page 0
  }
  present(sliding);
  return true;
}
}  // namespace idle
