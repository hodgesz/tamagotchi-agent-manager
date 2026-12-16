#pragma once

// The display system approved Dec 2 (an iPhone-style system for a 2-inch screen): one typeface (Inter, anti-aliased)
// in a fixed type scale, the iOS dark palette, a 12 px margin and 8 px steps, and the shared pieces every screen is
// built from. Every screen draws with these, so the device looks and behaves the same everywhere.

#include <M5Unified.h>

#include <vector>

#include "ui.h"

namespace ds {
// iOS dark palette
constexpr uint32_t kBg = 0x000000;      // the screen
constexpr uint32_t kGroup = 0x1C1C1E;   // grouped lists, cards, tiles
constexpr uint32_t kFill = 0x2C2C2E;    // gray buttons, bar tracks
constexpr uint32_t kSep = 0x38383A;     // separators
constexpr uint32_t kLabel = 0xFFFFFF;
constexpr uint32_t kLabel2 = 0x98989F;  // secondary text
constexpr uint32_t kLabel3 = 0x636366;  // tertiary text, inactive dots
constexpr uint32_t kGreen = 0x30D158;   // done
constexpr uint32_t kOrange = 0xFF9F0A;  // needs you, the undo timer
constexpr uint32_t kRed = 0xFF453A;     // error, destructive
constexpr uint32_t kBlue = 0x0A84FF;    // primary action (Send), text buttons
constexpr uint32_t kIndigo = 0x5E5CE6;  // a control that is on
constexpr int kW = 320, kH = 240, kMargin = 12;

// The type scale: large title 24 bold, button 20, title 17, body 15, headline 15 semibold, subhead 13, caption 12,
// footnote 11.
enum class Type : uint8_t { LargeTitle, Button, Title, Body, Headline, Subhead, Caption, Footnote };
enum class Icon : uint8_t { Moon, Mute, Bell, List, Gauge, Bag, Check, Cross, Mic, Speaker, Chime, Home, VolumeLow, VolumeMid, VolumeHigh };

void begin();  // loads the fonts once
void chevron(int x, int y, bool down, uint32_t color);  // a small "more this way" arrow, 10 x 6 px
void font(Type type);
int width(Type type, const String& text);
// One line. With maxWidth > 0, a longer text ends in "...".
void text(Type type, uint32_t color, const String& text, int x, int y, int maxWidth = 0, textdatum_t datum = top_left,
          uint32_t bg = kBg);
// Word wrap into at most maxLines lines; the last one ends in "..." when the text does not fit. Returns the lines drawn.
// One line that does not fit scrolls instead of ending in "...": it waits, slides to its end, waits, starts over.
// Returns true while it is moving, so the caller can draw frames often enough for a smooth slide.
bool marquee(Type type, uint32_t color, const String& text, int x, int y, int maxWidth, textdatum_t datum, uint32_t bg,
             uint32_t now);
// True after paragraph() left any of its text off the screen: then nothing may approve that text (Dec 3).
extern bool lastCut;
// The console's "still on": sliding lines rest at their start, for screenshots (scripts/review_screens.py).
extern bool still;
int paragraph(Type type, uint32_t color, const String& text, int x, int y, int width, int maxLines, int lineHeight,
              uint32_t bg = kBg);
// The lines paragraph() would draw with no line limit: a long text shown a few lines at a time (a spoken draft).
std::vector<String> wrap(Type type, const String& text, int width);
void group(int x, int y, int w, int h, uint32_t color = kGroup);
void separator(int x, int y, int w);
void button(const ui::Box& box, const String& label, uint32_t fill, uint32_t color, Type type = Type::Headline);
// iOS activity indicator: eight dots, the bright one turning.
void spinner(int cx, int cy, int r, uint32_t frame, uint32_t color = kLabel2);
// The undo timer: a ring that empties as `left` goes from 1 to 0.
void ring(int cx, int cy, int r, int thickness, float left, uint32_t color, uint32_t track);
// Simple line icons, one weight, one color (no emoji), in an s x s box; `bg` is what is behind them.
void icon(Icon icon, int x, int y, int s, uint32_t color, uint32_t bg);
void bar(int x, int y, int w, int h, int pct, uint32_t color);
void pageDots(int count, int current, int y);
void grabber();
// An agent logo scaled to `size`, blended onto `bg`. False for an unknown name.
bool logo(const char* name, int x, int y, int size, uint32_t bg);
uint32_t agentColor(const String& agent);
}  // namespace ds
