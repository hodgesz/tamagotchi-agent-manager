#include <lgfx/v1/touch/Touch_FT5x06.hpp>
#include <ArduinoJson.h>
#include <M5Unified.h>
#include <algorithm>
#include <array>
#include <memory>
#include <new>
#include <optional>
#include <utility>

#include <esp_task_wdt.h>

#include "audio.h"
#include "console.h"
#include "idle_ui.h"
#include "net.h"
#include "ui.h"

namespace {
constexpr uint32_t kTapMs = 300;
// The idle carousel: a touch waits this long to tell a swipe from a tap or a hold-to-talk.
constexpr uint32_t kSwipeWaitMs = 250;  // a finger that stays still this long is a hold-to-talk
constexpr int kSwipePx = 40;
constexpr int kStillPx = 30;  // a resting finger drifts: this much still counts as a hold-to-talk after 250 ms
constexpr uint32_t kTalkAnywayMs = 600;
constexpr uint32_t kRowHoldMs = 600;  // on a row a touch is a tap (its panel) unless held this long (talk)  // a finger still down this long that has not swiped is talking
constexpr uint32_t kNotSentMs = 3500;  // how long "Not sent" stays when a card closed during your countdown
uint32_t notSentAt = 0;
bool notSentFood = false;  // that card was DevinDash's options: the notice says so, not "answer it on your Mac"
// (The new-card touch guard, ui::kNewCardMs, lives with ui::Choice::settling: drawChoice dims its buttons meanwhile.)
// The relay lets Order through for 60 s after the total was heard (its speak_done, order.py), then asks to hear
// it again. The beaver counts from when it sent speak_done, before the relay starts counting, and takes Order away
// once its undo time could end past that, with a margin for the trip (Dec 4: a boundary Order failed silently).
constexpr uint32_t kOrderWindowMs = 60000;
constexpr uint32_t kOrderMarginMs = 2000;
constexpr uint32_t kIdleHomeMs = 60000;  // back to the home view, and Night may show, after a minute without touch
constexpr uint32_t kFrameMs = 250;  // animation pace (spinners); any change redraws at once
// While a long chat name scrolls. 80 ms kept the loop painting most of the time (1,150 loops per 5 s instead of 3,400),
// and the Dec 3 watchdog reset caught the loop inside a sprite fill in PSRAM: draw less often.
constexpr uint32_t kSlideFrameMs = 150;
constexpr uint32_t kHoldFrameMs = 50;  // show the Order fill as the finger holds (Dec 15)
constexpr uint32_t kMaxConfirmPollGapMs = 100;
// While Order's undo time runs, a stall this long could hide a whole tap: the order waits for a new hold instead
// (Sol, Dec 15). Ordinary loop gaps stay under it (show reports a worst gap near 250 ms).
constexpr uint32_t kMaxUndoPollGapMs = 300;
constexpr size_t kMaxSpeechBytes = 30 * 16000 * sizeof(int16_t);
constexpr size_t kMaxSpeeches = 32;
constexpr uint32_t kStreamTimeoutMs = 10000;
constexpr uint32_t kReplayRetryMs = 5000;

struct State {
  Mood mood = Mood::Idle;
  String caption;
  ui::Cart cart;
  bool dryRun = false;
};

struct Speech {
  uint32_t id;
  String text;
  bool relay, alert;
  bool started = false;
  bool ended = false;
  bool endQueued = false;
  bool cancelled = false;
  size_t receivedBytes = 0;
  uint32_t lastFrameAt = millis();
  audio::PcmChunk* first = nullptr;
  audio::PcmChunk* last = nullptr;
  size_t pendingSamples = 0;

  ~Speech() {
    while (first) {
      auto* next = first->next;
      audio::freeChunk(first);
      first = next;
    }
  }
};

struct Presentation {
  uint32_t id;
  uint32_t cartRevision;
  bool heard = false;
  uint32_t heardAt = 0;  // when this beaver sent its speak_done (the relay's 60 s to Order start a little later)
};

// Pending: a touch on the idle carousel, not yet a swipe, a tap or a hold. Spent: it swiped (or could not start a
// turn) and does nothing more until release. Page: it started on a card's paged text: it turns the page on release.
enum class Target { None, Voice, TapOnly, Hold, Replay, Cancel, Pending, Spent, Choose, Page };

struct Gesture {
  Target target = Target::None;
  uint32_t downAt = 0;
  uint8_t finger = 0;
  std::optional<uint32_t> presentation;
  int16_t downX = 0, downY = 0;
  int16_t lastX = 0, lastY = 0;
  int8_t row = -1;  // the board row a carousel touch started on: a quick tap opens its panel
  bool menu = false;  // the list header or the old board's beaver opens the control center
  bool refresh = false;  // Dec 15: a Refresh button that appeared under a finger never spends a message
  ui::FaceTarget face = ui::FaceTarget::None;  // the target on the big face when the finger landed
  bool faceMoved = false;  // a drag back to the starting point still isn't a tap (Dec 15)
  bool reply = false;   // it started on Reply in a chat's sheet: held, it talks to that chat  // the last point seen: a fast flick may lift before hold() saw it move
  bool wake = false;  // it landed on Night: a tap only wakes the carousel
  String pageCard;         // Page: the card whose text it started on; a card that replaced it gets no page turn
  bool talkTap = false;    // it started on a card's talk button (Other, Reply, Redo): a quick tap opens the talk screen
  String talkRowKey;       // it started on a chat panel's Hold to reply: a quick tap opens the talk screen for that chat
  String rowKey;           // the chat row it started on, by key: the rows can move under the finger (Codex, Dec 4)
  bool board = false;      // it started on the main board's page: its empty spots never listen (Dec 5 design)
  bool newTask = false;    // it started on the main screen's New task button: a tap opens the New task screen
  String taskAgent;        // it started on an agent of the New task screen: a quick tap opens that agent's talk screen
  bool forTask = false;    // it records a task for the agent chosen on the New task screen
};

Settings settings;
State state;
ui::Choice choice;        // a decision card ("choice" messages): drawn over everything until the lab closes it
// The agent's question put aside with Later (Dec 5 review), on this beaver only: the lab still has it open. A tap on its
// chat's row brings it back; the lab closing it (no card, or another question) forgets it.
ui::Choice laterCard;
ui::Board board;           // the lab's session rows ("board" messages)
const ui::Board kNoBoard;  // before the first state: no rows, the caption shows instead

// Each counter keeps one retry, so a busy speaker can't lose one kind to the other.
struct ChimeCounter {
  std::optional<uint32_t> seen, pendingAt;

  void update(JsonVariantConst count, bool enabled, uint32_t now) {
    if (!enabled) pendingAt.reset();
    if (!count.is<uint32_t>()) return;
    const uint32_t value = count.as<uint32_t>();
    if (enabled && seen && value > *seen) pendingAt = now;
    seen = value;  // Also advance while muted, so unmuting never replays an event.
  }

  void service(uint32_t now, bool needsYou) {
    if (!pendingAt) return;
    // An asleep beaver is silent (quiet hours, the Mac locked): a chime still waiting for the speaker is dropped (Sol, Dec 15).
    if (board.muted || board.beaver.mood == Mood::Asleep || now - *pendingAt > 30000 || audio::playMarimba(needsYou))
      pendingAt.reset();
  }
};
ChimeCounter doneChime, needsYouChime;
std::optional<uint32_t> largestWait;  // across all rows seen on this connection, even after they leave the board
bool socketUp = false;
bool everConnected = false;
bool haveState = false;
bool localThinking = false;
bool screenCurrent = false;
bool redraw = true;
uint32_t lastFrame = 0;
// The front owns the speaker. Other IDs can receive PCM and end independently.
std::array<std::unique_ptr<Speech>, kMaxSpeeches> speeches;
size_t speechCount = 0;
// Keep cancellations for this socket's lifetime, including IDs without a header.
// Start a new session if full, so eviction can never resurrect cancelled speech.
std::array<uint32_t, 128> cancelledIds;
size_t cancelledCount = 0;
bool reconnectPending = false;
bool cancelTurnPending = false;
bool recoveryTapPending = false;
// The lab's goto put the DevinDash page on screen: food_page goes out from the loop, never from inside the socket's own
// callback (a failed send aborts the connection there, under the frame being read).
bool foodPagePending = false;
bool audible = false;
uint32_t turn = 0;
String transcript;

uint32_t cartRevision = 0;
std::optional<Presentation> presentation;
std::optional<uint32_t> shownId;
bool cartNeedsReplay = false;
uint8_t replayAttempts = 0;
uint32_t replaySentAt = 0;
bool submitted = false;
bool cancelSent = false;
Gesture gesture;
bool hadTouch = false;
uint32_t lastTouchPoll = 0;

// The idle carousel (board.idle): which view is on screen, and what the last paint showed.
idle::Board idleBoard;
idle::View idleView = idle::View::Today;
int pageChosen = -1;
ui::Countdown cartTimer;   // Order (0) or Cancel (1) on the cart, counting down before it acts
ui::Countdown panelTimer;  // Open on Mac (1), Hide (2) or Send (kSuggestion) on a row's panel
String panelKey;           // the chat that countdown is for: rows can move or go away during it
uint32_t panelWait = 0;    // ... and which state of it the panel showed: a newer "needs you" is never hidden
// The panel as it was last painted (Sol, Dec 10): a board can re-sort or change the rows between a paint and a touch,
// so a touch acts on the chat and the state you saw, never on whatever row now sits at the same index.
String panelShownKey;
uint32_t panelShownWait = 0;
bool panelShownHideable = false;
String panelShownSuggestion;
#ifdef BEAVER_DEV_CONSOLE
bool previewShown = false;  // a screenshot reply can demonstrate the timer, never send the Mac's real words
#else
constexpr bool previewShown = false;
#endif
std::optional<uint32_t> cartFor;  // the cart presentation the Order touch was for
String talkRow;  // a quick tap on a chat's Hold to reply: the talk screen for that chat (its key) until a touch
int8_t rowOpen = -1;       // the row whose panel is open on the board (a quick tap on it), -1 for none
String rowOpenKey;         // that row's chat: the list re-sorts as agents change state, the panel stays on its chat
int8_t panelPressed = -1;  // the panel button under your finger
uint32_t rowOpenedAt = 0;
constexpr uint32_t kPanelMs = 20000;  // a panel nobody touches closes by itself  // the page you swiped to (0 = the board); -1 follows the moment
// New task (Dec 5 design): the screen the main screen's button opens (who should do it), and after a quick tap on an
// agent, that agent's talk screen (its id) until a touch. It closes like a chat's panel, and when a card comes.
bool taskPick = false;
String taskTalk;
int8_t taskPressed = -1;  // the agent button under your finger
uint32_t taskPickedAt = 0;
const char* const kTaskExample = "\"Investigate why signup emails bounce\"";
uint32_t lastTouchAt = 0;
bool touchedOnce = false;
bool carouselShown = false;
bool nightShown = false;

bool ready() {
  return socketUp && haveState && !reconnectPending;
}

bool inConfirm() {
  return ready() && state.mood == Mood::Confirm;
}

// DevinDash works on your food (the lab sent "food" facts and hid the board): its working screen owns the display.
// Not while you hold to talk or wait for what you said to be written down.
bool foodWorking() {
  // DevinDash has the screen and is not showing a cart or a result: its working screen, or its last words with Close
  // (Dec 4: an idle or error state left a black screen with no way out, and a black screen before the first state).
  const bool own = state.mood == Mood::Thinking || state.mood == Mood::Idle || state.mood == Mood::Error;
  return ready() && board.food && !board.show && !localThinking && own && gesture.target != Target::Voice;
}

// What DevinDash said when it is not working: shown with Close on its screen (empty: the working screen).
String foodMessage() { return state.mood == Mood::Thinking ? String() : state.caption; }

// The food screen's touch guard (Dec 9), like a new card's: for kNewCardMs after it first draws, or after its button
// changes meaning (Cancel, Close), touches do nothing and the button is dim. Sahar's accidental Cancel: the working
// screen came up about a second after his tap on a past order, and his next tap landed on Cancel.
String foodShown;  // the screen the last frame drew: its phase, and whether DevinDash's words were up ("": another screen)
uint32_t foodShownAt = 0;
String foodScreen() { return board.foodPhase + (foodMessage().isEmpty() ? "" : "+said"); }
bool foodSettling(uint32_t now) { return foodShown != foodScreen() || now - foodShownAt < ui::kNewCardMs; }

void clearGesture() {
  if (gesture.target == Target::Voice) cancelTurnPending = true;
  if (gesture.target != Target::None) redraw = true;
  gesture = {};
}

bool currentPresentation() {
  return inConfirm() && presentation && presentation->cartRevision == cartRevision;
}

// Leave room for the rest of the hold as well as the undo time inside the relay's 60 s (Dec 15).
bool orderInTime(uint32_t now) {
  const uint32_t held = gesture.target == Target::Hold ? std::min(now - gesture.downAt, ui::kConfirmMs) : 0;
  return presentation && presentation->heard &&
         now - presentation->heardAt < kOrderWindowMs - kOrderMarginMs - ui::kHighRiskMs - (ui::kConfirmMs - held);
}

// Heard, but too late to Order now: the cart offers to read the total again, which gives a fresh 60 s.
bool orderLapsed(uint32_t now) {
  return currentPresentation() && presentation->heard && !submitted && !orderInTime(now);
}

void disarmPresentation() {
  if (presentation) presentation->heard = false;
  shownId.reset();
  if (cartTimer.index == 0) cartTimer.cancel();
  cartFor.reset();
  if (gesture.target == Target::Hold || gesture.target == Target::Replay) clearGesture();
}

void resetPresentation() {
  disarmPresentation();
  presentation.reset();
  cartNeedsReplay = false;
}

Speech* findSpeech(uint32_t id) {
  for (size_t i = 0; i < speechCount; ++i) {
    if (speeches[i]->id == id) return speeches[i].get();
  }
  return nullptr;
}

bool cancelledId(uint32_t id) {
  const auto end = cancelledIds.begin() + cancelledCount;
  return std::find(cancelledIds.begin(), end, id) != end;
}

void cancelSpeech(uint32_t id, bool replay = false) {
  if (auto* speech = findSpeech(id)) speech->cancelled = true;
  if (!cancelledId(id)) {
    if (cancelledCount == cancelledIds.size()) reconnectPending = true;
    else cancelledIds[cancelledCount++] = id;
  }
  if (presentation && presentation->id == id) {
    disarmPresentation();
    cartNeedsReplay = replay;
  }
}

void failSpeech(uint32_t id, const char* reason) {
  Serial.printf("[bb] dropping speech %lu (%s)\n", static_cast<unsigned long>(id), reason);
  cancelSpeech(id, true);
}

void cancelQueuedSpeech(bool relayOnly = false) {
  for (size_t i = 0; i < speechCount; ++i) {
    if (!relayOnly || speeches[i]->relay) cancelSpeech(speeches[i]->id);
  }
}

// Only the main loop retires a speaker task or releases a speech's queued PCM.
void removeSpeech(size_t i) {
  if (speeches[i]->started) {
    audio::stopPlayback();
    audible = false;
    redraw = true;
  }
  std::move(speeches.begin() + i + 1, speeches.begin() + speechCount, speeches.begin() + i);
  speeches[--speechCount].reset();
}

bool canReplayCart() {
  return inConfirm() && !submitted && !cancelSent &&
         (cartNeedsReplay || (currentPresentation() && !presentation->heard &&
                              !findSpeech(presentation->id)) ||
          (orderLapsed(millis()) && !cartTimer.running()));  // "Tap to hear the total again"
}

bool expired(const Speech& speech, uint32_t now) {
  return !speech.ended && now - speech.lastFrameAt >= kStreamTimeoutMs;
}

void onSpeechFrame(uint32_t id, const uint8_t* data, size_t bytes) {
  auto* speech = findSpeech(id);
  if (!speech || speech->cancelled || speech->ended || reconnectPending) return;
  const auto now = millis();
  if (expired(*speech, now)) {
    failSpeech(id, "stream timed out");
    return;
  }
  if (!bytes || bytes % sizeof(int16_t) || bytes > kMaxSpeechBytes - speech->receivedBytes) {
    failSpeech(id, "PCM length or 30 s limit");
    return;
  }
  auto* chunk = audio::allocateChunk(bytes);
  if (!chunk) {
    failSpeech(id, "PCM queue limit or allocation failure");
    return;
  }
  memcpy(chunk->data, data, bytes);
  if (speech->last) speech->last->next = chunk;
  else speech->first = chunk;
  speech->last = chunk;
  speech->receivedBytes += bytes;
  speech->pendingSamples += chunk->samples;
  speech->lastFrameAt = now;
}

void onConnection(bool connected) {
  // net delivers session changes after its WebSocket callback has returned.
  socketUp = connected;
  doneChime = needsYouChime = {};  // First counts on each connection are a baseline, never a sound.
  ui::updateBeaver(board.beaver, {});
  board.beaver = {};
  largestWait.reset();  // the first visible board only establishes a baseline
  haveState = false;
  localThinking = false;
  screenCurrent = false;
  resetPresentation();
  replayAttempts = 0;
  cancelSent = false;
  clearGesture();
  cancelTurnPending = false;
  recoveryTapPending = false;
  foodPagePending = false;
  reconnectPending = false;
  cancelledCount = 0;
  choice = {};  // a card closed while we were away must not stay up: the lab resends a live one after hello
  laterCard = {};  // the one put aside too: a live one comes back on screen with that resend
  rowOpen = -1;
  taskPick = false;
  taskTalk = "";
  panelTimer.cancel();
  cartTimer.cancel();
  audio::discardRecording();
  audio::stopPlayback();
  while (speechCount) speeches[--speechCount].reset();
  audible = false;
  redraw = true;
  transcript = "";
  idleBoard.active = false;  // until this connection's board says otherwise (its Night timer counts from receipt)
  ui::activity(millis());
}

bool decodeMood(JsonString name, Mood& mood) {
  constexpr struct {
    const char* name;
    Mood mood;
  } moods[] = {
      {"asleep", Mood::Asleep},     {"idle", Mood::Idle},       {"listening", Mood::Listening},
      {"thinking", Mood::Thinking}, {"speaking", Mood::Speaking}, {"confirm", Mood::Confirm},
      {"ordered", Mood::Ordered},   {"tracking", Mood::Tracking}, {"error", Mood::Error},
      {"no_backend", Mood::NoBackend},
  };
  for (const auto& entry : moods) {
    if (name == JsonString(entry.name)) {
      mood = entry.mood;
      return true;
    }
  }
  return false;
}

bool nullableString(JsonVariantConst value) {
  return !value.isUnbound() && (value.isNull() || value.is<const char*>());
}

bool validTotal(JsonVariantConst value) {
  if (!nullableString(value)) return false;
  if (value.isNull()) return true;
  const JsonString total = value.as<JsonString>();
  const char* text = total.c_str();
  if (total.size() < 5 || text[0] != '$' || text[total.size() - 3] != '.') return false;
  const auto digit = [](char c) { return c >= '0' && c <= '9'; };
  const char* dot = text + total.size() - 3;
  return std::all_of(text + 1, dot, digit) && digit(dot[1]) && digit(dot[2]);
}

bool copyStateString(JsonVariantConst value, String& dest) {
  const auto text = value.as<JsonString>();
  dest = text.isNull() ? "" : text.c_str();
  return dest.length() == text.size();
}

bool decodeState(JsonObjectConst doc, State& next) {
  const auto items = doc["items"].as<JsonArrayConst>();
  const auto count = doc["items_count"];
  const int32_t itemCount = count.as<int32_t>();
  if (!decodeMood(doc["mood"].as<JsonString>(), next.mood) ||
      !doc["caption"].is<const char*>() || !doc["dry_run"].is<bool>() ||
      !count.is<int32_t>() || itemCount < 0 || itemCount > 99 ||
      !validTotal(doc["total"]) || !nullableString(doc["store"]) || !nullableString(doc["eta"]) ||
      !(doc["address"].isUnbound() || nullableString(doc["address"])) ||  // lab launcher: where the cart goes
      !(doc["reorder_of"].isUnbound() || nullableString(doc["reorder_of"])) ||  // lab launcher: a checked reorder
      !(doc["reorder_ref"].isUnbound() || nullableString(doc["reorder_ref"])) ||
      items.isNull() || items.size() > next.cart.items.size()) return false;

  size_t itemIndex = 0;
  for (JsonVariantConst item : items) {
    if (!item.is<const char*>() || !copyStateString(item, next.cart.items[itemIndex++])) return false;
  }
  size_t reorderIndex = 0;  // the reorder's items with their customizations; anything odd is simply not shown
  for (JsonVariantConst item : doc["reorder_items"].as<JsonArrayConst>()) {
    if (reorderIndex < next.cart.reorderItems.size() && item.is<const char*>()) next.cart.reorderItems[reorderIndex++] = item.as<String>();
  }
  // How the checked reorder comes (lab launcher, Dec 9). Anything odd reads as none: that only hides Order.
  const JsonString method = doc["fulfillment"].as<JsonString>();
  next.cart.fulfillment = method == "pickup" || method == "delivery" ? method.c_str() : "";
  next.cart.pickupFrom = doc["pickup_from"].is<const char*>() ? doc["pickup_from"].as<String>() : String();
  next.dryRun = doc["dry_run"].as<bool>();
  next.cart.itemCount = itemCount;
  return copyStateString(doc["caption"], next.caption) && copyStateString(doc["total"], next.cart.total) &&
         copyStateString(doc["store"], next.cart.store) && copyStateString(doc["eta"], next.cart.eta) &&
         copyStateString(doc["address"], next.cart.address) && copyStateString(doc["reorder_of"], next.cart.reorderOf) &&
         copyStateString(doc["reorder_ref"], next.cart.reorderRef);
}

ui::RowState rowState(JsonVariantConst value) {
  const JsonString name = value.as<JsonString>();
  if (name == "waiting") return ui::RowState::Waiting;
  if (name == "finished") return ui::RowState::Finished;
  if (name == "error") return ui::RowState::Error;
  return ui::RowState::Working;
}

uint32_t beepPendingAt = 0;  // a cache beep that found the speaker busy (speech, the mic): it plays once it is free
bool beepPendingTwice = false;

void serviceBeep(uint32_t now) {
  if (!beepPendingAt) return;
  if (board.muted || now - beepPendingAt > 30000) beepPendingAt = 0;  // Mute, or too late to mean anything
  else if (audio::playBeep(beepPendingTwice)) beepPendingAt = 0;
}

String readSuggestion(JsonVariantConst frame) {
  const JsonString text = frame["suggestion"].as<JsonString>();
  if (!text || !frame["wait"].is<uint32_t>() || !frame["key"].as<JsonString>().size() ||
      !ui::validSuggestion(text.c_str(), text.size())) return {};
  return String(text.c_str(), text.size());
}

// Wait numbers advance across all sessions and states. Compare every row with the previous
// maximum, so a higher-numbered working row on this same board cannot mask a new request.
bool newWait(const ui::Board& next) {
  uint32_t highest = largestWait.value_or(0);
  bool fresh = false;
  for (int i = 0; i < next.rowCount; ++i) {
    const auto& row = next.rows[i];
    if (row.state == ui::RowState::Waiting && largestWait && row.wait > *largestWait) fresh = true;
    highest = std::max(highest, row.wait);
  }
  largestWait = highest;
  return fresh;
}

// The lab's board is a picture of the sessions, never a command: a malformed one is simply not shown.
void decodeBoard(JsonObjectConst doc) {
  // Older services omit this field. Only an explicit empty string clears a saved host.
  if (doc["remote"].is<const char*>()) {
    const auto host = doc["remote"].as<JsonString>();
    if (net::onLan()) net::setRemote(host.c_str(), host.size());  // learned at home only (security review, Dec 15)
  }
  ui::Board next;
  next.show = doc["show"] == true;
  const JsonObjectConst beaver = doc["beaver"].as<JsonObjectConst>();
  if (!beaver.isNull()) {
    next.beaver.mood = ui::beaverMood(beaver["mood"] | "");
    next.beaver.chomp = beaver["chomp"] | 0u;
    const JsonObjectConst fed = beaver["fed"].as<JsonObjectConst>();
    next.beaver.fed.of = fed["of"].as<uint8_t>();
    if (next.beaver.fed.of) {
      next.beaver.fed.lit = std::clamp(fed["lit"] | 0, 0, int(next.beaver.fed.of));
      next.beaver.fed.step = fed["step"] | "";
    }
    if (beaver["fed_burst"].is<uint32_t>()) next.beaver.fedBurst = beaver["fed_burst"].as<uint32_t>();
    next.beaver.dam = std::max(0, beaver["dam"] | 0);
    next.beaver.line = beaver["line"] | "";
    // The service names the meal and your usual at mealtimes (Dec 15); an older one sends true: "Lunch".
    next.beaver.lunch = beaver["lunch"].is<const char*>() ? String(beaver["lunch"].as<const char*>())
                        : beaver["lunch"] == true ? String("Lunch") : String();
    next.beaver.bagEta = beaver["bag"]["eta"] | "";
  }
  ui::updateBeaver(board.beaver, next.beaver);
  if (next.show) {
    next.focus = doc["focus"] == true;
    ui::setOrdersTest(doc["orders_test"] == true);
    ui::setCacheWarn(doc["cache_warn"] | 600u);
    next.muted = doc["muted"] == true || doc["sound"] == "silent";
    next.talkMode = doc["sound"] == "talk";
    next.chimeMode = doc["sound"] == "chime";
    audio::setVolume(doc["volume"] | "high");
    const bool chimesEnabled = next.chimeMode && !next.muted;
    const uint32_t now = millis();
    doneChime.update(doc["chime"], chimesEnabled, now);
    needsYouChime.update(doc["chime2"], chimesEnabled, now);
    if (next.muted || next.beaver.mood == Mood::Asleep) audio::stopMarimba();
    next.headline = doc["headline"] | "";
    next.today = doc["today"] | "";
    next.footer = doc["footer"] | "";
    for (JsonVariantConst row : doc["rows"].as<JsonArrayConst>()) {
      if (next.rowCount == next.rows.size()) break;
      ui::BoardRow& out = next.rows[next.rowCount++];
      out.title = row["title"] | "";
      out.where = row["where"] | "";
      out.detail = row["detail"] | "";
      out.key = row["key"] | "";
      out.agent = row["agent"] | "";  // "Claude Code", "Codex", "Devin": the row's logo on the main list
      out.tag = row["tag"] | "";
      out.state = rowState(row["state"]);
      out.age = row["age"] | 0u;
      out.cache = row["cache"] | 0u;
      out.wait = row["wait"] | 0u;
      out.suggestion = readSuggestion(row);
    }
    // The cache beep (backend/cache_watch.py): the lab counts up, and a new count is one soft beep. The first board
    // after a start only notes the count, so a restart never beeps. Mute is total silence.
    // beep2 (five minutes of cache left) is two beeps; the first board after a start only notes both counts.
    static bool beepKnown = false;
    static uint32_t beepSeen = 0, beep2Seen = 0;
    if (!doc["beep"].isNull()) {
      const uint32_t beepNow = doc["beep"] | 0u, beep2Now = doc["beep2"] | 0u;
      const bool twice = beep2Now > beep2Seen, once = beepNow > beepSeen;
      if (beepKnown && (once || twice) && !next.muted && !audio::playBeep(twice)) {
        beepPendingAt = millis();
        beepPendingTwice = twice;
      }
      beepSeen = beepNow;
      beep2Seen = beep2Now;
      beepKnown = true;
    }
    for (JsonVariantConst group : doc["usage"].as<JsonArrayConst>()) {
      if (next.usageCount == next.usage.size()) break;
      ui::UsageGroup& out = next.usage[next.usageCount++];
      out.logo = group["logo"] | "";
      out.stale = group["stale"] == true;
      for (JsonVariantConst item : group["items"].as<JsonArrayConst>()) {
        if (out.count == out.items.size()) break;
        const JsonString tone = item["tone"].as<JsonString>();
        out.items[out.count].tone = tone == "good" ? ui::Tone::Good : tone == "ahead" ? ui::Tone::Ahead
                                    : tone == "over" ? ui::Tone::Over : tone == "dim" ? ui::Tone::Dim
                                    : ui::Tone::Normal;
        out.items[out.count].label = item["label"] | "";
        out.items[out.count].value = item["value"] | "";
        out.items[out.count++].pct = static_cast<uint8_t>(std::min<int>(item["pct"] | 0, 100));
      }
    }
    for (JsonVariantConst agent : doc["tasks"].as<JsonArrayConst>()) {  // the New task button's agents, if any
      const String id = agent.is<const char*>() ? agent.as<String>() : String();
      if (next.taskCount < next.tasks.size() && (id == "claude" || id == "codex" || id == "devin")) {
        next.tasks[next.taskCount++] = id;
      }
    }
    JsonObjectConst card = doc["card"].as<JsonObjectConst>();
    if (!card.isNull()) {
      next.card = true;
      next.cardAgent = card["agent"] | "";
      next.cardTitle = card["title"] | "";
      next.cardStatus = card["status"] | "";
      next.cardState = rowState(card["state"]);
    }
  }
  next.receivedAt = millis();
  if (next.show && newWait(next) && next.beaver.mood != Mood::Idle) {
    pageChosen = -1;  // return from a swipe page even if another session was already waiting
    ui::showList();
  }
  idle::decode(doc["idle"], idleBoard);  // straight into the global: no second copy of it on the stack
  idleBoard.receivedAt = next.receivedAt;
  board = std::move(next);
  if (doc["show"].is<bool>()) everConnected = true;  // a real board, even one hidden by DevinDash (Dec 15)
}

void rejectState() {
  Serial.println("[bb] invalid WebSocket state");
  haveState = false;
  localThinking = false;
  screenCurrent = false;
  resetPresentation();
  clearGesture();
  cancelQueuedSpeech();
  transcript = "";
  recoveryTapPending = true;
}

void onMessage(const uint8_t* payload, size_t length) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, length) || !doc["type"].is<const char*>()) {
    rejectState();
    return;
  }

  const JsonString type = doc["type"].as<JsonString>();
  if (type == "state") {
    State next;
    if (!decodeState(doc.as<JsonObjectConst>(), next)) {
      rejectState();
      return;
    }
    // A new method or place is a new cart (Dec 9): what you heard and the Order you armed were for the old one.
    const bool cartChanged = next.cart.itemCount != state.cart.itemCount ||
                             next.cart.total != state.cart.total ||
                             next.cart.store != state.cart.store || next.cart.items != state.cart.items ||
                             next.cart.reorderOf != state.cart.reorderOf || next.cart.reorderRef != state.cart.reorderRef ||
                             next.cart.reorderItems != state.cart.reorderItems ||
                             next.cart.fulfillment != state.cart.fulfillment ||
                             next.cart.pickupFrom != state.cart.pickupFrom || next.cart.address != state.cart.address;
    const bool etaChanged = next.cart.eta != state.cart.eta;
    const bool cartCleared = (cartChanged || etaChanged) &&
                             next.cart.itemCount == 0 && next.cart.total.isEmpty() &&
                             next.cart.store.isEmpty() && next.cart.eta.isEmpty() &&
                             next.cart.items == ui::Cart{}.items;
    const bool resultEnded = state.mood == Mood::Ordered && next.mood != Mood::Ordered;
    const bool resetScreen = next.mood != state.mood &&
                             (next.mood == Mood::Error ||
                              (next.mood == Mood::Idle && next.caption.isEmpty()));
    if (haveState && (cartCleared || resultEnded || resetScreen)) {
      cancelQueuedSpeech(true);
    }

    if (cartChanged || next.mood != Mood::Confirm) {
      submitted = false;
      cancelSent = false;
      replayAttempts = 0;
    }
    if (cartChanged || etaChanged || next.mood != Mood::Confirm) {
      ++cartRevision;
      if (presentation) cancelSpeech(presentation->id);
      resetPresentation();
      if (gesture.target == Target::Cancel) clearGesture();
    }
    // A reconnect can replay a legacy header before hello switches to streaming.
    if (!haveState && next.mood == Mood::Confirm && next.cart.itemCount > 0 &&
        !next.cart.total.isEmpty()) cartNeedsReplay = true;
    // A voice gesture owns its recording until release, even across a cart revision.
    state = std::move(next);
    haveState = true;
    everConnected = true;
    localThinking = false;
    screenCurrent = false;
    if (state.mood != Mood::Thinking) transcript = "";
  } else if (type == "board") {
    decodeBoard(doc.as<JsonObjectConst>());
  } else if (type == "food") {
    // The lab while DevinDash has the screen: the working screen's facts. A board with show=true ends it.
    board.food = true;
    board.foodAsked = doc["asked"] | "";
    board.foodStep = doc["step"] | "";
    board.foodPhase = doc["phase"] | "working";
    board.foodElapsed = doc["elapsed"] | 0u;
    board.foodAt = millis();
    redraw = true;
  } else if (type == "goto" && doc["view"].is<const char*>()) {
    // The control center's Limits or Order food: that swipe page, as if you had swiped to it. Home (Dec 15): the
    // beaver's own screen, from any page and from the list.
    const String view = doc["view"].as<String>();
    if (view == "home") {
      pageChosen = -1;
      ui::showFace();
    }
    for (int i = 0; i < idleBoard.count; ++i) {
      const idle::View v = idleBoard.order[i];
      if ((view == "limits" && v == idle::View::Limits) || (view == "hungry" && v == idle::View::Hungry)) {
        pageChosen = i + 1;
        idle::limitsFirst = 0;
        lastTouchAt = millis();
        touchedOnce = true;  // the page holds like a swipe's, even before the first touch since the beaver started
        if (v == idle::View::Hungry) foodPagePending = true;  // as a swipe there: your past orders come up
      }
    }
    redraw = true;
#ifdef BEAVER_DEV_CONSOLE
  } else if (type == "demo_tap" && ui::demo && console::tap) {
    // A scripted tap from the lab, for a filmed demo with no USB cable: only after the console's "demo on" (USB,
    // until a restart), so nothing on the network can press buttons on a beaver in normal use.
    console::tap(doc["x"] | 0, doc["y"] | 0);
    redraw = true;
#endif
  } else if (type == "later_gone" && doc["id"].is<const char*>()) {
    // A card put aside with Later closed in the lab (answered on the Mac, or its time ran out): forget it.
    if (laterCard.active && laterCard.id == doc["id"].as<String>()) laterCard = {};
    redraw = true;
  } else if (type == "choice") {
    // {"type":"choice","id":..,"agent":..,"title":..,"question":..,"options":[..]}; a null id closes the card.
    // A card that closes or changes while your answer still counts down: nothing went out. Say so, instead of a
    // card that just vanishes like a sent one (Dec 3 user test). Redo / Other send nothing anyway.
    const bool lost = choice.active && choice.countdown.running() && choice.sent < 0 &&
                      (choice.countdown.index < choice.count || choice.countdown.index == ui::kSuggestion) &&
                      (!doc["id"].is<const char*>() || doc["id"].as<String>() != choice.id);
    if (lost) {
      notSentAt = millis();
      notSentFood = choice.food || choice.reorder;  // a past order: DevinDash's too, not a question on the Mac
      Serial.println("[bb] the card closed during the countdown: not sent");
    }
    if (!doc["id"].is<const char*>()) {
      choice = {};  // the card put aside stays aside: the lab says "later_gone" when it closes
    } else {
      const String id = doc["id"].as<String>();
      // The card put aside with Later, sent again (your draft or the control center over it closed, or the beaver came
      // back from DevinDash): it stays aside with its facts refreshed (a deadline's time left), and what was over it is
      // gone from the lab, so from the screen too.
      const bool aside = laterCard.active && id == laterCard.id;
      if (aside) choice = {};
      ui::Choice& card = aside ? laterCard : choice;
      const String key = doc["key"] | "";
      const uint32_t wait = doc["wait"] | 0u;
      const String suggestion = readSuggestion(doc.as<JsonVariantConst>());
      // A repeated id may refresh the same question. Never carry a press or countdown to different words or a new wait.
      const bool changed = !card.suggestion.isEmpty() &&
                           (card.key != key || card.wait != wait || card.suggestion != suggestion ||
                            card.question != (doc["question"] | ""));
      if (id != card.id || changed) {
        card = {};
        card.shownAt = millis();  // a new card in the place of the last: a second tap must not land on it (Dec 3)
      } else if (doc["instant"] == true) {
        card.sent = -1;  // the control center refreshed after a tile acted (Dec 15): it takes the next touch too
        card.pressed = -1;
      }
      card.id = id;
      card.agent = doc["agent"] | "";
      card.title = doc["title"] | "";
      card.question = doc["question"] | "";
      card.key = key;
      card.wait = wait;
      card.suggestion = suggestion;
      card.count = 0;
      for (JsonVariantConst option : doc["options"].as<JsonArrayConst>()) {
        if (card.count < card.options.size() && option.is<const char*>()) card.options[card.count++] = option.as<String>();
      }
      // An open question has no options, only its Reply button ("other"): it is a card all the same (Dec 3).
      card.other = card.count < 4 && doc["other"] == true;
      card.active = card.count > 0 || card.other;
      card.otherLabel = doc["other_label"] | "";
      card.compact = doc["compact"] == true;
      card.instant = doc["instant"] == true;
      card.dismissable = doc["dismissable"] == true;
      // Food-options prototype: DevinDash's options as rows with their prices, under "Other: hold to speak".
      card.food = doc["style"] == "food";
      card.prices = {};
      size_t priced = 0;
      for (JsonVariantConst price : doc["prices"].as<JsonArrayConst>()) {
        if (priced < card.prices.size()) card.prices[priced++] = price.is<const char*>() ? price.as<String>() : String();
      }
      // Reorder only (Dec 3): past orders, one row each with restaurant, items, price and last time.
      card.reorder = doc["style"] == "reorder";
      card.refused = doc["style"] == "refused";
      card.details = {};
      card.dates = {};
      size_t row = 0;
      for (JsonVariantConst detail : doc["details"].as<JsonArrayConst>()) {
        if (row < card.details.size()) card.details[row++] = detail.is<const char*>() ? detail.as<String>() : String();
      }
      row = 0;
      for (JsonVariantConst date : doc["dates"].as<JsonArrayConst>()) {
        if (row < card.dates.size()) card.dates[row++] = date.is<const char*>() ? date.as<String>() : String();
      }
      // Each past order's method (Dec 9): the switch starts on it. Unknown or odd: nothing preselected.
      card.methods = {};
      row = 0;
      for (JsonVariantConst method : doc["methods"].as<JsonArrayConst>()) {
        if (row < card.methods.size()) card.methods[row++] = method == "pickup" || method == "delivery" ? method.as<String>() : String();
      }
      card.loading = card.reorder && doc["loading"] == true;
      // A permission request's deadline (Dec 4): the time left on the Mac's clock when the lab sent it. The same card
      // sent again brings what is left then, so the count goes on from the same moment.
      card.timed = doc["left_ms"].is<uint32_t>();
      card.endsAt = millis() + (doc["left_ms"] | 0u);
      card.redo = false;  // a new draft or card: back to its buttons
      if (!aside) {
        // The lab shows another question only once the one put aside has closed; only your own cards (a draft, the
        // control center) come over it while it waits.
        rowOpen = -1;  // the card replaces a chat's panel: its touches must reach the card's buttons, not the hidden panel
        taskPick = false;  // and the New task screen (after you spoke, this card is the task to confirm)
        taskTalk = "";
      }
    }
    redraw = true;
  } else if (type == "transcript" && ready()) {
    if (!doc["turn"].is<uint32_t>() || doc["turn"].as<uint32_t>() != turn ||
        !doc["text"].is<const char*>() || gesture.target == Target::Voice) return;
    transcript = doc["text"].as<String>();
    if (transcript.isEmpty()) localThinking = false, choice.answeringAt = 0;  // heard (or not): the card's buttons are back
  } else if (type == "speak_end" || type == "speak_cancel") {
    if (!doc["id"].is<uint32_t>()) return;
    const uint32_t id = doc["id"];
    if (type == "speak_cancel") {
      cancelSpeech(id);
    } else if (auto* speech = findSpeech(id); speech && !speech->cancelled) {
      if (expired(*speech, millis())) failSpeech(id, "stream timed out");
      else speech->ended = true;
    }
  } else if (type == "speak" && ready()) {
    if (doc["stream"] != true || !doc["id"].is<uint32_t>() || !doc["text"].is<const char*>() ||
        !doc["alert"].is<bool>()) return;
    const uint32_t id = doc["id"];
    if (cancelledId(id) || findSpeech(id) || (presentation && presentation->id == id)) return;
    const bool relay = doc["source"] == "relay";
    if (!relay && doc["source"] != "agent") return;
    const bool alert = doc["alert"];
    const auto text = doc["text"].as<JsonString>();
    if (relay && alert && inConfirm()) {
      // The relay publishes the complete cart narration as the state caption
      // immediately before its speak header. It includes both items and total.
      if (cancelSent || !state.cart.itemCount || state.cart.total.isEmpty() ||
          text.size() != state.caption.length() || !text.size() ||
          memcmp(text.c_str(), state.caption.c_str(), text.size()) != 0) {
        cancelSpeech(id);
        return;
      }
      if (presentation) cancelSpeech(presentation->id);
      resetPresentation();
      presentation = Presentation{id, cartRevision};
    }
    if (gesture.target == Target::Voice) {
      cancelSpeech(id, true);
    } else if (speechCount == speeches.size()) {
      failSpeech(id, "header queue full");
    } else {
      std::unique_ptr<Speech> speech(new (std::nothrow) Speech{id, text.c_str(), relay, alert});
      if (!speech || speech->text.length() != text.size()) failSpeech(id, "header allocation failed");
      else speeches[speechCount++] = std::move(speech);
    }
    localThinking = false;
  } else {
    return;
  }

  ui::activity(millis());
  redraw = true;
}

bool touchedWithin(uint32_t now, uint32_t ms) {
  return touchedOnce && now - lastTouchAt < ms;
}

bool quietMood(Mood mood) {
  return mood == Mood::Idle || mood == Mood::Speaking || mood == Mood::Asleep;
}

// The idle carousel shows only when the lab says so and nothing else owns the screen: no finished or needs-you
// card, not listening or recording, not thinking, no DevinDash cart, order or error, backend connected.
// Pages you can swipe through: 0 is the main board, 1..count the idle views in the lab's order. Swiping works
// whenever nothing else owns the screen, also while agents run (the board stays page 0).
// The board's own moods: the lab sends "thinking" while agents work and "error" when one failed. Listening, the
// DevinDash cart and order screens, tracking and no backend never swipe.
bool boardMood(Mood mood) { return quietMood(mood) || mood == Mood::Thinking || mood == Mood::Error; }

bool canSwipe(Mood mood) {
  return ready() && board.show && !board.card && (idleBoard.count || ui::hasBeaver(board.beaver)) && !localThinking &&
         boardMood(mood) && boardMood(state.mood) && gesture.target != Target::Voice && !audio::recording();
}

bool needsYou() {
  for (uint8_t i = 0; i < board.rowCount; ++i) {
    if (board.rows[i].state == ui::RowState::Waiting || board.rows[i].state == ui::RowState::Error) return true;
  }
  return false;
}

// The page that fits the moment: the home view when the lab says the carousel may take over, else the board.
int homePage() {
  if (ui::hasBeaver(board.beaver)) return 0;
  return idleBoard.active ? 1 + std::max(idleBoard.indexOf(idleBoard.home), 0) : 0;
}

// The page on screen: what you swiped to, until a minute without touch, or until something needs you.
int currentPage(uint32_t now) {
  // Older boards use the aggregate signal. With a face, decodeBoard already handled each new wait.
  static bool neededBefore = false;
  const bool needed = !ui::hasBeaver(board.beaver) && needsYou();
  if (pageChosen > idleBoard.count || !touchedWithin(now, kIdleHomeMs) || (needed && !neededBefore)) {
    pageChosen = -1;
  }
  neededBefore = needed;
  return pageChosen < 0 ? homePage() : pageChosen;
}

idle::View carouselView(uint32_t now) {
  const int page = currentPage(now);
  idleView = page > 0 ? idleBoard.order[page - 1] : idleBoard.home;
  return idleView;
}

// The carousel shows the Usage page now: a vertical swipe scrolls it (idle::limitsFirst).
bool onUsagePage() {
  const int page = currentPage(millis());
  return page > 0 && page <= idleBoard.count && idleBoard.order[page - 1] == idle::View::Limits;
}

bool nightDue(uint32_t now) {
  return idleBoard.hasNight && idleBoard.nightIn >= 0 && !touchedWithin(now, kIdleHomeMs) &&
         (now - idleBoard.receivedAt) / 1000 >= static_cast<uint32_t>(idleBoard.nightIn);
}

// Swipe left (step 1) shows the next view, swipe right (-1) the previous one. The ends stop, like a phone's pages:
// past the last one (food) nothing happens, and the way back to the board is swiping right (Dec 2).
void swipe(int step) {
  const int pages = idleBoard.count + 1;
  if (pages < 2) return;
  const int next = currentPage(millis()) + step;
  if (next < 0 || next >= pages) return;
  pageChosen = next;
  idle::limitsFirst = 0;  // a page comes back to its top
  Serial.printf("[bb] swipe to page %d of %d\n", pageChosen, pages);
  // Dec 15: tell the lab the page came up. A swipe never asks Devin for the list.
  if (next > 0 && idleBoard.order[next - 1] == idle::View::Hungry) net::sendFoodPage(false);
}

bool redrawnSinceTouch = false;
uint32_t touchDownMs = 0;  // when the last touch landed, until the screen answered it (latency probe)

bool sendCardSuggestion(const ui::Choice& card) {
  if (previewShown || card.suggestion.isEmpty() || !card.suggestionBox.width) return false;
  // A live board can invalidate a card by replacing or dropping its row. Only the card supplies the wait.
  const auto matches = [&card](const ui::BoardRow& row) { return row.key == card.key && row.wait == card.wait; };
  if (board.show && std::none_of(board.rows.begin(), board.rows.begin() + board.rowCount, matches)) return false;
  return net::sendSuggestion(card.key.c_str(), card.wait);
}

bool paint(uint32_t now, bool force = false) {
  static bool settlingShown = false;  // a new card's touch guard just ended: its buttons light up now, not a frame later
  const bool settling = (choice.active && choice.settling(now)) ||
                        (!foodShown.isEmpty() && now - foodShownAt < ui::kNewCardMs);  // the food screen's, too
  if (settlingShown && !settling) redraw = true;
  settlingShown = settling;
#ifdef BEAVER_DEV_CONSOLE
  static bool markShown = false;  // a demo tap's ring: frames keep coming while it fades, and one more clears it
  const bool mark = ui::tapMarkShown(now);
  if (markShown && !mark) redraw = true;
  markShown = mark;
#else
  constexpr bool mark = false;
#endif
  if (!force && !redraw) {
    const uint32_t interval = gesture.target == Target::Hold ? kHoldFrameMs :
                              ui::animating() || idle::animating() || mark ? kSlideFrameMs : kFrameMs;
    if (!ui::beaverFrameDue(now, lastFrame, now - lastFrame >= interval)) return false;
  }
  redrawnSinceTouch = true;
  lastFrame = now;
  redraw = false;
  const String foodBefore = foodShown;  // a frame is drawn now: the food screen is on it only if that branch says so
  foodShown = "";
  struct FrameTimer {  // how long a frame takes, printed now and then: touch is polled between frames
    uint32_t start = millis();
    ~FrameTimer() {
      static uint32_t frames = 0, worst = 0, total = 0;
      const uint32_t took = millis() - start;
      worst = std::max(worst, took);
      total += took;
      if (++frames == 40) {
        Serial.printf("[bb] frame avg %lu ms, worst %lu ms\n", (unsigned long)(total / frames), (unsigned long)worst);
        frames = worst = total = 0;
      }
    }
  } timer;

  Mood mood = socketUp ? Mood::Idle : Mood::NoBackend;
  if (ready()) mood = localThinking ? Mood::Thinking : state.mood;
  if (ready() && audible && mood != Mood::Confirm && mood != Mood::Ordered) mood = Mood::Speaking;
  if (ready() && gesture.target == Target::Voice) mood = audio::recording() ? Mood::Listening : Mood::Idle;
  // The cart went away (Cancel on the food working screen counts down with the same timer, index 1).
  if (cartTimer.running() && mood != Mood::Confirm && !(foodWorking() && cartTimer.index == 1)) cartTimer.cancel();
  if (cartTimer.due(now)) {  // Order or Cancel: the undo time ran out
    const int8_t which = cartTimer.index;
    cartTimer.cancel();
    if (which == 0 && cartFor && currentPresentation() && presentation->id == *cartFor && presentation->heard &&
        !submitted && !cancelSent && ui::orderable(state.cart) && !ui::cartCut && now - presentation->heardAt < kOrderWindowMs) {
      const int64_t id = *cartFor;
      submitted = net::send("confirm_hold", &id, &state.cart.total);
      if (submitted) Serial.println("[bb] order confirmed after the undo time");
    } else if (which == 1) {
      resetPresentation();
      cancelSent = net::send("cancel");
      Serial.println("[bb] cart cancelled after the undo time");
    }
  }
  ui::setCartCountdown(&cartTimer);
  const bool canConfirm = mood == Mood::Confirm && currentPresentation() && ui::orderable(state.cart) &&
                          !submitted && !cancelSent && orderInTime(now);
  ui::setOrderLapsed(mood == Mood::Confirm && orderLapsed(now));
  const uint32_t holdMs = gesture.target == Target::Hold ? now - gesture.downAt : 0;

  static const String waiting = "Waiting for state";
  const String* caption = ready() ? &state.caption : &waiting;
  bool liveText = !ready();
  if (mood == Mood::Thinking && !transcript.isEmpty()) {
    caption = &transcript;
    liveText = true;
  }
  if (audible) {
    caption = &speeches.front()->text;
    liveText = true;
  }
  // A request put aside with Later keeps its deadline: past it the lab has closed it (its "Time ran out" notice
  // follows), so a tap on the row never brings back a card nothing answers any more.
  if (laterCard.active && laterCard.timed && static_cast<int32_t>(laterCard.endsAt - now) <= 0) laterCard = {};
  if (notSentAt && now - notSentAt < kNotSentMs) {
    shownId.reset();  // a notice covering the cart must not accept an Order hold (Dec 15)
    carouselShown = false;
    ui::setPageDots(0, 0);
    screenCurrent = notSentFood
        ? ui::drawNotice("Not sent", "The question closed before your choice went out. Nothing was sent.")
        : ui::drawNotice("Not sent", "That question closed before your answer went out. Answer it on your Mac.");
    return screenCurrent;
  }
  if (notSentAt) notSentAt = 0, redraw = true;
  if (ready() && choice.active && gesture.target != Target::Voice && mood != Mood::Confirm && mood != Mood::Ordered) {
    carouselShown = false;  // a decision owns the screen: its buttons, or hold anywhere else to answer by voice
    ui::setPageDots(0, 0);
    if (choice.countdown.due(now)) {  // the undo time ran out: now it is sent
      const int8_t option = choice.countdown.index;
      choice.countdown.cancel();
      if (option == ui::kSuggestion) {
        if (sendCardSuggestion(choice)) choice.sent = option;
      } else if (option >= choice.count) {
        choice.redo = true;  // Redo / Other: nothing is sent; now hold anywhere and say it
        Serial.println("[bb] say it again");
      } else {
        // A past order goes with its method (the lab refuses one without); "Not now" and other cards send none.
        const char* method = ui::pastOrderRow(choice, option) ? choice.method.c_str() : nullptr;
        if (net::sendChoice(choice.id.c_str(), option, method)) choice.sent = option;
        Serial.printf("[bb] chose option %d %s\n", option, method ? method : "");
      }
    }
#ifdef BEAVER_DEV_CONSOLE
    if (choice.pressed != ui::kSuggestion && choice.countdown.index != ui::kSuggestion) {
      previewShown = ui::previewingSuggestion();
    }
#endif
    screenCurrent = ui::drawChoice(choice, now, &board);
    shownId = std::nullopt;
    return screenCurrent;
  }
  if (rowOpen >= 0 && panelTimer.due(now)) {
    int at = -1;
    for (int i = 0; i < board.rowCount; ++i) {
      if (board.rows[i].key == panelKey) at = i;
    }
    if (at < 0 || panelKey.isEmpty()) {
      // that chat left the board meanwhile: nothing is sent
    } else if (panelTimer.index == ui::kSuggestion) {
      const auto& row = board.rows[at];
      if (!previewShown && row.wait == panelWait && row.suggestion == panelShownSuggestion) {
        net::sendSuggestion(panelKey.c_str(), panelWait);
      }
    } else if (panelTimer.index == 1) {
      net::sendOpenRow(panelKey.c_str());
    } else if (net::sendClearRow(panelKey.c_str(), panelWait) && board.rows[at].state != ui::RowState::Waiting) {
      // A finished row is off the board now; the lab's next board agrees. A "needs you" row waits for the lab's
      // board: the lab keeps it when it asked something newer, or the beaver can still answer its permission.
      for (int i = at; i + 1 < board.rowCount; ++i) board.rows[i] = board.rows[i + 1];
      if (board.rowCount) --board.rowCount;
    }
    panelTimer.cancel();
    rowOpen = -1;
  }
  if (rowOpen < 0) panelTimer.cancel();
  if (rowOpen >= 0) {  // find the panel's chat again by its key (Codex review, Dec 3); gone from the list: close
    int8_t at = -1;
    for (int i = 0; i < board.rowCount; ++i) {
      if (board.rows[i].key == rowOpenKey) at = i;
    }
    rowOpen = rowOpenKey.isEmpty() ? rowOpen : at;
  }
  if (rowOpen >= 0 && (rowOpen >= board.rowCount || (now - rowOpenedAt > kPanelMs && !panelTimer.running()) || board.card ||
                       !ready())) rowOpen = -1;
  if (rowOpen < 0) talkRow = "";  // the talk screen goes with its chat's panel
  if (rowOpen >= 0 && gesture.target != Target::Voice && mood != Mood::Confirm && mood != Mood::Ordered) {
    carouselShown = false;
    ui::setPageDots(0, 0);
    if (talkRow.isEmpty()) {
      const ui::BoardRow& shown = board.rows[rowOpen];
      const String& suggestion = ui::rowSuggestion(shown, rowOpen);
      if (panelTimer.index == ui::kSuggestion && (panelWait != shown.wait || panelShownSuggestion != suggestion)) {
        panelTimer.cancel();
      }
#ifdef BEAVER_DEV_CONSOLE
      if (panelTimer.index != ui::kSuggestion) previewShown = rowOpen == 0 && ui::previewingSuggestion();
#endif
      panelShownKey = shown.key;
      panelShownWait = shown.wait;
      panelShownHideable = shown.state != ui::RowState::Working;
      panelShownSuggestion = suggestion;
    }
    screenCurrent = talkRow.isEmpty()
                        ? ui::drawRowPanel(board.rows[rowOpen], panelShownSuggestion, board.receivedAt, panelPressed, now, &panelTimer)
                        : ui::drawTalk("Your words go to " + board.rows[rowOpen].title);
    return screenCurrent;
  }
  // The New task screen goes like a chat's panel: untouched for kPanelMs, or when the lab no longer offers tasks.
  if (taskPick && (!ready() || !board.show || !board.taskCount || now - taskPickedAt > kPanelMs)) taskPick = false;
  if (!taskPick) taskTalk = "";
  if (taskPick && gesture.target != Target::Voice && mood != Mood::Confirm && mood != Mood::Ordered) {
    carouselShown = false;
    ui::setPageDots(0, 0);
    screenCurrent = taskTalk.isEmpty()
                        ? ui::drawNewTask(board, taskPressed)
                        : ui::drawTalk("Your task goes to " + ui::taskAgentName(taskTalk), kTaskExample);
    return screenCurrent;
  }
  if (foodWorking()) {  // Devin works on your food: what you asked, its latest step, the minutes, Cancel
    carouselShown = false;
    ui::setPageDots(0, 0);
    foodShown = foodScreen();
    if (foodShown != foodBefore) foodShownAt = now;  // first drawn, or its button changed: the guard starts over
    screenCurrent = ui::drawFoodWorking(board, now, foodMessage(), now - foodShownAt < ui::kNewCardMs);
    shownId = std::nullopt;
    return screenCurrent;
  }
  carouselShown = canSwipe(mood);  // touches here wait to tell a swipe from a tap or a hold
  const int page = carouselShown ? currentPage(now) : 0;
  const bool night = carouselShown && page > 0 && pageChosen < 0 && nightDue(now);
  if (night != nightShown) ui::setNight(night);  // Night dims the backlight; waking restores it
  nightShown = night;
  ui::setPageDots(carouselShown ? idleBoard.count + 1 : 0, 0);
  ui::setClock(idleBoard.clock >= 0 ? static_cast<int32_t>(idle::clockNow(idleBoard, now)) : -1);
  if (carouselShown && page > 0) {
    screenCurrent = idle::draw(night ? idle::View::Night : carouselView(now), idleBoard, board, now);
  } else {
    screenCurrent = ui::draw(mood, *caption, state.cart, state.dryRun, audible, canConfirm, holdMs,
                             ready() ? &board : &kNoBoard, liveText, everConnected && !socketUp);
  }
  shownId = screenCurrent && canConfirm && !ui::cartCut ? std::optional<uint32_t>(presentation->id) : std::nullopt;
  return screenCurrent;
}

void pruneSpeech() {
  const uint32_t now = millis();
  for (size_t i = 0; i < speechCount;) {
    auto& speech = *speeches[i];
    if (!speech.cancelled && expired(speech, now)) failSpeech(speech.id, "stream timed out");
    if (speech.cancelled) removeSpeech(i);
    else ++i;
  }
}

void pollSpeech() {
  if (!ready() || gesture.target == Target::Voice) return;
  const uint32_t now = millis();
  if (cartNeedsReplay && inConfirm() && !cancelSent && !submitted && replayAttempts < 2 &&
      (!replayAttempts || now - replaySentAt >= kReplayRetryMs)) {
    ++replayAttempts;
    replaySentAt = now;
    net::send("tap");
  }
  const auto output = audio::pollPlayback();
  if (output == audio::Playback::Failed && (!speechCount || !speeches.front()->started)) {
    audio::stopPlayback();  // Release a failed standalone PTT chime.
  }
  if (!speechCount) return;
  auto& speech = *speeches.front();
  if (!speech.started) {
    if (output == audio::Playback::Chime) return;  // Standalone PTT tone.
    if (!speech.first) {
      if (speech.ended) failSpeech(speech.id, "empty stream");
      return;
    }
    if (currentPresentation() && presentation->id == speech.id &&
        !screenCurrent && !paint(now, true)) {
      failSpeech(speech.id, "cart display failed");
      return;
    }
    if (!audio::startSpeech(speech.alert)) {
      failSpeech(speech.id, "speaker startup failed");
      return;
    }
    speech.started = true;
  } else if (output == audio::Playback::Failed) {
    failSpeech(speech.id, "I2S playback failed");
    return;
  } else if (output == audio::Playback::Idle && speech.endQueued) {
    const int64_t id = speech.id;
    removeSpeech(0);
    const uint32_t doneAt = millis();  // taken before it is sent: this count runs ahead of the relay's
    if (net::send("speak_done", &id) && currentPresentation() && presentation->id == id) {
      presentation->heard = true;
      presentation->heardAt = doneAt;
    }
    redraw = true;
    return;
  }
  if (speech.first) {
    audio::enqueuePcm(speech.first, speech.last, speech.pendingSamples);
    speech.first = speech.last = nullptr;
    speech.pendingSamples = 0;
  }
  if (speech.ended && !speech.endQueued) {
    audio::endSpeech();
    speech.endQueued = true;
  }
  const bool speaking = output == audio::Playback::Speech;
  if (audible != speaking) {
    audible = speaking;
    if (audible) transcript = "";
    redraw = true;
  }
}

// Hold-to-talk: stop the beaver, open a turn and record until release.
void startVoice() {
  // The mic's low-latency writer requires a plain LAN socket. Keep short taps without starting a turn.
  if (net::remoteConnected()) {
    gesture.target = Target::TapOnly;
    return;
  }
  cancelQueuedSpeech();
  pruneSpeech();
  localThinking = false;
  transcript = "";
  if (net::sendTurn("ptt_start", ++turn)) {
    gesture.target = Target::Voice;
    if (!audio::startRecording()) clearGesture();
  }
  redraw = true;
}

// A tap on the carousel does what a tap does today (stop the beaver, send "tap"), with no turn opened first.
void carouselTap(bool refresh) {
  cancelQueuedSpeech();
  pruneSpeech();
  localThinking = false;
  transcript = "";
  if (carouselShown && currentPage(millis()) > 0 && idleView == idle::View::Hungry) {
    net::sendFoodPage(true, refresh && idleBoard.hungry.stale);
    Serial.println("[bb] touch tap: past orders");
    return;
  }
  net::send("tap");
  Serial.println("[bb] touch tap");
}

void press(const m5::Touch_Class::touch_detail_t& touch) {
  Serial.printf("[bb] touch down x=%d y=%d\n", touch.x, touch.y);
  touchDownMs = millis();
  redrawnSinceTouch = false;
  if (!ready() || (!screenCurrent && cartTimer.index != 0)) return;  // allow undo even while a cart redraw is due
  ui::listActivity(touchDownMs);

  gesture.downAt = touch.base_msec;
  gesture.finger = touch.id;
  if (inConfirm()) {
    if (localThinking || cancelSent) return;
    redraw = true;
    if (cartTimer.running()) {  // a second touch while Order or Cancel counts down: undo, nothing is sent
      cartTimer.cancel();
      gesture.target = Target::Spent;
      return;
    }
    if (!ui::orderable(state.cart)) {  // only reorders from the beaver: no Order here, only Cancel
      if (ui::kWorkCancel.contains(touch.x, touch.y)) cartTimer.start(1, millis(), 0);  // Cancel: at once
      gesture.target = Target::Spent;
      return;
    }
    if (ui::kHold.contains(touch.x, touch.y) && !submitted && currentPresentation() &&
        shownId == presentation->id && !ui::cartCut && orderInTime(millis())) {
      gesture.target = Target::Hold;
      gesture.presentation = shownId;
    } else if (ui::kHold.contains(touch.x, touch.y) && canReplayCart()) {
      gesture.target = Target::Replay;
    } else if (ui::kCancel.contains(touch.x, touch.y)) {
      cartTimer.start(1, millis(), 0);  // Cancel: nothing leaves, so at once (Dec 4)
      gesture.target = Target::Spent;
    }
  } else if (rowOpen >= 0 && !choice.active && !talkRow.isEmpty()) {
    // The talk screen for this chat: hold anywhere and speak to it; a quick tap goes back to its panel.
    const bool sent = net::sendRowTarget(talkRow.c_str());
    talkRow = "";
    rowOpenedAt = millis();
    redraw = true;
    if (sent) startVoice();
    else gesture.target = Target::Spent;
  } else if (rowOpen >= 0 && !choice.active) {
    // The row's panel: a second touch anywhere, including Hold to reply, undoes a pending send.
    if (panelShownKey.isEmpty()) {  // not painted yet: nothing on it can have been seen, so nothing is pressed
      gesture.target = Target::Spent;
      return;
    }
    const bool hideable = panelShownHideable;
    panelPressed = -1;
    for (int i = 0; i < 4; ++i) {
      if (ui::panelButton(i, hideable).contains(touch.x, touch.y)) panelPressed = i;
    }
    const String key = panelShownKey;
    rowOpenedAt = millis();
    redraw = true;
    if (panelPressed == 0 && !key.isEmpty() && panelTimer.index != ui::kSuggestion) {
      // Hold to reply is a talk button like Other and Redo (Codex, Dec 4: it waited 250 ms, they record at once):
      // held, it records for this chat; a quick tap opens the talk screen.
      if (net::sendRowTarget(key.c_str())) startVoice();
      if (gesture.target == Target::Voice) gesture.talkRowKey = key;
      else gesture.target = Target::Spent;
      return;
    }
    gesture.target = Target::Spent;
    if (panelTimer.running()) {
      panelTimer.cancel();
      panelPressed = -1;
      return;
    }
    panelKey = key;
    panelWait = panelShownWait;
    if (!panelShownSuggestion.isEmpty() && ui::kPanelSuggestion.contains(touch.x, touch.y)) {
      panelTimer.start(ui::kSuggestion, millis());
    } else if (panelPressed == 1 && !key.isEmpty()) panelTimer.start(1, millis(), 0);  // Open on Mac: at once (low risk, Dec 4)
    else if (panelPressed == 2 && hideable && !key.isEmpty()) panelTimer.start(2, millis(), 0);  // Hide: at once
    else rowOpen = -1;  // Close (3), or a touch outside the buttons
  } else if (taskPick && !choice.active && !taskTalk.isEmpty()) {
    // One agent's talk screen: hold anywhere and say the task; a quick tap goes back to the agents.
    const String agent = taskTalk;
    taskTalk = "";
    taskPickedAt = millis();
    redraw = true;
    if (net::sendTaskAgent(agent.c_str())) startVoice();
    if (gesture.target == Target::Voice) gesture.forTask = true;
    else gesture.target = Target::Spent;
  } else if (taskPick && !choice.active) {
    // The New task screen: each agent is a talk button, held it records a task for that agent at once (the lab is told
    // which first, like a chat's Hold to reply), a quick tap opens its talk screen. Close, or a touch outside the
    // buttons, goes back to the list at once.
    taskPickedAt = millis();
    redraw = true;
    taskPressed = -1;
    for (int i = 0; i < board.taskCount; ++i) {
      if (ui::taskAgentButton(i, board.taskCount).contains(touch.x, touch.y)) taskPressed = i;
    }
    if (taskPressed >= 0) {
      const String agent = board.tasks[taskPressed];
      if (net::sendTaskAgent(agent.c_str())) startVoice();
      if (gesture.target == Target::Voice) {
        gesture.taskAgent = agent;
        gesture.forTask = true;
      } else {
        gesture.target = Target::Spent;
        taskPressed = -1;
      }
      return;
    }
    gesture.target = Target::Spent;
    taskPick = false;
    Serial.println("[bb] new task: closed");
  } else if (notSentAt && millis() - notSentAt < kNotSentMs) {
    gesture.target = Target::Spent;  // "Not sent" is on screen: the card under it cannot be touched (Codex, Dec 3)
  } else if (choice.active && choice.settling(millis())) {
    // A question that just took the screen (often right after you answered another): this touch was not for it. Its
    // buttons are drawn dim until then (drawChoice), and this touch is never replayed.
    gesture.target = Target::Spent;
    Serial.println("[bb] touch ignored: the card just appeared");
  } else if (choice.active && choice.answeringAt && millis() - choice.answeringAt < 8000) {
    gesture.target = Target::Spent;  // "Sending your answer...": its buttons are not on screen
  } else if (choice.active &&
             (choice.pendingRow >= 0 || (choice.countdown.running() && ui::pastOrderRow(choice, choice.countdown.index)))) {
    // A past order waits for its method or counts down (Dec 9): Pickup or Delivery sets the method and counts the 3 s
    // from the start; any other touch undoes, as on every card. Acts at touch-down: a pick only counts once its time runs out.
    int8_t segment = -1;
    for (int i = 0; i < 2; ++i) {
      if (ui::methodSegment(i).contains(touch.x, touch.y)) segment = i;
    }
    const int8_t row = choice.pendingRow >= 0 ? choice.pendingRow : choice.countdown.index;
    choice.pendingRow = -1;
    choice.countdown.cancel();
    if (segment >= 0) {
      choice.method = ui::kMethods[segment];
      choice.countdown.start(row, millis());
    }
    Serial.printf("[bb] past order %d: %s\n", row, segment >= 0 ? choice.method.c_str() : "undone");
    redraw = true;
    gesture.target = Target::Spent;
  } else if (choice.active && choice.countdown.running()) {
    choice.countdown.cancel();  // a second touch while it counts: undo, nothing is sent
    Serial.println("[bb] choice undone");
    redraw = true;
    gesture.target = Target::Spent;
  } else if (choice.active && choice.sent < 0) {
    if (choice.redo) {
      startVoice();  // "say it again": hold anywhere; a quick tap goes back to the card (release)
      return;
    }
    if (ui::canLater(choice) && ui::laterButton().contains(touch.x, touch.y)) {
      // Later (Dec 5 review): the card goes aside on this beaver only, at once. Nothing is sent: the lab and the agent
      // still wait, a deadline keeps running, and its chat's row stays orange; a tap on that row brings it back.
      laterCard = choice;
      laterCard.pressed = -1;
      choice = {};
      net::sendCard("later", laterCard.id.c_str());  // the lab moves on: the next question, or your words to a new task
      gesture.target = Target::Spent;
      redraw = true;
      Serial.println("[bb] card put aside: later");
      return;
    }
    if (choice.other && ui::choiceButton(choice, choice.count).contains(touch.x, touch.y)) {
      // The talk button (Other, Reply, Redo): held, it records at once; a quick tap opens the talk screen. It sends
      // nothing, so no undo countdown (before Dec 4: 5 s of waiting, then the instruction to hold).
      if (net::remoteConnected()) gesture.target = Target::Spent;
      else startVoice();
      if (gesture.target == Target::Voice) gesture.talkTap = true;
      redraw = true;
      return;
    }
    for (int i = 0; i < choice.count + (choice.suggestionBox.width ? 1 : 0); ++i) {
      const int button = i == choice.count ? ui::kSuggestion : i;
      if (ui::choiceButton(choice, button).contains(touch.x, touch.y)) {
        if (choice.loading && ui::pastOrderRow(choice, button)) {
          gesture.target = Target::Spent;  // a saved row while DoorDash is asked for newer ones: dim, does nothing
          return;
        }
        // Too close to the card's deadline for this option's undo time: it is dim and does nothing (Dec 4).
        gesture.target = ui::answerFits(choice, button, millis()) ? Target::Choose : Target::Spent;
        if (gesture.target == Target::Choose) choice.pressed = button;
        redraw = true;
        return;
      }
    }
    if (choice.dismissable) {  // the control center: a touch outside its buttons closes it
      net::sendChoice(choice.id.c_str(), -1);
      choice = {};
      gesture.target = Target::Spent;
      redraw = true;
      return;
    }
    if (ui::textPages > 1 && ui::pageTextBox(choice).contains(touch.x, touch.y)) {
      // The paged text turns its page on release, whatever the touch's length, and never records (Dec 4: a slow tap
      // on it became a recording). Bound to this card: one that replaces it gets no page turn.
      gesture.target = Target::Page;
      gesture.pageCard = choice.id;
      return;
    }
    startVoice();  // anywhere else on the card: hold to answer in your own words
  } else if (choice.active) {
    // "Sending..." is on the card: nothing on it acts, and the touch must not fall through to the screen under it (the
    // food working screen's Cancel sat under the third past order, Dec 9).
    gesture.target = Target::Spent;
  } else if (carouselShown) {
    // Not yet a swipe, a tap or a hold: hold() decides within 150 ms (300 ms on Night, where a tap only wakes).
    gesture.target = Target::Pending;
    gesture.row = -1;
    // The list is on screen only on the board page with no speech or transcript card over it.
    gesture.board = currentPage(millis()) == 0;
    gesture.refresh = !gesture.board && idleView == idle::View::Hungry && idleBoard.hungry.stale &&
                      idle::kFoodRefresh.contains(touch.x, touch.y);
    if (gesture.board) gesture.face = ui::faceTarget(touch.x, touch.y);
    const bool listShown = gesture.board && gesture.face == ui::FaceTarget::None && !audible && transcript.isEmpty();
    gesture.newTask = listShown && board.taskCount && ui::newTaskButton().contains(touch.x, touch.y);
    gesture.menu = listShown && !gesture.newTask && ui::menuButton().contains(touch.x, touch.y);
    if (listShown) {
      for (int i = 0; i < board.rowCount; ++i) {
        if (ui::rowBox(i).contains(touch.x, touch.y)) gesture.row = i, gesture.rowKey = board.rows[i].key;
      }
    }
    gesture.downX = gesture.lastX = touch.x;
    gesture.downY = gesture.lastY = touch.y;
    gesture.wake = nightShown;
    redraw = true;
  } else if (foodWorking()) {
    // Devin is working: Cancel counts down like every button (a second touch undoes it); anywhere else, hold to talk.
    redraw = true;
    if (foodSettling(millis())) {
      gesture.target = Target::Spent;  // the screen just came up: this touch was meant for the one before it
      Serial.println("[bb] touch ignored: the food screen just appeared");
      return;
    }
    if (cartTimer.running()) {
      cartTimer.cancel();
      gesture.target = Target::Spent;
      Serial.println("[bb] food cancel undone");
      return;
    }
    if ((!foodMessage().isEmpty() || board.foodPhase == "discarding" || board.foodPhase == "listing") &&
        ui::kWorkCancel.contains(touch.x, touch.y)) {
      // Close: back to the agents now. DevinDash is told to discard, except while it lists your past orders: then
      // the lab only lets go of the screen and keeps the answer for the next time the page opens (device_link).
      net::send("food_close");
      gesture.target = Target::Spent;
      Serial.println("[bb] food close");
      return;
    }
    if (board.foodPhase == "working" && !cancelSent && ui::kWorkCancel.contains(touch.x, touch.y)) {
      cartTimer.start(1, millis(), 0);  // sent as "cancel" on the next frame: stopping Devin needs no undo (Dec 4)
      gesture.target = Target::Spent;
      return;
    }
    startVoice();
  } else {
    // Why this touch is not on the swipe pages (lab diagnostics: "can't swipe" reports).
    Serial.printf("[bb] no swipe: ready=%d show=%d card=%d pages=%d thinking=%d mood=%d shown=%d rec=%d\n", ready(), board.show,
                  board.card, idleBoard.count, localThinking, static_cast<int>(state.mood), carouselShown,
                  audio::recording());
    if (board.card && !audible && gesture.target != Target::Voice) {
      // The few-second "finished" / "needs you" card: a touch puts it away, so the list and swipes are back at once
      // instead of the touch becoming a recording (Dec 3 user test). The row stays on the list.
      board.card = false;
      gesture.target = Target::Spent;
      redraw = true;
      Serial.println("[bb] status card put away");
      return;
    }
    // The lab's own screens never listen to a touch (Dec 5 design: an accidental long touch must never start a task);
    // without the board (DevinDash's screens) a hold still talks to DevinDash.
    if (!board.show && ui::kTalk.contains(touch.x, touch.y)) startVoice();
  }
}

void finishVoice() {
  const bool forTask = gesture.forTask;
  gesture = {};  // A release after the sample cap belongs to the finished turn.
  redraw = true;
  if (!audio::finishRecording(net::sendPcm)) {
    net::sendTurn("ptt_cancel", turn);
  } else if (net::sendTurn("ptt_end", turn)) {
    if (choice.active) choice.answeringAt = millis();  // spoken on a decision card
    if (forTask) taskPick = false;  // the task you said goes to the lab: its card comes next, over the list
    localThinking = !inConfirm() && state.mood != Mood::Ordered;
    if (!board.muted) audio::playChime();  // Mute is total silence, the chime too (Codex, Dec 4)
  }
}

void release(uint32_t now) {
  const Target target = gesture.target;
  const uint32_t elapsed = now - gesture.downAt;
  const bool wake = gesture.wake;
  const int8_t tappedRow = gesture.row;
  const bool tappedReply = gesture.reply;
  const bool tappedMenu = gesture.menu;
  const bool tappedRefresh = gesture.refresh && idle::kFoodRefresh.contains(gesture.lastX, gesture.lastY);
  const auto face = gesture.face;
  const bool faceTap = face != ui::FaceTarget::None && !gesture.faceMoved && elapsed < kTapMs &&
                       ui::faceTarget(gesture.downX, gesture.downY) == face;
  const String pagedCard = gesture.pageCard;
  const bool tappedTalk = gesture.talkTap;
  const String tappedTalkRow = gesture.talkRowKey;
  const String tappedRowKey = gesture.rowKey;
  const bool tappedNewTask = gesture.newTask;
  const bool tappedEnd = gesture.downX >= ui::kSuggestionTapX;
  const String tappedTaskAgent = gesture.taskAgent;
  const int dx = gesture.lastX - gesture.downX, dy = gesture.lastY - gesture.downY;
  const bool flick = (dx < 0 ? -dx : dx) > kStillPx && 2 * (dx < 0 ? -dx : dx) > 3 * (dy < 0 ? -dy : dy);
  gesture = {};
  redraw = true;
  taskPressed = -1;

  if (target == Target::Cancel) {
    resetPresentation();
    cancelSent = net::send("cancel");
    Serial.println("[bb] touch cancel");
  } else if (target == Target::Replay) {
    if (elapsed < kTapMs && canReplayCart()) net::send("tap");
  } else if (target == Target::Voice || target == Target::TapOnly) {
    if (elapsed < kTapMs) {
      if (target == Target::Voice) audio::discardRecording();
      if ((target == Target::TapOnly || net::sendTurn("ptt_cancel", turn)) && !choice.active && rowOpen < 0 && !taskPick)
        net::send("tap");
      if (!tappedTalkRow.isEmpty() && rowOpen >= 0) talkRow = tappedTalkRow, rowOpenedAt = now;  // the chat's talk screen
      if (!tappedTaskAgent.isEmpty() && taskPick) taskTalk = tappedTaskAgent, taskPickedAt = now;  // that agent's talk screen
      if (choice.active && tappedTalk) choice.redo = true;  // a quick tap on a talk button: the talk screen
      else if (choice.active && choice.redo) choice.redo = false;  // a tap on the talk screen: back to the buttons
      if (choice.active && choice.instant && !choice.redo) {  // "Ask me": a tap outside the questions closes it
        net::sendChoice(choice.id.c_str(), -1);
        choice = {};
      }
      Serial.println("[bb] touch tap");
    } else if (target == Target::Voice) {
      finishVoice();
    }
  } else if (target == Target::Page) {
    if (choice.active && choice.id == pagedCard && ui::textPages > 1) {  // its next page, then the first again
      choice.page = (choice.page + 1) % ui::textPages;
      if (choice.page == ui::textPages - 1) choice.seenAll = true;  // the end has been seen: Yes may be touched
    }
  } else if (target == Target::Choose && choice.active && choice.pressed >= 0) {
    if (!ui::answerFits(choice, choice.pressed, now)) {
      // The deadline came while the finger was down: its undo would end after it, so nothing starts.
    } else if (choice.pressed == ui::kSuggestion) {
      if (choice.suggestionBox.width) choice.countdown.start(ui::kSuggestion, now);
    } else if (choice.instant) {  // a menu: no undo, it acts now
      if (net::sendChoice(choice.id.c_str(), choice.pressed)) choice.sent = choice.pressed;
    } else if (ui::pastOrderRow(choice, choice.pressed)) {
      // A past order goes the way DoorDash records it went (Dec 9); the switch above changes that. Unknown: nothing
      // counts until Pickup or Delivery is touched, so the beaver never guesses where your food goes.
      choice.method = choice.pressed < static_cast<int>(choice.methods.size()) ? choice.methods[choice.pressed] : String();
      if (choice.method.isEmpty()) choice.pendingRow = choice.pressed;
      else choice.countdown.start(choice.pressed, now);
    } else {
      // Sent when the undo time runs out (paint), unless touched again: 3 s for what reaches an agent, none for the
      // rest (Delete, Not now, OK, Cancel), Dec 4.
      choice.countdown.start(choice.pressed, now, ui::lowRisk(choice, choice.options[choice.pressed]) ? 0 : ui::kHighRiskMs);
    }
    choice.pressed = -1;
  } else if (target == Target::Pending && !wake && -dy > kStillPx && 2 * (dy < 0 ? -dy : dy) > 3 * (dx < 0 ? -dx : dx) &&
             onUsagePage() && idle::limitsMore) {
    ++idle::limitsFirst;  // a quick swipe up on Usage that lifted early: still a scroll, never a tap
  } else if (target == Target::Pending && !wake && dy > kStillPx &&
             2 * (dy < 0 ? -dy : dy) > 3 * (dx < 0 ? -dx : dx) && onUsagePage() && idle::limitsFirst > 0) {
    --idle::limitsFirst;
  } else if (target == Target::Pending && !wake && dy > kStillPx &&
             2 * (dy < 0 ? -dy : dy) > 3 * (dx < 0 ? -dx : dx)) {
    cancelQueuedSpeech();  // a quick swipe down that lifted early: still the control center, never a tap
    pruneSpeech();
    net::send("menu");
    Serial.println("[bb] swipe down: control center");
  } else if (target == Target::Pending && !wake && flick) {
    swipe(dx < 0 ? 1 : -1);  // a quick flick that lifted before hold() saw 40 px: still a swipe, never a tap
  } else if (target == Target::Pending && !wake && face != ui::FaceTarget::None) {
    if (!faceTap) return;
    if (face == ui::FaceTarget::Lunch) net::sendFoodPage(true);
    else if (face == ui::FaceTarget::Bag) net::send("bag_off");
    else ui::showList();
  } else if (target == Target::Pending && !wake && tappedNewTask) {
    if (board.taskCount) {
      taskPick = true;  // the New task screen: who should do it
      taskPickedAt = now;
      Serial.println("[bb] new task: agents");
    }
  } else if (target == Target::Pending && tappedReply) {
    if (rowOpen >= 0) talkRow = board.rows[rowOpen].key;  // a quick tap on Hold to reply: the talk screen for this chat
    rowOpenedAt = now;
  } else if (target == Target::Pending && !wake && tappedMenu) {
    net::send("menu");  // the lab answers with a menu card: short commands are buttons, not words
    Serial.println("[bb] header tap: menu");
  } else if (target == Target::Pending && !wake && tappedRow >= 0 && tappedRow < board.rowCount) {
    int at = tappedRow;  // the row touched, by its key: the list may have moved since the finger went down
    for (int i = 0; i < board.rowCount; ++i) {
      if (!tappedRowKey.isEmpty() && board.rows[i].key == tappedRowKey) at = i;
    }
    // Later normally brings the question back. Its row's return mark still reaches the panel, even on a crowded card.
    const bool tappedSuggestion = tappedEnd && !ui::rowSuggestion(board.rows[at], at).isEmpty();
    if (!tappedSuggestion && laterCard.active && !board.rows[at].key.isEmpty() && board.rows[at].key == laterCard.key) {
      // The chat whose card was put aside with Later: the tap brings the card back instead of the row's panel. Its
      // buttons wait a moment, like any card that just took the screen (a second tap on the row would land on them).
      choice = laterCard;
      laterCard = {};
      choice.shownAt = now;
      net::sendCard("bring", choice.id.c_str());  // the lab puts it back on top, where answers and speech go
      Serial.println("[bb] card back from later");
    } else {
      rowOpen = at;  // a quick tap on a row: its panel, nothing spoken
      rowOpenKey = board.rows[at].key;
      panelShownKey = "";  // until its panel is painted
      rowOpenedAt = now;
      panelPressed = -1;
    }
  } else if (target == Target::Pending && !wake) {
    carouselTap(tappedRefresh);  // released before it was a swipe or a hold. On Night the tap only woke the carousel
  }
}

void hold(const m5::Touch_Class::touch_detail_t& touch, uint32_t now) {
  const uint32_t elapsed = now - gesture.downAt;
  switch (gesture.target) {
    case Target::Hold:
      if (!ui::kHold.contains(touch.x, touch.y) || !currentPresentation() || !ui::orderable(state.cart) ||
          submitted || cancelSent || ui::cartCut || !orderInTime(now) || !gesture.presentation ||
          gesture.presentation != shownId || gesture.presentation != presentation->id) {
        clearGesture();
      } else if (elapsed >= ui::kConfirmMs) {
        // Only a continuous hold starts the undo time. Only paint may send when it ends (Dec 15).
        cartFor = gesture.presentation;
        cartTimer.start(0, now);
        clearGesture();
      }
      break;
    case Target::Cancel:
      if (!ui::kCancel.contains(touch.x, touch.y)) clearGesture();
      break;
    case Target::Replay:
      if (!ui::kHold.contains(touch.x, touch.y)) clearGesture();
      break;
    case Target::Voice:
      if (!ui::kTalk.contains(touch.x, touch.y)) clearGesture();
      break;
    case Target::Pending: {
      // More than 40 px sideways (and 1.5x the vertical movement) is a swipe; still down after the wait is a
      // hold-to-talk, exactly as anywhere else. A swipe that wakes Night only wakes it.
      gesture.lastX = touch.x;
      gesture.lastY = touch.y;
      const int dx = touch.x - gesture.downX, dy = touch.y - gesture.downY;
      const int across = dx < 0 ? -dx : dx, down = dy < 0 ? -dy : dy;
      if (gesture.face != ui::FaceTarget::None && (across > kStillPx || down > kStillPx)) gesture.faceMoved = true;
      if (dy > kSwipePx && 2 * down > 3 * across && !gesture.wake) {
        gesture.target = Target::Spent;
        if (onUsagePage() && idle::limitsFirst > 0) {
          --idle::limitsFirst;  // the Usage page scrolls back up first; from its top, the control center
        } else {
          // Swipe down, like a phone's control center: the beaver stops talking and the controls come down.
          cancelQueuedSpeech();
          pruneSpeech();
          net::send("menu");
          Serial.println("[bb] swipe down: control center");
        }
        redraw = true;
      } else if (-dy > kSwipePx && 2 * down > 3 * across && !gesture.wake && onUsagePage() && idle::limitsMore) {
        gesture.target = Target::Spent;
        ++idle::limitsFirst;  // swipe up on Usage: the next agent (Dec 4)
        redraw = true;
      } else if (across > kSwipePx && 2 * across > 3 * down) {
        gesture.target = Target::Spent;
        if (!gesture.wake) swipe(dx < 0 ? 1 : -1);
        redraw = true;
      } else if (gesture.reply && elapsed >= kSwipeWaitMs) {
        const bool sent = rowOpen >= 0 && net::sendRowTarget(board.rows[rowOpen].key.c_str());
        gesture.target = Target::Spent;
        if (sent) startVoice();  // held on Reply: these words are for this chat
      } else if (gesture.board && gesture.row < 0) {
        // The main board's empty spots and its New task button never listen (Dec 5 design: an accidental long touch
        // must never start a task). Released, it is a tap; a swipe still swipes.
      } else if (across <= kStillPx && down <= kStillPx &&
                 elapsed >= (gesture.wake ? kTapMs : gesture.row >= 0 ? kRowHoldMs : kSwipeWaitMs)) {
        // A resting finger (it drifts less than kStillPx) talks; one that moved more is a swipe in progress.
        gesture.target = Target::Spent;  // stays inert when the turn cannot start
        // Held on a chat's row: these words are for that chat, as with Hold to reply (round-2 user test, Dec 3: they
        // went to whichever chat had waited longest).
        if (!gesture.rowKey.isEmpty()) {
          net::sendRowTarget(gesture.rowKey.c_str());
        }
        startVoice();
      }
      break;
    }
    case Target::Choose:
      if (choice.pressed < 0 || !ui::choiceButton(choice, choice.pressed).contains(touch.x, touch.y)) {
        choice.pressed = -1;  // slid off the button: nothing is sent
        clearGesture();
        redraw = true;
      }
      break;
    case Target::Page:  // never a recording, however long; slid off the text, or another card came: no page turn
      if (!choice.active || choice.id != gesture.pageCard || !ui::pageTextBox(choice).contains(touch.x, touch.y)) {
        clearGesture();
      }
      break;
    case Target::TapOnly:
    case Target::Spent:
    case Target::None:
      break;
  }
}

void pollTouch(uint32_t now) {
  // A stall can hide a lift and re-press, so it breaks a confirmation hold.
  if (gesture.target == Target::Hold && now - lastTouchPoll > kMaxConfirmPollGapMs) {
    clearGesture();
  }
  if (cartTimer.index == 0 && now - lastTouchPoll > kMaxUndoPollGapMs) {
    cartTimer.cancel();
    cartFor.reset();
    redraw = true;
    Serial.println("[bb] order undo time interrupted by a stall: hold Order again");
  }
  lastTouchPoll = now;

  if (M5.Touch.getCount() > 1 || M5.Touch.getDetail().isPressed()) {
    lastTouchAt = now;  // the carousel's minute without touch (home view, Night) counts from here
    if (hadTouch) ui::listActivity(now);  // press() counts the first sample, including a console tap
    touchedOnce = true;
  }
  if (M5.Touch.getCount() > 1) {
    if (cartTimer.index == 0) {  // a second finger can undo even before the first lifts
      cartTimer.cancel();
      redraw = true;
    }
    ui::activity(now);
    hadTouch = true;
    clearGesture();
    return;
  }
  const auto& touch = M5.Touch.getDetail();
  if (touch.isPressed()) {
    ui::activity(now);
    if (!hadTouch && touch.wasPressed()) press(touch);
    hadTouch = true;
    if (gesture.target != Target::None && gesture.finger != touch.id) clearGesture();
    hold(touch, now);
  } else if (hadTouch) {
    hadTouch = false;
    Serial.println("[bb] touch up");
    if (touch.wasReleased() && gesture.finger == touch.id) release(now);
    else clearGesture();
  }
}
}  // namespace

void setup() {
  Serial.begin(115200);
  // Never wait on USB (Dec 4): plugged into a Mac with no program reading the port, each log line waited up to 100 ms
  // for a reader, and the loop stalled for seconds (6.5 s seen): a beaver that looked frozen. Unread lines are dropped.
  Serial.setTxTimeoutMs(0);
#ifdef BEAVER_DEV_CONSOLE
  console::tap = [](int x, int y) {  // the console's "tap X Y": a quick touch there, for the lab's screenshots
    if (ui::demo) ui::markTap(x, y);  // a filmed demo: the ring shows where the scripted finger touched
    m5::Touch_Class::touch_detail_t touch{};
    touch.x = touch.base_x = x;
    touch.y = touch.base_y = y;
    touch.base_msec = millis();  // when it went down: released at once, it is a tap
    press(touch);
    release(millis());
  };
#endif
  // A frozen loop (screen and touch dead while Wi-Fi still answers, seen Dec 2) panics after 10 s instead: the
  // backtrace goes to USB serial and the beaver restarts by itself.
  esp_task_wdt_config_t wdt = {.timeout_ms = 10000, .idle_core_mask = 0, .trigger_panic = true};
  if (esp_task_wdt_reconfigure(&wdt) != ESP_OK) esp_task_wdt_init(&wdt);
  enableLoopWDT();
  M5.begin(M5.config());
  M5.Display.setRotation(0);
  // The stock CoreS3 touch driver reads the FT6336 only while the AW9523-latched INT line
  // is low and clears that latch after an empty read, so a held finger can go unseen.
  // Poll the same chip with the same settings, without the INT gate.
  if (auto* stock = M5.Display.touch()) {
    static lgfx::Touch_FT5x06 polledTouch;
    auto cfg = stock->config();
    cfg.pin_int = -1;
    polledTouch.config(cfg);
    if (polledTouch.init()) {
      M5.Display.panel()->setTouch(&polledTouch);
      Serial.println("[bb] touch: polled FT6336");
    } else {
      Serial.println("[bb] touch: polled init failed, keeping stock driver");
    }
  }
  Serial.println("[bb] boot Busy Beaver");
  ui::begin();
  audio::begin();
  console::load(settings);
  net::begin(onConnection, onMessage, onSpeechFrame);
  net::configure(settings);
}

void loop() {
  const uint32_t soundNow = millis();
  serviceBeep(soundNow);
  needsYouChime.service(soundNow, true);
  doneChime.service(soundNow, false);
  // Probe: the longest gap between two loops (touch is read once per loop) and the paints per 5 s.
  static uint32_t lastLoop = millis(), worstGap = 0, windowStart = millis(), loops = 0;
  const uint32_t loopStart = millis();
  worstGap = std::max(worstGap, loopStart - lastLoop);
  lastLoop = loopStart;
  ++loops;
  if (loopStart - windowStart >= 5000) {
    Serial.printf("[bb] loops %lu in 5 s, worst gap %lu ms\n", (unsigned long)loops, (unsigned long)worstGap);
    loops = worstGap = 0;
    windowStart = loopStart;
  }
  if (console::poll(settings)) net::configure(settings);
  const uint32_t netStart = millis();
  net::poll();
  if (millis() - netStart > 40) Serial.printf("[bb] slow net::poll %lu ms\n", (unsigned long)(millis() - netStart));
  if (reconnectPending) net::reconnect();
  pruneSpeech();
  if (gesture.target == Target::Voice && audio::recordingAtCap()) finishVoice();

  M5.update();
  pollTouch(M5.getUpdateMsec());
  if (!cancelTurnPending && !audio::pollRecording(net::sendPcm)) clearGesture();
  if (cancelTurnPending) {
    cancelTurnPending = false;
    audio::discardRecording();
    if (socketUp) net::sendTurn("ptt_cancel", turn);
  }
  if (recoveryTapPending) {
    recoveryTapPending = false;
    audio::stopPlayback();
    if (socketUp) net::send("tap");
  }
  if (foodPagePending) {
    foodPagePending = false;
    if (socketUp) net::sendFoodPage(false);
  }
  pollSpeech();
  const uint32_t now = millis();
  if (speechCount || audio::recording()) ui::activity(now);
  ui::pollPower(now);
  const bool answered = paint(now) && touchDownMs && redrawnSinceTouch;
  ui::pollFedSound(board);
  if (answered) {
    Serial.printf("[bb] touch to screen %lu ms\n", (unsigned long)(millis() - touchDownMs));
    touchDownMs = 0;
  }
  delay(1);
}
