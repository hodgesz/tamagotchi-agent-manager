#pragma once

// The idle carousel: what the beaver shows when no agent is working, waiting or in error. The lab computes every
// view ("idle" in the board message); the device only decodes, draws and swipes between them.

#include <ArduinoJson.h>
#include <array>

#include "ui.h"

namespace idle {
enum class View : uint8_t { Today, Limits, Queue, Dam, Hungry, Night };
constexpr uint8_t kCarouselViews = 5;  // Today .. Hungry; Night is never in the swipe order

// Text fields are fixed buffers sized to the contract's limits plus room; longer input is cut with "...".
using Title = char[32];  // titles: at most 24 characters
using Line = char[64];   // sub, line, hint, last, note, footer, empty, ticker: at most 52
using Name = char[48];   // queue row title and where: at most 40
using Label = char[16];  // limit labels (at most 10), "5h 07m"

enum class Icon : uint8_t { Fail, You, Ready, Run, Wait };

struct Today {
  Label busy;
  Line peak, line;
  uint8_t start = 8;  // first hour drawn
  std::array<uint8_t, 16> hours{};  // busy minutes per hour from `start`; the last one is the current hour
  uint8_t hourCount = 0;
  uint8_t slots = 12;  // bars drawn: hours after the current one are flat stubs
};

struct LimitRow {
  Label label;
  uint8_t pct = 0;
  ui::Tone tone = ui::Tone::Normal;
  Line note;
  Label value;  // an amount with no limit ("$4.12", Devin this month): drawn instead of the percent, with no bar
};

struct LimitGroup {
  char logo[12];
  std::array<LimitRow, 3> rows;
  uint8_t count = 0;
};

struct Limits {
  Title title;
  Line sub;
  std::array<LimitGroup, 3> groups;  // Claude, Codex, Devin
  uint8_t count = 0;
};

struct QueueRow {
  Icon icon = Icon::Wait;
  Name title, where;
  uint32_t age = 0;  // seconds since the PR's last update, when the message arrived
};

struct Queue {
  Title title;
  Line sub, empty, footer;
  std::array<QueueRow, 3> rows;
  uint8_t count = 0;
};

struct Dam {
  Title title;
  Line sub, ticker, empty;
  uint16_t logs = 0;
};

struct PastOrder {
  char restaurant[48];
  char items[112];  // every item and change; a long one slides
  char when[16];    // "Nov 16"
};

constexpr ui::Box kFoodRefresh{208, 18, 100, 44};  // Dec 15: the header leaves all three rows free

struct Hungry {
  Title title;
  Line line, hint, note;
  char last[112];  // the last order, whole: the page slides a long one (Dec 4); the lab sends at most 110
  PastOrder orders[3];  // the real past orders Devin read, newest first (live DevinDash): all three on the page
  uint8_t orderCount = 0;
  bool stale = false;
};

struct Night {
  Line line1, line2;
};

struct Board {
  bool active = false;
  std::array<View, kCarouselViews> order{};
  uint8_t count = 0;  // views in the swipe order
  View home = View::Today;
  int32_t clock = -1;    // local seconds since midnight when the message was built; -1 unknown
  int32_t nightIn = -1;  // seconds after receipt when Night may show; -1 not tonight
  bool hasNight = false;
  uint32_t receivedAt = 0;  // millis() when the message arrived
  Today today;
  Limits limits;
  Queue queue;
  Dam dam;
  Hungry hungry;
  Night night;

  bool inOrder(View view) const;
  int indexOf(View view) const;  // -1 when not in the order
};

// Replaces `out` with board.idle; a missing or malformed part only leaves its view out.
void decode(JsonVariantConst idle, Board& out);
// Seconds since midnight now, from the lab's clock and the time since the message arrived.
uint32_t clockNow(const Board& idle, uint32_t now);
// Draws one view (with the page dots) or Night, and sends the frame to the panel.
bool draw(View view, const Board& idle, const ui::Board& board, uint32_t now);
// True while the last frame drawn has a long line sliding (the food page's last order): draw the next one soon.
bool animating();
// The Usage page scrolls by whole agents (Dec 4: "scroll, don't shrink"): the first one shown, and whether
// one below did not fit. main.cpp moves it on a vertical swipe.
extern int limitsFirst;
extern bool limitsMore;
}  // namespace idle
