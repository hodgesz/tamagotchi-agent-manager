#include "ds.h"

#include <cmath>

#include "fonts_inter.h"
#include "logos.h"
#include "ui_kit.h"

namespace {
lgfx::VLWfont faces[8];
lgfx::PointerWrapper sources[8];
bool loaded = false;

M5Canvas& g() { return ui::kit::canvas(); }

uint32_t mix(uint32_t fg, uint32_t bg, uint32_t a) {
  const auto ch = [&](int shift) { return ((((fg >> shift) & 0xFF) * a + ((bg >> shift) & 0xFF) * (255 - a)) / 255) << shift; };
  return ch(16) | ch(8) | ch(0);
}
}  // namespace

void ds::begin() {
  if (loaded) return;
  const uint8_t* data[8] = {inter::kLargeTitle, inter::kButton, inter::kTitle, inter::kBody,
                            inter::kHeadline, inter::kSubhead, inter::kCaption, inter::kFootnote};
  const size_t sizes[8] = {inter::kLargeTitleSize, inter::kButtonSize, inter::kTitleSize, inter::kBodySize,
                           inter::kHeadlineSize, inter::kSubheadSize, inter::kCaptionSize, inter::kFootnoteSize};
  for (int i = 0; i < 8; ++i) {
    sources[i].set(data[i], sizes[i]);
    faces[i].loadFont(&sources[i]);
  }
  loaded = true;
}

void ds::font(Type type) {
  begin();
  g().setFont(&faces[static_cast<int>(type)]);
  g().setTextSize(1);
}

int ds::width(Type type, const String& text) {
  font(type);
  return g().textWidth(text);
}

void ds::text(Type type, uint32_t color, const String& text, int x, int y, int maxWidth, textdatum_t datum, uint32_t bg) {
  if (text.isEmpty()) return;
  font(type);
  g().setTextColor(color, bg);  // blend against the known background: no pixel read back, much faster
  g().setTextDatum(datum);
  String line = text;
  if (maxWidth > 0 && g().textWidth(line) > maxWidth) {
    while (line.length() > 1 && g().textWidth(line + "...") > maxWidth) line.remove(line.length() - 1);
    line.trim();
    line += "...";
  }
  g().drawString(line, x, y);
}

bool ds::marquee(Type type, uint32_t color, const String& text, int x, int y, int maxWidth, textdatum_t datum,
                 uint32_t bg, uint32_t now) {
  if (text.isEmpty()) return false;
  font(type);
  const int over = g().textWidth(text) - maxWidth;
  if (over <= 0) {
    ds::text(type, color, text, x, y, 0, datum, bg);
    return false;
  }
  // Wait 1.5 s at the start, slide at 30 px/s, wait 1 s at the end, jump back (a chat name read in one pass).
  constexpr uint32_t kStartMs = 1500, kEndMs = 1000, kPxPerS = 30;
  const uint32_t slideMs = static_cast<uint32_t>(over) * 1000 / kPxPerS;
  const uint32_t t = now % (kStartMs + slideMs + kEndMs);
  const int shift = still || t < kStartMs ? 0 : t < kStartMs + slideMs ? static_cast<int>((t - kStartMs) * kPxPerS / 1000) : over;
  g().setTextColor(color, bg);
  g().setTextDatum(datum);
  g().setClipRect(x, y - 24, maxWidth, 48);  // left-aligned datums only: x is the left edge of the box
  g().drawString(text, x - shift, y);
  g().clearClipRect();
  return true;
}

bool ds::lastCut = false;
bool ds::still = false;

int ds::paragraph(Type type, uint32_t color, const String& text, int x, int y, int width, int maxLines, int lineHeight,
                   uint32_t bg) {
  lastCut = false;  // set when any of the text is not on the screen (an ending "...", a word wider than a line)
  font(type);
  g().setTextColor(color, bg);
  g().setTextDatum(top_left);
  String line;
  int count = 0;
  size_t start = 0;
  const String all = text + " ";
  while (start < all.length() && count < maxLines) {
    const int space = all.indexOf(' ', start);
    const String word = all.substring(start, space < 0 ? all.length() : space);
    start = space < 0 ? all.length() : space + 1;
    if (word.isEmpty()) continue;
    const String joined = line.isEmpty() ? word : line + " " + word;
    if (g().textWidth(joined) <= width || line.isEmpty()) {
      if (line.isEmpty() && g().textWidth(word) > width) lastCut = true;  // one word wider than the line: clipped
      line = joined;
      continue;
    }
    if (count == maxLines - 1) {  // the last line: cut what does not fit
      lastCut = true;
      ds::text(type, color, line + " " + word + "...", x, y + count * lineHeight, width, top_left, bg);
      return count + 1;
    }
    g().drawString(line, x, y + count * lineHeight);
    ++count;
    line = word;
  }
  if (!line.isEmpty() && count < maxLines) {
    if (g().textWidth(line) > width) lastCut = true;
    ds::text(type, color, line, x, y + count * lineHeight, width, top_left, bg);
    ++count;
  } else if (!line.isEmpty()) {
    lastCut = true;  // words left over after the last line
  }
  return count;
}

std::vector<String> ds::wrap(Type type, const String& text, int width) {
  font(type);
  std::vector<String> lines;
  String line;
  size_t start = 0;
  const String all = text + " ";
  while (start < all.length()) {  // the same word wrap as paragraph(), without its line limit
    const int space = all.indexOf(' ', start);
    const String word = all.substring(start, space < 0 ? all.length() : space);
    start = space < 0 ? all.length() : space + 1;
    if (word.isEmpty()) continue;
    const String joined = line.isEmpty() ? word : line + " " + word;
    if (g().textWidth(joined) <= width) {
      line = joined;
      continue;
    }
    if (!line.isEmpty()) lines.push_back(line);
    line = word;
    if (g().textWidth(word) <= width) continue;
    // One word wider than a line (a path, a URL): split it across lines, so the pages show all of it before Yes
    // (Codex, Dec 4: it ended in "..." and Yes still came).
    String piece;
    for (size_t k = 0; k < word.length(); ++k) {
      const String next = piece + word[k];
      if (!piece.isEmpty() && g().textWidth(next) > width) {
        lines.push_back(piece);
        piece = String(word[k]);
      } else {
        piece = next;
      }
    }
    line = piece;
  }
  if (!line.isEmpty()) lines.push_back(line);
  return lines;
}

void ds::chevron(int x, int y, bool down, uint32_t color) {
  if (down) g().fillTriangle(x, y, x + 10, y, x + 5, y + 6, color);
  else g().fillTriangle(x, y + 6, x + 10, y + 6, x + 5, y, color);
}

void ds::group(int x, int y, int w, int h, uint32_t color) { g().fillRoundRect(x, y, w, h, 12, color); }

void ds::separator(int x, int y, int w) { g().drawFastHLine(x, y, w, kSep); }

void ds::button(const ui::Box& b, const String& label, uint32_t fill, uint32_t color, Type type) {
  g().fillRoundRect(b.x, b.y, b.width, b.height, 12, fill);
  if (width(type, label) <= b.width - 16 || b.height < 40) {
    text(type, color, label, b.x + b.width / 2, b.y + b.height / 2, b.width - 16, middle_center, fill);
    return;
  }
  // An agent's own option ("Esvaziar o arquivo") is often longer than the button: two lines of smaller type, so it
  // can be read whole before it is touched (Dec 3 user test), centered as one block.
  font(Type::Subhead);
  String first, rest;
  int from = 0;
  while (from < (int)label.length()) {
    int space = label.indexOf(' ', from);
    if (space < 0) space = label.length();
    const String candidate = first.isEmpty() ? label.substring(0, space) : first + label.substring(from - 1, space);
    if (!first.isEmpty() && g().textWidth(candidate) > b.width - 12) break;
    first = candidate;
    from = space + 1;
  }
  rest = from < (int)label.length() ? label.substring(from) : String("");
  if (rest.isEmpty()) {
    text(Type::Subhead, color, first, b.x + b.width / 2, b.y + b.height / 2, b.width - 12, middle_center, fill);
    return;
  }
  text(Type::Subhead, color, first, b.x + b.width / 2, b.y + b.height / 2 - 9, b.width - 12, middle_center, fill);
  text(Type::Subhead, color, rest, b.x + b.width / 2, b.y + b.height / 2 + 9, b.width - 12, middle_center, fill);
}

void ds::spinner(int cx, int cy, int r, uint32_t frame, uint32_t color) {
  const int head = frame % 8;
  for (int k = 0; k < 8; ++k) {
    const float angle = k * 3.14159265f / 4.0f;
    const int behind = (head - k + 8) % 8;
    const uint32_t alpha = behind == 0 ? 255 : behind == 1 ? 170 : behind == 2 ? 110 : 60;
    g().fillCircle(cx + static_cast<int>(std::round(std::sin(angle) * r)), cy - static_cast<int>(std::round(std::cos(angle) * r)),
                   std::max(1, r / 4), mix(color, kBg, alpha));
  }
}

void ds::ring(int cx, int cy, int r, int thickness, float left, uint32_t color, uint32_t track) {
  g().fillArc(cx, cy, r, r - thickness, 0, 360, track);
  if (left > 0.001f) {  // drains clockwise from the top
    const float end = 270.0f + 360.0f * left;
    g().fillArc(cx, cy, r, r - thickness, 270, end > 360 ? 360 : end, color);
    if (end > 360) g().fillArc(cx, cy, r, r - thickness, 0, end - 360, color);
  }
}

void ds::icon(Icon icon, int x, int y, int s, uint32_t c, uint32_t bg) {
  const float u = s / 24.0f;  // drawn on a 24-unit grid, like the icon sets it mimics
  const auto X = [&](float v) { return x + static_cast<int>(std::round(v * u)); };
  const auto Y = [&](float v) { return y + static_cast<int>(std::round(v * u)); };
  const float w = std::max(1.0f, 1.0f * u);  // stroke radius
  switch (icon) {
    case Icon::Moon:  // a crescent
      g().fillCircle(X(12), Y(12), static_cast<int>(9 * u), c);
      g().fillCircle(X(16.5f), Y(8), static_cast<int>(8 * u), bg);
      break;
    case Icon::Speaker:
    case Icon::Mute:
      g().fillRect(X(3), Y(9), static_cast<int>(4 * u), static_cast<int>(6 * u), c);
      g().fillTriangle(X(6), Y(12), X(12), Y(5), X(12), Y(19), c);
      if (icon == Icon::Speaker) {
        g().fillArc(X(12), Y(12), static_cast<int>(6 * u), static_cast<int>(4 * u), 315, 405, c);
        g().fillArc(X(12), Y(12), static_cast<int>(10 * u), static_cast<int>(8 * u), 315, 405, c);
      } else {
        g().drawWideLine(X(15.5f), Y(9), X(21), Y(15), w, c);
        g().drawWideLine(X(15.5f), Y(15), X(21), Y(9), w, c);
      }
      break;
    case Icon::Bell:  // a bell with a slash: alerts quiet
      g().fillArc(X(12), Y(11), static_cast<int>(7 * u), static_cast<int>(5.5f * u), 180, 360, c);
      g().drawWideLine(X(5.5f), Y(11), X(5.5f), Y(16), w, c);
      g().drawWideLine(X(18.5f), Y(11), X(18.5f), Y(16), w, c);
      g().drawWideLine(X(3.5f), Y(17), X(20.5f), Y(17), w, c);
      g().fillCircle(X(12), Y(20), static_cast<int>(1.6f * u), c);
      g().drawWideLine(X(3), Y(3), X(21), Y(21), w * 1.6f, bg);
      g().drawWideLine(X(3), Y(3), X(21), Y(21), w, c);
      break;
    case Icon::Chime:  // a plain bell: the beaver chimes instead of talking (Dec 15)
      g().fillArc(X(12), Y(11), static_cast<int>(7 * u), static_cast<int>(5.5f * u), 180, 360, c);
      g().drawWideLine(X(5.5f), Y(11), X(5.5f), Y(16), w, c);
      g().drawWideLine(X(18.5f), Y(11), X(18.5f), Y(16), w, c);
      g().drawWideLine(X(3.5f), Y(17), X(20.5f), Y(17), w, c);
      g().fillCircle(X(12), Y(20), static_cast<int>(1.6f * u), c);
      break;
    case Icon::List:  // three lines: what you missed
      for (int i = 0; i < 3; ++i) {
        g().fillCircle(X(4), Y(6 + 6 * i), static_cast<int>(1.4f * u), c);
        g().drawWideLine(X(8.5f), Y(6 + 6 * i), X(21), Y(6 + 6 * i), w, c);
      }
      break;
    case Icon::Gauge:  // a dial and its pointer: the limits
      g().fillArc(X(12), Y(15), static_cast<int>(10 * u), static_cast<int>(8.2f * u), 180, 360, c);
      g().drawWideLine(X(12), Y(15), X(17), Y(9.5f), w, c);
      g().fillCircle(X(12), Y(15), static_cast<int>(1.8f * u), c);
      break;
    case Icon::Home:  // a house: the beaver's own screen (Dec 15)
      g().drawWideLine(X(3), Y(11.5f), X(12), Y(3.5f), w, c);
      g().drawWideLine(X(12), Y(3.5f), X(21), Y(11.5f), w, c);
      g().drawWideLine(X(6), Y(10), X(6), Y(20), w, c);
      g().drawWideLine(X(18), Y(10), X(18), Y(20), w, c);
      g().drawWideLine(X(6), Y(20), X(18), Y(20), w, c);
      g().fillRect(X(10), Y(14), static_cast<int>(4 * u), static_cast<int>(6 * u), c);
      break;
    case Icon::VolumeLow:  // three rising bars, as many filled as the volume (Dec 15)
    case Icon::VolumeMid:
    case Icon::VolumeHigh: {
      const int lit = icon == Icon::VolumeLow ? 1 : icon == Icon::VolumeMid ? 2 : 3;
      for (int i = 0; i < 3; ++i) {
        const int bx = X(3 + 7 * i), top = Y(14 - 5 * i), width = static_cast<int>(4.5f * u), height = Y(21) - top;
        if (i < lit) g().fillRect(bx, top, width, height, c);
        else g().drawRect(bx, top, width, height, c);
      }
      break;
    }
    case Icon::Bag:  // a bag: order food
      g().drawRoundRect(X(4), Y(7), static_cast<int>(16 * u), static_cast<int>(14 * u), static_cast<int>(2.5f * u), c);
      g().drawRoundRect(X(4) + 1, Y(7) + 1, static_cast<int>(16 * u) - 2, static_cast<int>(14 * u) - 2, static_cast<int>(2 * u), c);
      g().fillArc(X(12), Y(8), static_cast<int>(4.5f * u), static_cast<int>(3 * u), 180, 360, c);
      break;
    case Icon::Check:
      g().drawWideLine(X(4), Y(12.5f), X(9.5f), Y(18), w * 1.4f, c);
      g().drawWideLine(X(9.5f), Y(18), X(20), Y(6.5f), w * 1.4f, c);
      break;
    case Icon::Cross:
      g().drawWideLine(X(6), Y(6), X(18), Y(18), w * 1.4f, c);
      g().drawWideLine(X(6), Y(18), X(18), Y(6), w * 1.4f, c);
      break;
    case Icon::Mic:  // a microphone: every button that leads to dictation carries it (Dec 4)
      g().fillRoundRect(X(8.5f), Y(2), static_cast<int>(7 * u), static_cast<int>(12.5f * u), static_cast<int>(3.5f * u), c);
      g().fillArc(X(12), Y(10.5f), static_cast<int>(7.5f * u), static_cast<int>(5.8f * u), 0, 180, c);
      g().fillRect(X(11.1f), Y(17.5f), std::max(2, static_cast<int>(1.8f * u)), static_cast<int>(3.5f * u), c);
      g().fillRoundRect(X(7.5f), Y(20.5f), static_cast<int>(9 * u), std::max(2, static_cast<int>(1.8f * u)), 1, c);
      break;
  }
}

void ds::bar(int x, int y, int w, int h, int pct, uint32_t color) {
  g().fillRoundRect(x, y, w, h, h / 2, kFill);
  const int fill = w * std::max(0, std::min(pct, 100)) / 100;
  if (fill > 0) g().fillRoundRect(x, y, std::max(fill, h), h, h / 2, color);
}

void ds::pageDots(int count, int current, int y) {
  if (count < 2) return;
  constexpr int kGap = 11;
  const int left = kW / 2 - (count - 1) * kGap / 2;
  for (int i = 0; i < count; ++i) g().fillCircle(left + i * kGap, y, 3, i == current ? kLabel : kLabel3);
}

void ds::grabber() { g().fillRoundRect(kW / 2 - 18, 4, 36, 5, 2, kLabel3); }

bool ds::logo(const char* name, int x, int y, int size, uint32_t bg) {
  const uint32_t* argb = !strcmp(name, "claude") ? kLogo_claude : !strcmp(name, "codex") ? kLogo_codex
                       : !strcmp(name, "devin") ? kLogo_devin : !strcmp(name, "openai") ? kLogo_openai : nullptr;
  if (!argb) return false;
  for (int j = 0; j < size; ++j) {  // nearest sample of the 22 x 22 artwork
    for (int i = 0; i < size; ++i) {
      const uint32_t p = argb[(j * kLogoSize / size) * kLogoSize + i * kLogoSize / size];
      const uint32_t a = p >> 24;
      if (a >= 8) g().drawPixel(x + i, y + j, mix(p & 0xFFFFFF, bg, a));
    }
  }
  return true;
}

uint32_t ds::agentColor(const String& agent) {
  if (agent.startsWith("Codex") || agent.startsWith("codex")) return 0x7D7AFF;
  if (agent.startsWith("Devin") || agent.startsWith("devin")) return 0x2EC4B6;
  return 0xD97757;  // Claude Code
}
