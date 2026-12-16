#include "console.h"

#include <ArduinoJson.h>
#include <Preferences.h>
#include <algorithm>
#include <utility>

#include "net.h"
#ifdef BEAVER_DEV_CONSOLE
#include "ds.h"
#include "ui.h"
#endif

namespace {
constexpr size_t kMaxNetworks = 12;  // stored as one JSON string in NVS; 12 full-length entries stay under 2 KB
constexpr size_t kMaxLine = 512;
Preferences nvs;
bool storageReady = false;
String line;
bool discardLine = false;

bool parseBackend(const String& address, String& host, uint16_t& port) {
  const int colon = address.indexOf(':');
  if (colon < 1 || colon > 253 || colon == static_cast<int>(address.length()) - 1) {
    return false;
  }
  for (int i = 0; i < colon; ++i) {
    const char c = address[i];
    if (!(isalnum(static_cast<unsigned char>(c)) || c == '-' || c == '.')) {
      return false;
    }
  }
  uint32_t number = 0;
  for (size_t i = colon + 1; i < address.length(); ++i) {
    const char c = address[i];
    if (c < '0' || c > '9') return false;
    number = number * 10 + (c - '0');
    if (number > UINT16_MAX) return false;
  }
  if (number == 0) return false;
  host = address.substring(0, colon);
  port = number;
  return true;
}

bool parseWords(const String& command, std::vector<String>& words) {
  size_t i = 0;
  while (i < command.length()) {
    if (isspace(static_cast<unsigned char>(command[i]))) {
      ++i;
      continue;
    }
    if (words.size() == 4) return false;
    String word;
    if (command[i] == '"') {
      ++i;
      while (i < command.length() && command[i] != '"') {
        if (command[i] == '\\' && (command[i + 1] == '"' || command[i + 1] == '\\')) ++i;
        word += command[i++];
      }
      if (i == command.length()) return false;
      ++i;
      if (i < command.length() && !isspace(static_cast<unsigned char>(command[i]))) return false;
    } else {
      while (i < command.length() && !isspace(static_cast<unsigned char>(command[i]))) {
        word += command[i++];
      }
    }
    words.push_back(std::move(word));
  }
  return true;
}

bool saveNetworks(const std::vector<Network>& networks) {
  JsonDocument doc;
  auto list = doc.to<JsonArray>();
  for (const auto& network : networks) {
    auto entry = list.add<JsonObject>();
    entry["ssid"] = network.ssid;
    entry["pass"] = network.password;
  }
  String encoded;
  serializeJson(doc, encoded);
  return storageReady && !doc.overflowed() && nvs.putString("wifi", encoded) != 0;
}

bool validSecret(const String& value) {
  if (value.isEmpty() || value.length() > 256) return false;
  for (size_t i = 0; i < value.length(); ++i) {
    if (value[i] < '!' || value[i] > '~') return false;
  }
  return true;
}

bool runCommand(const String& command, Settings& settings) {
  std::vector<String> args;
  if (!parseWords(command, args)) {
    Serial.println("[bb] invalid command arguments");
    return false;
  }
  if (args.empty()) return false;

  if (args[0] == "wifi" && args.size() == 4 && args[1] == "add") {
    if (args[2].isEmpty() || args[2].length() > 32 ||
        (!args[3].isEmpty() && (args[3].length() < 8 || args[3].length() > 64))) {
      Serial.println("[bb] invalid SSID or Wi-Fi password length");
      return false;
    }
    auto networks = settings.networks;
    const auto existing = std::find_if(networks.begin(), networks.end(), [&](const Network& network) {
      return network.ssid == args[2];
    });
    const bool update = existing != networks.end();
    if (update) {
      existing->password = args[3];
    } else if (networks.size() < kMaxNetworks) {
      networks.push_back({args[2], args[3]});
    } else {
      Serial.println("[bb] Wi-Fi list full");
      return false;
    }
    if (saveNetworks(networks)) {
      settings.networks = std::move(networks);
      Serial.println(update ? "[bb] Wi-Fi network updated" : "[bb] Wi-Fi network added");
      return true;
    }
  } else if (args[0] == "wifi" && args.size() == 3 && (args[1] == "remove" || args[1] == "forget")) {
    auto networks = settings.networks;
    const auto before = networks.size();
    networks.erase(std::remove_if(networks.begin(), networks.end(),
                                  [&](const Network& network) { return network.ssid == args[2]; }),
                   networks.end());
    if (networks.size() == before) {
      Serial.println("[bb] Wi-Fi network not found");
      return false;
    }
    if (saveNetworks(networks)) {
      settings.networks = std::move(networks);
      Serial.println("[bb] Wi-Fi network removed");
      return true;
    }
  } else if (args[0] == "wifi" && args.size() == 2 && args[1] == "clear") {
    if (saveNetworks({})) {
      settings.networks.clear();
      Serial.println("[bb] Wi-Fi list cleared");
      return true;
    }
  } else if (args[0] == "backend" && args.size() == 2) {
    String host;
    uint16_t port;
    if (!parseBackend(args[1], host, port)) {
      Serial.println("[bb] expected backend <host:port>");
      return false;
    }
    if (storageReady && nvs.putString("backend", args[1])) {
      settings.host = std::move(host);
      settings.port = port;
      Serial.println("[bb] backend saved");
      return true;
    }
  } else if (args[0] == "secret" && args.size() == 2) {
    if (!validSecret(args[1])) {
      Serial.println("[bb] expected a secret of 1-256 visible ASCII characters");
      return false;
    }
    if (storageReady && nvs.putString("secret", args[1])) {
      settings.secret = args[1];
      Serial.println("[bb] secret saved");
      return true;
    }
  } else if (args[0] == "remote") {
    if (args.size() != 2 || args[1].isEmpty()) {
      Serial.println("[bb] expected remote <host> or remote off");
    } else {
      const String& host = args[1];
      if (host == "off" ? net::setRemote("", 0) : net::setRemote(host.c_str(), host.length())) {
        Serial.printf("[bb] remote %s\n", host.c_str());
      }
    }
    return false;  // net picks up the change without restarting Wi-Fi
  } else if (args.size() == 1 && args[0] == "show") {
    Serial.println("busy-beaver firmware");  // beaver_wifi_add.py checks this line before sending a password (Dec 15)
    if (settings.host.isEmpty()) {
      Serial.println("[bb] backend unset");
    } else {
      Serial.printf("[bb] backend %s:%u\n", settings.host.c_str(), settings.port);
    }
    Serial.printf("[bb] remote %s\n", net::remoteHost().isEmpty() ? "off" : net::remoteHost().c_str());
    Serial.printf("[bb] secret %s, %u Wi-Fi network(s)\n",
                  settings.secret.isEmpty() ? "unset" : "set",
                  static_cast<unsigned>(settings.networks.size()));
    return false;
  } else if (args.size() == 2 && args[0] == "wifi" && args[1] == "list") {
    for (size_t i = 0; i < settings.networks.size(); ++i) {
      Serial.printf("[bb] %u. %s\n", static_cast<unsigned>(i + 1),
                    settings.networks[i].ssid.c_str());
    }
    if (settings.networks.empty()) Serial.println("[bb] Wi-Fi list empty");
    return false;
  } else if (args.size() == 2 && args[0] == "wifi" && args[1] == "scan") {
    net::scanWifi();
    return false;
#ifdef BEAVER_DEV_CONSOLE
  // A cable must not be able to press buttons, read the screen or stage a demo in a normal build (Dec 15).
  } else if (args.size() == 3 && args[0] == "tap") {
    if (console::tap) console::tap(args[1].toInt(), args[2].toInt());
    Serial.printf("[bb] tap %ld %ld\n", args[1].toInt(), args[2].toInt());
    return false;
  } else if (args.size() == 4 && args[0] == "hold") {
    const long x = args[1].toInt(), y = args[2].toInt(), ms = args[3].toInt();
    if (console::hold && ui::kTalk.contains(x, y) && ms > 0) {
      console::hold(x, y, ms);
      Serial.printf("[bb] hold %ld %ld %ld\n", x, y, ms);
    }
    return false;
  } else if (args.size() == 2 && args[0] == "still") {
    ds::still = args[1] == "on";  // sliding lines rest at their start while screenshots are taken
    Serial.printf("[bb] still %s\n", ds::still ? "on" : "off");
    return false;
  } else if (args.size() == 2 && args[0] == "demo") {
    ui::demo = args[1] == "on";  // taps from the lab over Wi-Fi, with a ring where each lands; off again on restart
    Serial.printf("[bb] demo %s\n", ui::demo ? "on" : "off");
    return false;
  } else if (args.size() == 2 && args[0] == "mood") {
    const Mood mood = ui::beaverMood(args[1].c_str());
    if (mood == Mood::Idle && args[1] != "off") {
      Serial.println("[bb] expected mood resting|busy|perked|hungry|panic|fainted|asleep|off");
      return false;
    }
    ui::forceMood(mood);
    Serial.printf("[bb] mood %s\n", args[1].c_str());
    return false;
  } else if (args.size() == 1 && args[0] == "chomp") {
    ui::chomp();
    Serial.println("[bb] chomp");
    return false;
  } else if (args.size() == 2 && args[0] == "fed") {
    const String& lit = args[1];
    if (lit == "off") ui::forceFed(-1);
    else if (lit.length() == 1 && lit[0] >= '0' && lit[0] <= '8') ui::forceFed(lit[0] - '0');
    else {
      Serial.println("[bb] expected fed <0-8> or fed off");
      return false;
    }
    Serial.printf("[bb] fed %s\n", lit.c_str());
    return false;
  } else if (args.size() == 1 && args[0] == "fedburst") {
    ui::fedBurst();
    Serial.println("[bb] fedburst");
    return false;
  } else if (args.size() == 2 && args[0] == "dam") {
    const String& count = args[1];
    char* end = nullptr;
    const auto logs = strtoll(count.c_str(), &end, 10);
    if (count.isEmpty() || *end || logs < 0 || logs > INT32_MAX) {
      Serial.println("[bb] expected dam <nonnegative log count>");
      return false;
    }
    ui::forceDam(logs);
    Serial.printf("[bb] dam %d\n", static_cast<int>(logs));
    return false;
  } else if (args.size() >= 2 && args[0] == "lunch") {
    // lunch on | off | <the row's words>, for screenshots of the mealtime recommendation (Dec 15)
    String label = args[1] == "on" ? String("Lunch") : args[1] == "off" ? String() : args[1];
    for (size_t i = 2; i < args.size(); ++i) label += " " + args[i];
    ui::forceLunch(label);
    Serial.printf("[bb] lunch %s\n", label.isEmpty() ? "off" : label.c_str());
    return false;
  } else if (args.size() == 2 && args[0] == "bag") {
    ui::forceBag(args[1] == "off" ? String() : args[1]);
    Serial.printf("[bb] bag %s\n", args[1].c_str());
    return false;
  } else if (args.size() == 2 && args[0] == "suggest") {
    const String& text = args[1];
    if (!ui::validSuggestion(text.c_str(), text.length())) {
      Serial.println("[bb] expected suggest \"<1-60 printable ASCII characters>\" or suggest off");
      return false;
    }
    ui::forceSuggestion(text == "off" ? String() : text);
    Serial.printf("[bb] suggest %s\n", text == "off" ? "off" : "on");
    return false;
  } else if (args.size() == 1 && args[0] == "shot") {
    ui::shot();  // the screen as it is, for the lab's test page and the post
    return false;
#endif
  } else if (args.size() == 1 && args[0] == "reboot") {
    Serial.println("[bb] rebooting");
    Serial.flush();
    ESP.restart();
    return false;
  } else {
    Serial.println("[bb] commands: wifi add, wifi remove, wifi forget, wifi list, wifi scan, wifi clear, "
                   "backend, secret, remote <host>|off, show, reboot, help"
#ifdef BEAVER_DEV_CONSOLE
                   ", tap, hold, still, shot, demo, mood, chomp, fed, fedburst, dam, lunch, bag, suggest"
#endif
    );
    return false;
  }
  Serial.println("[bb] NVS write failed");
  return false;
}
}  // namespace

void console::load(Settings& settings) {
  storageReady = nvs.begin("busy-beaver");
  if (!storageReady) {
    Serial.println("[bb] could not open NVS");
    return;
  }

  JsonDocument doc;
  if (!deserializeJson(doc, nvs.getString("wifi", "[]"))) {
    for (auto entry : doc.as<JsonArrayConst>()) {
      const char* ssid = entry["ssid"] | "";
      if (*ssid && settings.networks.size() < kMaxNetworks) {
        settings.networks.push_back({ssid, entry["pass"] | ""});
      }
    }
  }
  parseBackend(nvs.getString("backend", ""), settings.host, settings.port);
  const String secret = nvs.getString("secret", "");
  if (validSecret(secret)) settings.secret = secret;
}

#ifdef BEAVER_DEV_CONSOLE
void (*console::tap)(int x, int y) = nullptr;
void (*console::hold)(int x, int y, uint32_t ms) = nullptr;
#endif

bool console::poll(Settings& settings) {
  bool changed = false;
  for (size_t i = 0; i < kMaxLine && Serial.available(); ++i) {
    const char c = Serial.read();
    if (c == '\r' || c == '\n') {
      if (discardLine) {
        Serial.println("[bb] command discarded");
      } else if (!line.isEmpty()) {
        changed = runCommand(line, settings) || changed;
      }
      line = "";
      discardLine = false;
#ifdef BEAVER_DEV_CONSOLE
      if (ui::previewPending()) break;  // paint before a "shot" in the same USB write (Dec 15)
#endif
    } else if (!discardLine) {
      if (c == '\b' || c == 127) {
        if (!line.isEmpty()) line.remove(line.length() - 1);
      } else if (line.length() == kMaxLine || c == '\0') discardLine = true;
      else line += c;
    }
  }
  return changed;
}
