#pragma once

// Dec 16: one set of colors, baselines and controls for the 320 x 240 sprite.

#include <M5Unified.h>

#include <vector>

#include "ui.h"

namespace ds {
constexpr uint32_t kBg = 0x071012, kGroup = 0x142124, kFill = 0x28383C, kSep = 0x385054;
constexpr uint32_t kLabel = 0xF6F6F0, kLabel2 = 0xBCD0CC, kLabel3 = 0x9DAFAC;
constexpr uint32_t kWater = 0x91E5CF, kDeep = 0x102427, kVoice = 0x203E3C, kWaterDown = 0x79D2BC;
constexpr uint32_t kOrange = 0xFFBC69, kGreen = 0x79DEB2, kRed = 0xFF958B;
constexpr int kW = 320, kH = 240, kMargin = 12;

// The type scale: large title 24 bold, button 20, title 17, body 15, headline 15 semibold, subhead 13, caption 12,
// footnote 11.
enum class Type : uint8_t { LargeTitle, Button, Title, Body, Headline, Subhead, Caption, Footnote };
enum class Icon : uint8_t { Moon, Mute, Bell, List, Gauge, Bag, Check, Cross, Speaker, Chime, Home, VolumeLow, VolumeMid, VolumeHigh };

void begin();  // loads the fonts once
void chevron(int x, int y, bool down, uint32_t color);  // a small "more this way" arrow, 10 x 6 px
void font(Type type);
int width(Type type, const String& text);
int baseline(Type type, int cy);
void line(Type type, uint32_t color, const String& text, int x, int cy, int room, textdatum_t datum = baseline_left,
          uint32_t bg = kBg);
void text(Type type, uint32_t color, const String& text, int x, int y, int maxWidth = kW, textdatum_t datum = top_left,
          uint32_t bg = kBg);
void motion(uint32_t now, bool pause);
// One line that does not fit scrolls instead of ending in "...": it waits, slides to its end, waits, starts over.
// Returns true while it is moving, so the caller can draw frames often enough for a smooth slide.
bool marquee(Type type, uint32_t color, const String& text, int x, int y, int maxWidth, textdatum_t datum, uint32_t bg,
             uint32_t now);
// The console's "still on": sliding lines rest at their start, for screenshots (scripts/review_screens.py).
extern bool still;
// Byte ranges into the original text. A fixed-height field needs only its visible lines.
struct Line {
  size_t start, end;
  size_t next(const String& text) const {
    return end + (end < text.length() && (text[end] == ' ' || text[end] == '\n'));
  }
  String get(const String& text) const { return text.substring(start, end); }
};
Line nextLine(Type type, const String& text, int width, size_t start);
std::vector<Line> wrap(Type type, const String& text, int width, bool balance = false, size_t limit = SIZE_MAX);
void mic(int axis, int cy, bool hero, uint32_t color, uint32_t bg);
void pair(Type type, const String& label, int cx, int cy, int room, uint32_t color, uint32_t bg, bool plus = false);
enum class Control { Primary, Secondary, Voice, Destructive, Quiet, Utility, Yes, Unavailable };
bool control(const ui::Box& box, Control style, const String& label, bool down = false, bool disabled = false,
             bool microphone = false, Type type = Type::Headline);
void group(int x, int y, int w, int h, uint32_t color = kGroup);
void separator(int x, int y, int w);
void button(const ui::Box& box, const String& label, uint32_t fill, uint32_t color, Type type = Type::Headline);
// iOS activity indicator: eight dots, the bright one turning.
void spinner(int cx, int cy, int r, uint32_t frame, uint32_t color = kLabel2, uint32_t bg = kBg);
// The undo timer: a ring that empties as `left` goes from 1 to 0.
void ring(int cx, int cy, int r, int thickness, float left, uint32_t color, uint32_t track);
// Simple line icons, one weight, one color (no emoji), in an s x s box; `bg` is what is behind them.
void icon(Icon icon, int x, int y, int s, uint32_t color, uint32_t bg);
void bar(int x, int y, int w, int h, int pct, uint32_t color);
void pageDots(int count, int current, int y, bool face = false, int center = kW / 2);
uint32_t usageTone(ui::Tone tone, bool stale = false);
void status(ui::RowState state, int cx, int cy, uint32_t frame, int size = 16, uint32_t bg = kGroup);
// Dec 16: give the last visible line the entire remaining text to reveal.
bool reveal(Type type, uint32_t ink, const String& text, int x, int cy, int room, uint32_t bg = kBg,
            int lines = 1, int step = 20);
void grabber();
// An agent logo scaled to `size`, blended onto `bg`. False for an unknown name.
bool logo(const char* name, int x, int y, int size, uint32_t bg);
}  // namespace ds
