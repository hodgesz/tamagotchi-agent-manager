#pragma once

// The lab screen's drawing pieces, shared with the idle views (idle_ui.cpp). Implemented in ui.cpp, so there is one
// beaver, one usage bar and one set of status icons on the device.

#include <M5Unified.h>

#include "ui.h"

namespace ui::kit {
// The lab page's colors (ui.cpp checks they match its own).
constexpr uint32_t kScreen = 0x0E1A1D;
constexpr uint32_t kInk = 0xF1E6CC;
constexpr uint32_t kDim = 0x86A59E;
constexpr uint32_t kWaitText = 0xFFC46B;
constexpr uint32_t kErrorText = 0xFF9C8C;
constexpr uint32_t kTooth = 0xF6A23A;  // the beaver's teeth, the device's accent color
constexpr uint32_t kLog = 0xA9743F;
constexpr uint32_t kDarkLog = 0x74491F;
constexpr uint32_t kLightLog = 0xC08A52;
constexpr uint32_t kFrameMs = 125;

M5Canvas& canvas();
bool ready();
// Sends the finished frame to the panel.
void present();
// The beaver at any 4:3 box. `sky` false leaves out the sky, the stars and the log floor (it stands on the scene).
void beaver(const Box& box, Mood mood, bool speaking, uint32_t frame, bool sky = true);
// The usage bar at the bottom, exactly as the board draws it.
void usageBar(const Board& board);
void statusIcon(RowState state, int cx, int cy, uint32_t frame);
// A 22x22 agent logo ("claude", "codex", "openai", "devin"); false when the name is unknown.
bool logo(const char* name, int x, int y);
uint32_t toneColor(Tone tone);
// Typographic punctuation and accents folded to ASCII (the device fonts have ASCII glyphs only).
String plain(const String& text);
// One line in the current font, cut with "..." when wider than `width`.
void fittedLine(const String& text, int x, int y, int width);
// Word wrap into at most maxLines lines (at most 6); the last line ends in "..." when the text does not fit.
int wrap(const String& text, int width, String* lines, int maxLines);
}  // namespace ui::kit
