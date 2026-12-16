#pragma once

#include "console.h"

namespace net {
using ConnectionHandler = void (*)(bool);
// Both callbacks get verified payloads with the frame tag removed (Dec 15).
using MessageHandler = void (*)(const uint8_t*, size_t);

// pcm is valid only during the callback.
using SpeechFrameHandler = void (*)(uint32_t id, const uint8_t* pcm, size_t bytes);

void begin(ConnectionHandler connectionHandler, MessageHandler messageHandler,
           SpeechFrameHandler speechFrameHandler);
void configure(const Settings& settings);
void poll();
void reconnect();
// Why nothing can connect, for the screen (first start, Dec 4): no Wi-Fi saved, a whole round of the saved networks
// did not join (it keeps trying), or no secret saved. None: joining or looking for the Mac.
enum class Trouble : uint8_t { None, NoWifi, WifiFailed, NoSecret };
Trouble trouble();
// On a Wi-Fi network now: with no lab connection, the screen says which link is down (Dec 5 review).
bool wifiConnected();
// The saved fallback and the current route are independent. An empty name removes the fallback.
const String& remoteHost();
bool setRemote(const char* host, size_t length);
bool onLan();  // the live connection is the LAN one (Dec 15: only home changes the saved public name)
bool remoteConnected();
// Prints every network the radio can see (2.4 GHz only) to USB serial.
void scanWifi();
bool send(const char* type, const int64_t* id = nullptr, const String* total = nullptr);
extern bool cardQueue;
bool sendCardHold(bool on);
// Set by a board with "ptt_targets": true, cleared when the socket drops: only then does a
// hold name its target, so an older service (and DevinDash's relay behind it) never sees fields it rejects.
extern bool pttTargets;
bool startTurn(uint32_t turn, const char* origin, const String& card);
bool sendTurn(const char* type, uint32_t turn);
// The option you touched on a decision card: {"type":"choose","id":<card id>,"index":<option>}, plus
// "method": "pickup" | "delivery" for a past order on the reorder card (Dec 9).
bool sendChoice(const char* id, int index, const char* method = nullptr);
// Dec 15: send false too, so a tap outside Refresh opens the saved list even when stale.
bool sendFoodPage(bool tap, bool refresh = false);
// Open this session on the Mac: {"type":"open_row","key":<session key>}.
bool sendOpenRow(const char* key);
// "Say it" on a row's panel: the next hold-to-talk is for this session.
bool sendRowTarget(const char* key);
// An agent on the New task screen: the next hold-to-talk is a task for it ({"type":"task_agent","agent":"devin"}).
bool sendTaskAgent(const char* agent);
// "Hide" on a finished row's panel: the lab takes the row off the board.
bool sendClearRow(const char* key, uint32_t wait);
bool sendSuggestion(const char* key, uint32_t wait);
bool sendCard(const char* type, const char* id);  // {"type": type, "id": id}: "later" and "bring" for a put-aside card
// LAN only. Consumes or drops a complete mic frame under backpressure. False ends the turn.
bool sendPcm(const uint8_t* pcm, size_t bytes);
}
