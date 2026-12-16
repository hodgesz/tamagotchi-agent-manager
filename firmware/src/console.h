#pragma once

#include <Arduino.h>
#include <vector>

struct Network {
  String ssid;
  String password;
};

struct Settings {
  std::vector<Network> networks;
  String host;
  uint16_t port = 0;
  String secret;
};

namespace console {
void load(Settings& settings);
bool poll(Settings& settings);
#ifdef BEAVER_DEV_CONSOLE
// "tap X Y": a touch at that point, as a finger would, so the lab can show screens that only a touch opens (the talk
// screen, a chat's panel) for its screenshots. main sets it.
extern void (*tap)(int x, int y);
extern void (*hold)(int x, int y, uint32_t ms);
#endif
}
