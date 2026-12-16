#pragma once

// The lab screen's drawing pieces, shared with the idle views (idle_ui.cpp). Implemented in ui.cpp, so there is one
// beaver, one usage bar and one set of status icons on the device.

#include <M5Unified.h>

#include "ui.h"

namespace ui::kit {
constexpr uint32_t kDim = 0x86A59E;
constexpr uint32_t kLog = 0xA9743F;
constexpr uint32_t kDarkLog = 0x74491F;
constexpr uint32_t kLightLog = 0xC08A52;
constexpr uint32_t kFrameMs = 125;

M5Canvas& canvas();
bool ready();
// Sends the finished frame to the panel.
void present(bool sliding);
// The beaver at any 4:3 box. `sky` false leaves out the sky, the stars and the log floor (it stands on the scene).
void beaver(const Box& box, Mood mood, bool speaking, uint32_t frame, bool sky = true);
// The usage bar at the bottom, exactly as the board draws it.
void usageBar(const Board& board, uint32_t now);
// Typographic punctuation and accents folded to ASCII (the device fonts have ASCII glyphs only).
String plain(const String& text);
// One line in the current font, cut with "..." when wider than `width`.
void fittedLine(const String& text, int x, int y, int width);
}  // namespace ui::kit
