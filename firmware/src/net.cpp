#include "net.h"

#include <Preferences.h>

#include <ArduinoJson.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include <esp_random.h>
#include <lwip/sockets.h>
#include <mbedtls/md.h>
#include <mbedtls/platform_util.h>
#include <algorithm>
#include <atomic>
#include <memory>
#include <optional>
#include <vector>

namespace {

// Constant time: every byte is read whatever differs (the SDK's own constant-time compare is not linkable from C++).
bool sameBytes(const void* a, const void* b, size_t n) {
  const volatile uint8_t* x = static_cast<const volatile uint8_t*>(a);
  const volatile uint8_t* y = static_cast<const volatile uint8_t*>(b);
  uint8_t diff = 0;
  for (size_t i = 0; i < n; ++i) diff |= x[i] ^ y[i];
  return diff == 0;
}
constexpr uint32_t kWifiAttemptMs = 10000;
constexpr uint32_t kWifiRetryMs = 4000;
constexpr uint32_t kSocketRetryMs = 3000;
constexpr uint32_t kSocketFailoverMs = 60000;
// Finding the Mac by itself (Dec 3): the Mac's address changes with the Wi-Fi, and a beaver that only knew the old
// one needed a USB cable. When the saved address does not answer, the beaver asks the local network "where is the
// lab?" (a UDP broadcast on port 8789); each lab answers with its port, and the beaver keeps the one that proves it
// knows the secret. mDNS was tried first: the Mac heard the beaver, but the beaver never got the Mac's answers.
constexpr uint32_t kDiscoverAfterMs = 6000;  // the saved address gets this long first
constexpr uint32_t kDiscoverEveryMs = 8000;  // each backend found gets this long to connect and prove itself
// The public name gets longer: DNS, TLS and the proof over a slow phone hotspot can pass 8 s (Sol, Dec 15).
constexpr uint32_t kRemoteAttemptMs = 20000;
constexpr uint32_t kHandshakeMs = 5000;      // a backend that connects but never proves itself is dropped
constexpr size_t kTagBytes = 16;
constexpr size_t kTextTagBytes = 2 * kTagBytes;
constexpr uint16_t kRemotePort = 443;
constexpr uint32_t kSecureSetupSeconds = 4;
constexpr uint32_t kMacLookEveryMs = 20000;
constexpr uint32_t kMacLookMaxMs = 600000;
constexpr uint32_t kMacLookForMs = 600;

// DNS alone can outlast the 10 s loop watchdog. Each route has one setup slot. The worker owns its
// copy of the destination and the new client until it publishes Ready. Only the loop touches WebSockets.
struct ConnectJob {
  enum State { Idle, Running, Ready, Cancelled };
  std::atomic<State> state{Idle};
  char host[254];  // the saved LAN address can be longer than the public name
  uint16_t port;
  bool secure;
  std::unique_ptr<WiFiClient> client;

  void connect() {
    IPAddress address;
    if (!address.fromString(host) && WiFi.hostByName(host, address) != 1) return;
    if (state.load() == Cancelled) return;
    if (secure) {
      auto tls = std::make_unique<WiFiClientSecure>();
      tls->useBuiltinCACertBundle();
      tls->setHandshakeTimeout(kSecureSetupSeconds);
      tls->setConnectionTimeout(WEBSOCKETS_TCP_TIMEOUT);
      // Keep the original name for SNI and certificate verification even though DNS is already done.
      if (tls->connect(address, port, host, nullptr, nullptr, nullptr)) client = std::move(tls);
    } else {
      auto tcp = std::make_unique<WiFiClient>();
      if (tcp->connect(address, port, WEBSOCKETS_TCP_TIMEOUT)) client = std::move(tcp);
    }
  }

  static void run(void* arg) {
    auto& job = *static_cast<ConnectJob*>(arg);
    job.connect();  // failed clients are destroyed here, before a retry can allocate another
    State expected = Running;
    if (!job.state.compare_exchange_strong(expected, Ready)) {
      job.client.reset();  // Wi-Fi, destination or route changed during setup
      job.state.store(Idle);
    }
    vTaskDelete(nullptr);
  }

  bool start(const String& name, uint16_t number, bool ssl) {
    if (strlcpy(host, name.c_str(), sizeof(host)) >= sizeof(host)) return false;
    port = number;
    secure = ssl;
    state.store(Running);
    if (xTaskCreate(run, "bb-connect", secure ? 12288 : 4096, this, 1, nullptr) == pdPASS) return true;
    state.store(Idle);
    return false;
  }

  void cancel() {
    State expected = Running;
    if (!state.compare_exchange_strong(expected, Cancelled) && expected == Ready) {
      client.reset();
      state.store(Idle);
    }
  }
};

// The LAN and remote sockets prove the same secret independently. Only the active socket carries app traffic.
enum class Auth : uint8_t { None, Challenge, Welcome, Proved, Done };

// The library waits up to five seconds between partial reads/writes. Keep its
// handshake, framing and heartbeat, but never wait for TCP during a live turn.
class StreamingSocket : public WebSocketsClient {
 public:
  void start(const String& host, uint16_t port, bool secure) {
    if (_host == host && _port == port && _client.isSSL == secure) return;
    stop();
    if (host.isEmpty()) return;
    Serial.printf("[bb] WebSocket connecting to %s:%u%s\n", host.c_str(), port, secure ? " (remote)" : "");
    // ConnectJob supplies the verified client. Fail closed if the library's own dialer is ever used.
    if (secure) beginSslWithCA(host.c_str(), port, "/ws", "no certificate", "");
    else begin(host.c_str(), port, "/ws", "");
    _lastConnectionFail = millis() - kSocketRetryMs;
    enableHeartbeat(10000, 4000, 2);  // a phone hotspot drops a pong now and then
    onEvent([this](WStype_t type, uint8_t* data, size_t length) { socketEvent(type, data, length); });
  }

  void stop() {
    job.cancel();
    abortConnection();  // deletes the old client, including its TLS context, before any new setup
    _host = "";
  }

  const String& host() const { return _host; }
  uint16_t port() const { return _port; }
  bool poll();  // true once, after the server proof and a successful hello
  bool sendText(const String& message);

  bool sendMic(const uint8_t* pcm, size_t bytes) {
    if (_client.isSSL) return false;
    // A complete frame or its TCP suffix is still waiting. Drop this new
    // frame before writing its header, leaving room for ptt_end/cancel.
    if (txSize) return !failed;
    if (failed || !pcm || bytes > sizeof(tx) - WEBSOCKETS_MAX_HEADER_SIZE - kTagBytes ||
        !clientIsConnected(&_client)) return false;
    // A dropped chunk never consumes a counter. Mask the tag and PCM as one WebSocket payload (Dec 15).
    uint8_t tag[32];
    if (!frameMac('d', 'b', sent, pcm, bytes, tag)) return false;
    uint8_t mask[4];
    esp_fill_random(mask, sizeof(mask));
    txSize = createHeader(tx, WSop_binary, kTagBytes + bytes, true, mask, true);
    for (size_t i = 0; i < kTagBytes + bytes; ++i) {
      tx[txSize + i] = (i < kTagBytes ? tag[i] : pcm[i - kTagBytes]) ^ mask[i % sizeof(mask)];
    }
    txSize += kTagBytes + bytes;
    ++sent;
    txProgress = millis();
    flushWrites();
    return !failed;
  }

  void abortConnection() {
    clientDisconnect(&_client, nullptr);
  }

 private:
  void clearBuffers() {
    mbedtls_md_free(&mac);
    line = "";
    payload.reset();
    payloadRead = 0;
    headerRead = 0;
    txSize = 0;
    failed = false;
  }

  ConnectJob job;
  String line;
  Auth auth = Auth::None;
  uint32_t connectedAt = 0;
  String serverNonce, deviceNonce, authOut;
  mbedtls_md_context_t mac{};
  uint64_t sent = 0, received = 0;
  bool closePending = false;
  void handshake(const uint8_t* payload, size_t length);
  bool startSession();
  bool frameMac(uint8_t direction, uint8_t kind, uint64_t counter, const uint8_t* data, size_t bytes, uint8_t* out);
  bool verifyFrame(bool text, uint8_t*& data, size_t& bytes);
  const char* path() const { return job.secure ? "wss" : "lan"; }  // bound into both proofs
  void socketEvent(WStype_t type, uint8_t* payload, size_t length);

  // Only the single LAN socket uses this buffer. TLS always writes via WiFiClientSecure.
  inline static uint8_t tx[4096];  // One 100 ms mic frame (3,200 bytes) and control messages.
  static_assert(3200 + kTagBytes + WEBSOCKETS_MAX_HEADER_SIZE <= sizeof(tx));
  size_t txSize = 0;
  uint32_t txProgress = 0;
  bool failed = false;

  void pollConnect() {
    const auto state = job.state.load();
    if (state == ConnectJob::Idle) {
      if (millis() - _lastConnectionFail < kSocketRetryMs || job.start(_host, _port, _client.isSSL)) return;
    } else if (state == ConnectJob::Ready) {
      _client.tcp = job.client.release();
      job.state.store(ConnectJob::Idle);
      if (_client.tcp) {
        if (_client.isSSL) _client.ssl = static_cast<WiFiClientSecure*>(_client.tcp);
        connectedCb();  // WebSocket HTTP upgrade, with the original Host header
        return;
      }
    } else {
      return;
    }
    connectFailedCb();
    _lastConnectionFail = millis();
  }

  void pollFrames() {
    flushWrites();
    if (!failed && _client.status == WSC_CONNECTED) {
      if (clientIsConnected(&_client)) {
        readFrame();
        if (!failed && _client.status == WSC_CONNECTED) {
          handleHBPing();
          handleHBTimeout(&_client);
        }
      }
    } else if (!failed && clientIsConnected(&_client)) {
      readUpgrade();
    } else if (!failed) {
      pollConnect();
    }
    if (failed) abortConnection();
  }

  // readStringUntil can wait again for each byte. A slow LAN candidate must not stall the live socket.
  void readUpgrade() {
    if (millis() - _lastHeaderSent >= WEBSOCKETS_TCP_TIMEOUT) {
      failed = true;
      return;
    }
    int left = std::min(256, _client.tcp->available());
    while (left-- > 0) {
      const int c = _client.tcp->read();
      if (c < 0) return;
      if (c == '\n') {
        handleHeader(&_client, &line);
        line = "";
        return;
      }
      if (line.length() >= 1024 || !line.concat(static_cast<char>(c))) {
        failed = true;
        return;
      }
    }
  }

  void flushWrites() {
    if (_client.isSSL || !txSize || failed || !_client.tcp) return;
    const ssize_t n = lwip_send(_client.tcp->fd(), tx, txSize, MSG_DONTWAIT);
    if (n > 0) {
      txSize -= n;
      memmove(tx, tx + n, txSize);
      txProgress = millis();
    } else if (n == 0 || (errno != EAGAIN && errno != EWOULDBLOCK &&
                          errno != ENOBUFS && errno != ENOMEM) ||
               millis() - txProgress >= WEBSOCKETS_TCP_TIMEOUT) {
      failed = true;
    }
  }

  size_t write(WSclient_t*, uint8_t* data, size_t size) override {
    if (_client.isSSL) {
      if (!failed && _client.ssl && _client.ssl->write(data, size) == size) return size;
      failed = true;
      return 0;
    }
    if (failed || size > sizeof(tx) - txSize) {
      failed = true;  // Never send another frame behind an incomplete one.
      return 0;
    }
    if (!txSize) txProgress = millis();
    memcpy(tx + txSize, data, size);
    txSize += size;
    flushWrites();
    return failed ? 0 : size;
  }

  uint8_t header[4];  // Unmasked server frame, with a 16-bit length at most.
  size_t headerRead = 0;
  std::unique_ptr<uint8_t, decltype(&free)> payload{nullptr, free};
  size_t payloadRead = 0;
  uint32_t rxProgress = 0;

  bool readAvailable(uint8_t* buffer, size_t size, size_t& filled) {
    if (filled < size) {
      // Secure reads return -1 even when the next TLS record simply hasn't arrived yet.
      const int n = _client.isSSL && _client.tcp->available() <= 0
                        ? 0 : _client.tcp->read(buffer + filled, size - filled);
      if (n > 0) {
        filled += n;
        rxProgress = millis();
      } else if (n < 0 || (headerRead && millis() - rxProgress >= WEBSOCKETS_TCP_TIMEOUT)) {
        failed = true;
      }
    }
    return filled == size;
  }

  void readFrame() {
    if (headerRead < 2 && !readAvailable(header, 2, headerRead)) return;
    size_t length = header[1] & 0x7f;
    if ((header[1] & 0x80) || length == 127) {  // Invalid server mask or > 64 KiB.
      failed = true;
      return;
    }
    if (length == 126) {
      if (!readAvailable(header, 4, headerRead)) return;
      length = (header[2] << 8) | header[3];
    }
    if (length) {
      // A second socket proving itself needs only a challenge and welcome. Don't let an
      // unauthenticated LAN responder reserve a whole board's worth of memory alongside TLS.
      // Keep the full 15 KiB for the board. Only the wire buffer needs space for its tag (Dec 15).
      const size_t tag = (header[0] & 0x0f) == WSop_text ? kTextTagBytes : kTagBytes;
      if (length > (auth == Auth::Done ? WEBSOCKETS_MAX_DATA_SIZE + tag : 1024)) {
        failed = true;
        return;
      }
      if (!payload) {
        payload.reset(static_cast<uint8_t*>(malloc(length + 1)));  // Dispatcher appends NUL.
      }
      if (!payload) {
        failed = true;
        return;
      }
      if (!readAvailable(payload.get(), length, payloadRead)) return;
    }
    auto& decoded = _client.cWsHeaderDecode;
    decoded.fin = (header[0] & 0x80) != 0;
    decoded.opCode = static_cast<WSopcode_t>(header[0] & 0x0f);
    decoded.mask = false;
    decoded.payloadLen = length;
    headerRead = payloadRead = 0;
    handleWebsocketPayloadCb(&_client, true, payload.release());
  }
};

const Settings* settings = nullptr;
net::ConnectionHandler onConnection;
net::MessageHandler onMessage;
net::SpeechFrameHandler onSpeechFrame;
bool wifiUp = false;
bool disconnectPending = false;
// Lab firmware: the walk starts at the network that worked last (kept in NVS), so a reconnect does not first try
// every other saved network (seven of them take about two minutes).
size_t firstNetwork = 0;   // where each walk starts
size_t attempts = 0;       // other networks tried in this walk
// The first join right after boot often fails once (reason 2, auth expired): the network that worked last gets a
// few tries before the walk moves on to the others.
constexpr size_t kFirstTries = 3;
size_t firstTries = 0;
size_t currentNetwork = 0; // the one being joined
// A whole walk of the saved networks ended without joining any (wrong password, out of range, 5 GHz only): the screen
// says so while it keeps trying. A walk that switched networks because the Mac did not answer joined one: not this.
bool joinedInWalk = false;
bool walkFailed = false;
Preferences netPrefs;

void rememberNetwork(size_t index) {
  firstNetwork = index;
  if (netPrefs.begin("bbnet", false)) {
    if (netPrefs.getUChar("last", 255) != index) netPrefs.putUChar("last", static_cast<uint8_t>(index));
    netPrefs.end();
  }
}

size_t savedNetwork(size_t count) {
  uint8_t last = 255;
  if (netPrefs.begin("bbnet", true)) {
    last = netPrefs.getUChar("last", 255);
    netPrefs.end();
  }
  return last < count ? last : 0;
}
uint32_t wifiStepAt = 0;
uint32_t wifiWaitMs = 0;
std::optional<uint32_t> socketWaitAt;
StreamingSocket lan, remote;
StreamingSocket* active = nullptr;
String remoteName;

// DNS host labels only. Check the full JSON string, including any embedded NUL.
bool validRemote(const char* host, size_t length) {
  if (!length || length > 200) return false;
  size_t label = 0;
  bool numeric = true;
  for (size_t i = 0; i < length; ++i) {
    const char c = host[i];
    if (c == '.') {
      if (!label || host[i - 1] == '-') return false;
      label = 0;
      numeric = true;
    } else {
      if (c == '-' && !label) return false;
      if (!(isalnum(static_cast<unsigned char>(c)) || c == '-') || ++label > 63) return false;
      if (c < '0' || c > '9') numeric = false;
    }
  }
  return label && !numeric && host[length - 1] != '-';
}

struct Backend {
  String host;
  uint16_t port = 0;
};
Backend savedLan;
std::vector<Backend> found;  // backends seen on this network, tried in turn
size_t foundNext = 0;
enum class Phase { Saved, Listening, Candidate, Remote };
Phase phase = Phase::Saved;
uint32_t nextStepAt = 0;
uint32_t macLookEvery = kMacLookEveryMs;
WiFiUDP probe;
constexpr uint16_t kProbePort = 8789;

// The secret never crosses the Wi-Fi (Dec 3; it used to ride in the URL, readable by anyone on the network, and a
// found backend could be anyone's). The backend sends a random challenge, the beaver answers with an HMAC of it
// under the secret, and the backend answers with its own: each side proves it knows the secret, neither sends it.
String toHex(const uint8_t* bytes, size_t count) {
  constexpr char digits[] = "0123456789abcdef";
  String out;
  out.reserve(2 * count);
  for (size_t i = 0; i < count; ++i) {
    out += digits[bytes[i] >> 4];
    out += digits[bytes[i] & 15];
  }
  return out;
}

bool hmacSha256(const String& key, const String& message, uint8_t* out) {
  return !message.isEmpty() &&
         mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), reinterpret_cast<const uint8_t*>(key.c_str()),
                         key.length(), reinterpret_cast<const uint8_t*>(message.c_str()), message.length(), out) == 0;
}

String hmacHex(const String& key, const String& message) {
  uint8_t out[32];
  return hmacSha256(key, message, out) ? toHex(out, sizeof(out)) : String();
}

bool StreamingSocket::startSession() {
  // Each socket keeps its own keyed HMAC while a LAN candidate and WSS overlap (Dec 15).
  uint8_t key[32];
  sent = received = 0;
  mbedtls_md_init(&mac);
  const bool ok = hmacSha256(settings->secret, String("session:") + path() + ":" + serverNonce + ":" + deviceNonce, key) &&
                  mbedtls_md_setup(&mac, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 1) == 0 &&
                  mbedtls_md_hmac_starts(&mac, key, sizeof(key)) == 0;
  mbedtls_platform_zeroize(key, sizeof(key));
  return ok;
}

bool StreamingSocket::frameMac(uint8_t direction, uint8_t kind, uint64_t counter,
                               const uint8_t* data, size_t bytes, uint8_t* out) {
  uint8_t prefix[10] = {direction, kind};
  for (int i = 9; i >= 2; --i) {
    prefix[i] = static_cast<uint8_t>(counter);
    counter >>= 8;
  }
  // Hash in two parts so a full board or mic chunk never needs a second buffer.
  return mbedtls_md_hmac_reset(&mac) == 0 &&
         mbedtls_md_hmac_update(&mac, prefix, sizeof(prefix)) == 0 &&
         mbedtls_md_hmac_update(&mac, data, bytes) == 0 &&
         mbedtls_md_hmac_finish(&mac, out) == 0;
}

bool StreamingSocket::sendText(const String& message) {
  uint8_t tag[32];
  if (message.isEmpty() || !frameMac('d', 't', sent, reinterpret_cast<const uint8_t*>(message.c_str()),
                                     message.length(), tag)) return false;
  String wire = toHex(tag, kTagBytes);
  if (wire.length() != kTextTagBytes || !wire.concat(message) || !sendTXT(wire)) return false;
  ++sent;
  return true;
}

bool StreamingSocket::verifyFrame(bool text, uint8_t*& data, size_t& bytes) {
  const size_t size = text ? kTextTagBytes : kTagBytes;
  uint8_t tag[32];
  if (bytes < size || !frameMac('s', text ? 't' : 'b', received, data + size, bytes - size, tag)) return false;
  if (text) {
    const String hex = toHex(tag, kTagBytes);
    if (hex.length() != size || !sameBytes(data, hex.c_str(), size)) return false;
  } else if (!sameBytes(data, tag, size)) {
    return false;
  }
  ++received;
  data += size;
  bytes -= size;
  return true;
}

void stopLooking() {
  if (phase == Phase::Listening) probe.stop();
  phase = Phase::Saved;
  found.clear();
  foundNext = 0;
}

void trySaved(uint32_t now) {
  stopLooking();
  remote.stop();
  lan.start(savedLan.host, savedLan.port, false);
  nextStepAt = now + (savedLan.host.isEmpty() ? 0 : kDiscoverAfterMs);
}

void discover(uint32_t now) {
  found.clear();
  foundNext = 0;
  phase = Phase::Listening;
  nextStepAt = now;
  if (!probe.begin(kProbePort + 1)) return;
  probe.beginPacket(WiFi.broadcastIP(), kProbePort);
  probe.print("busy-beaver?");
  probe.endPacket();
  nextStepAt += kMacLookForMs;
}

void readAnswer() {
  if (!probe.parsePacket()) return;
  char reply[48] = {0};
  probe.read(reply, sizeof(reply) - 1);
  unsigned port = 0;
  if (sscanf(reply, "busy-beaver-server %u", &port) != 1 || !port || port > UINT16_MAX) return;
  const Backend next{probe.remoteIP().toString(), static_cast<uint16_t>(port)};
  for (const auto& b : found) {
    if (b.host == next.host && b.port == next.port) return;
  }
  found.push_back(next);
}

// Offline: saved address, all distinct UDP answers, then WSS. Online over WSS: run the same
// discovery and LAN proof alongside it. A reply to a broadcast is never enough to switch.
void advanceSearch(uint32_t now) {
  if (active == &lan) return;
  const bool due = static_cast<int32_t>(now - nextStepAt) >= 0;
  if (phase == Phase::Listening) {
    readAnswer();
    if (!due && found.size() < 4) return;
    probe.stop();
  } else if (!due) {
    return;
  } else if (phase == Phase::Remote && !active && !savedLan.host.isEmpty()) {
    trySaved(now);
    return;
  } else if (phase != Phase::Candidate || (foundNext == found.size() && !active && remoteName.isEmpty())) {
    discover(now);
    return;
  }

  if (foundNext < found.size()) {
    const auto& next = found[foundNext++];
    if (!active) remote.stop();
    lan.start(next.host, next.port, false);
    phase = Phase::Candidate;
    nextStepAt = now + kDiscoverEveryMs;
  } else if (active == &remote) {
    lan.stop();
    // As in the hosted firmware, only an unusable responder increases the interval.
    if (!found.empty()) macLookEvery = std::min(macLookEvery * 2, kMacLookMaxMs);
    phase = Phase::Remote;
    nextStepAt = now + macLookEvery;
  } else if (!remoteName.isEmpty()) {
    lan.stop();
    remote.start(remoteName, kRemotePort, true);
    phase = Phase::Remote;
    nextStepAt = now + kRemoteAttemptMs;
  } else {
    // LAN only, no replies. Keep retrying the last address until the next broadcast.
    phase = Phase::Saved;
    nextStepAt = now + kDiscoverEveryMs;
  }
}

// The address that worked, for the next start (the same "backend" entry the USB console writes).
void rememberBackend() {
  if (savedLan.host == lan.host() && savedLan.port == lan.port()) return;
  savedLan = {lan.host(), lan.port()};
  Preferences store;
  if (!store.begin("busy-beaver", false)) return;
  const String value = savedLan.host + ":" + String(savedLan.port);
  if (store.getString("backend", "") != value && store.putString("backend", value)) {
    Serial.printf("[bb] backend found and saved: %s\n", value.c_str());
  }
  store.end();
}

void StreamingSocket::handshake(const uint8_t* payload, size_t length) {
  JsonDocument doc;
  if (!length || deserializeJson(doc, payload, length)) return;
  const String type = doc["type"] | "";
  if (auth == Auth::Challenge && type == "challenge") {
    serverNonce = doc["nonce"] | "";
    if (serverNonce.length() < 16 || serverNonce.length() > 64) return;
    uint8_t raw[16];
    esp_fill_random(raw, sizeof(raw));
    deviceNonce = toHex(raw, sizeof(raw));
    JsonDocument out;
    out["type"] = "auth";
    out["nonce"] = deviceNonce;
    // The proof names its path (Dec 15, away mode): a handshake on the LAN cannot be relayed to the Mac's public
    // name, or the other way round, by someone in the middle of an untrusted network.
    out["proof"] = hmacHex(settings->secret, String("device:") + path() + ":" + serverNonce + ":" + deviceNonce);
    authOut = "";
    serializeJson(out, authOut);
    auth = Auth::Welcome;
  } else if (auth == Auth::Welcome && type == "welcome") {
    const JsonString proof = doc["proof"].as<JsonString>();
    const String expect = hmacHex(settings->secret, String("server:") + path() + ":" + deviceNonce + ":" + serverNonce);
    if (proof.size() == 64 && expect.length() == 64 &&
        sameBytes(proof.c_str(), expect.c_str(), 64) && startSession()) {
      auth = Auth::Proved;
    } else {
      Serial.println("[bb] this backend does not know the secret: not trusted");
      auth = Auth::None;
      closePending = true;
    }
  }
}

void StreamingSocket::socketEvent(WStype_t type, uint8_t* payload, size_t length) {
  switch (type) {
    case WStype_CONNECTED:
      auth = Auth::Challenge;  // nothing is trusted, and no hello goes out, until both sides proved the secret
      connectedAt = millis();
      break;
    case WStype_DISCONNECTED:
      clearBuffers();
      closePending = false;
      auth = Auth::None;
      authOut = "";
      if (active == this) {
        active = nullptr;
        net::pttTargets = false;  // the next service says again whether it takes targeted holds
        net::cardQueue = false;
        Serial.println("[bb] WebSocket disconnected");
        disconnectPending = true;
      }
      break;
    case WStype_TEXT:
      if (active == this) {
        if (!verifyFrame(true, payload, length)) {
          closePending = true;
          break;
        }
        onMessage(payload, length);
      } else {
        handshake(payload, length);
      }
      break;
    case WStype_BIN: {
      if (active != this) break;
      if (!verifyFrame(false, payload, length) || length <= sizeof(uint32_t) || length % 2 != 0) {
        closePending = true;  // A broken stream cannot be acknowledged as fully heard.
        break;
      }
      uint32_t id;
      memcpy(&id, payload, sizeof(id));  // ESP32-S3 and wire IDs are both little-endian.
      onSpeechFrame(id, payload + sizeof(id), length - sizeof(id));
      break;
    }
    case WStype_FRAGMENT_TEXT_START:
    case WStype_FRAGMENT_BIN_START:
    case WStype_FRAGMENT:
    case WStype_FRAGMENT_FIN:
      // The server sends each JSON message or PCM chunk in one WebSocket frame.
      closePending = true;
      break;
    case WStype_ERROR:
      Serial.println("[bb] WebSocket error");
      break;
    default:
      break;
  }
}

bool StreamingSocket::poll() {
  if (_host.isEmpty()) return false;
  if ((auth == Auth::Challenge || auth == Auth::Welcome) && millis() - connectedAt >= kHandshakeMs) {
    Serial.println("[bb] this backend did not prove itself in time");
    abortConnection();
    return false;
  }
  pollFrames();
  if (closePending) abortConnection();
  if (!authOut.isEmpty()) {  // the beaver's proof, sent outside the socket's own callback
    if (!sendTXT(authOut)) abortConnection();
    authOut = "";
  }
  if (auth != Auth::Proved) return false;
  if (!sendText(R"({"type":"hello","stream":true,"board":true})")) {
    abortConnection();
    return false;
  }
  auth = Auth::Done;
  return true;
}

void useConnection(StreamingSocket& socket) {
  active = &socket;
  net::pttTargets = false;  // this socket's own board says again whether its service takes targeted holds
  net::cardQueue = false;
  socketWaitAt.reset();
  stopLooking();
  if (active == &lan) {
    // The new LAN socket itself proved the secret and sent hello. Retire WSS without a false offline event.
    remote.stop();
    rememberBackend();
    macLookEvery = kMacLookEveryMs;
    Serial.println("[bb] WebSocket connected (LAN)");
  } else {
    phase = Phase::Remote;
    nextStepAt = millis() + macLookEvery;
    Serial.println("[bb] WebSocket connected (remote)");
  }
  onConnection(true);
}

void resetWifiSession() {
  lan.stop();
  remote.stop();
  stopLooking();
  macLookEvery = kMacLookEveryMs;
  socketWaitAt.reset();
  wifiUp = false;
  wifiWaitMs = 0;
}

void tryWifi(uint32_t now) {
  if (settings->networks.empty() || now - wifiStepAt < wifiWaitMs) return;
  wifiStepAt = now;
  WiFi.disconnect(false, false, 1000);
  const size_t count = settings->networks.size();
  if (firstTries < kFirstTries) {
    currentNetwork = firstNetwork;
    ++firstTries;
  } else if (attempts + 1 >= count) {
    attempts = 0;
    firstTries = 0;
    wifiWaitMs = kWifiRetryMs;
    walkFailed = !joinedInWalk;
    joinedInWalk = false;
    Serial.println("[bb] Wi-Fi list exhausted, retrying");
    return;
  } else {
    currentNetwork = (firstNetwork + 1 + attempts++) % count;
  }
  const auto& network = settings->networks[currentNetwork];
  Serial.printf("[bb] Wi-Fi trying network %u/%u\n", static_cast<unsigned>(currentNetwork + 1),
                static_cast<unsigned>(count));
  WiFi.begin(network.ssid.c_str(), network.password.c_str());
  wifiWaitMs = kWifiAttemptMs;
}

bool sendJson(const char* type, JsonDocument& doc) {
  auto* socket = active;
  if (!socket || WiFi.status() != WL_CONNECTED) return false;
  doc["type"] = type;
  String message;
  serializeJson(doc, message);
  if (doc.overflowed() || message.length() != measureJson(doc) || !socket->sendText(message)) {
    Serial.printf("[bb] WebSocket send failed (%s)\n", type);
    socket->abortConnection();
    return false;
  }
  return true;
}
}  // namespace

void net::begin(ConnectionHandler connectionHandler, MessageHandler messageHandler,
                SpeechFrameHandler speechFrameHandler) {
  onConnection = connectionHandler;
  onMessage = messageHandler;
  onSpeechFrame = speechFrameHandler;
  Preferences store;
  if (store.begin("busy-beaver", true)) {
    const String saved = store.getString("remote", "");
    if (validRemote(saved.c_str(), saved.length())) remoteName = saved;
    store.end();
  }
  WiFi.persistent(false);
  // The name routers and apps like Google Home show for the beaver (not esp32s3-XXXXXX). Hostnames take no spaces,
  // and it has to be set before the Wi-Fi interface starts.
  WiFi.setHostname("Busy-Beaver");
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(false);
  // No Wi-Fi power save: in modem sleep the radio misses multicast between beacons, so the Mac's answer to "where is
  // the lab?" (mDNS) never arrived while the Mac heard the beaver fine (Dec 3). The beaver lives on USB power.
  WiFi.setSleep(false);
  // Say why a join failed (201 = network not found on 2.4 GHz, 15 or 204 = wrong password).
  WiFi.onEvent([](WiFiEvent_t, WiFiEventInfo_t info) {
    const uint8_t reason = info.wifi_sta_disconnected.reason;
    if (reason != WIFI_REASON_ASSOC_LEAVE) Serial.printf("[bb] Wi-Fi join failed, reason %u\n", reason);
  }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
}

void net::scanWifi() {
  resetWifiSession();
  WiFi.disconnect(false, false, 1000);
  const int count = WiFi.scanNetworks();
  Serial.printf("[bb] %d network(s) visible on 2.4 GHz\n", count);
  for (int i = 0; i < count; ++i) {
    // Security: 3 = WPA2, 4 = WPA/WPA2, 6 = WPA3, 7 = WPA2/WPA3.
    Serial.printf("[bb] \"%s\" signal %d dBm, channel %d, security %d\n", WiFi.SSID(i).c_str(),
                  static_cast<int>(WiFi.RSSI(i)), static_cast<int>(WiFi.channel(i)),
                  static_cast<int>(WiFi.encryptionType(i)));
  }
  WiFi.scanDelete();
}

void net::configure(const Settings& current) {
  resetWifiSession();
  settings = &current;
  WiFi.disconnect(false, false, 1000);
  firstNetwork = savedNetwork(settings->networks.size());
  attempts = 0;
  firstTries = 0;
  savedLan = {settings->host, settings->port};
  joinedInWalk = walkFailed = false;  // new settings: a fresh walk
  if (settings->networks.empty()) Serial.println("[bb] no Wi-Fi networks configured");
  if (settings->secret.isEmpty()) Serial.println("[bb] set the secret on USB serial");
  if (settings->host.isEmpty()) Serial.println("[bb] no backend saved: the beaver will look for the Mac on the network");
}

void net::reconnect() {
  if (active) active->abortConnection();
}

net::Trouble net::trouble() {
  if (!settings || settings->networks.empty()) return Trouble::NoWifi;
  if (!wifiUp && walkFailed) return Trouble::WifiFailed;
  if (settings->secret.isEmpty()) return Trouble::NoSecret;
  return Trouble::None;
}

bool net::wifiConnected() { return wifiUp; }

const String& net::remoteHost() { return remoteName; }
bool net::remoteConnected() { return active == &remote; }

bool net::onLan() { return active == &lan; }

bool net::setRemote(const char* host, size_t length) {
  if (!host || (length && !validRemote(host, length))) {
    Serial.println("[bb] expected a hostname of up to 200 characters");
    return false;
  }
  if (remoteName == host) return true;
  Preferences store;
  const bool saved = store.begin("busy-beaver", false) &&
                     (length ? store.putString("remote", host) == length : store.remove("remote"));
  store.end();
  if (!saved) {
    Serial.println("[bb] remote NVS write failed");
    return false;
  }
  remoteName = host;
  return true;
}

void net::poll() {
  // A board can change this setting inside the WebSocket callback. Do any teardown outside it.
  if (!remote.host().isEmpty() && remote.host() != remoteName) {
    remote.stop();
    if (!disconnectPending) trySaved(millis());
  }
  // sendTXT/sendBIN can discover a lost connection inside a mic or playback callback.
  // Let that caller finish using its buffers before the application clears the session.
  if (disconnectPending) {
    disconnectPending = false;
    onConnection(false);
    if (wifiUp) trySaved(millis());
  }

  if (WiFi.status() != WL_CONNECTED) {
    if (wifiUp) {
      Serial.println("[bb] Wi-Fi disconnected");
      resetWifiSession();
      joinedInWalk = false;  // the walk that follows starts from nothing joined
    }
    tryWifi(millis());
    return;
  }

  if (!wifiUp) {
    wifiUp = true;
    joinedInWalk = true;
    walkFailed = false;
    attempts = 0;  // a later drop starts again from this network
    firstTries = 0;
    rememberNetwork(currentNetwork);
    Serial.printf("[bb] Wi-Fi connected, IP %s\n", WiFi.localIP().toString().c_str());
    trySaved(millis());
  }
  if (settings->secret.isEmpty()) return;
  advanceSearch(millis());
  if (!active && !socketWaitAt && (!lan.host().isEmpty() || !remote.host().isEmpty())) socketWaitAt = millis();
  if (remote.poll()) useConnection(remote);
  if (!disconnectPending && lan.poll()) useConnection(lan);
  if (disconnectPending) {
    disconnectPending = false;
    onConnection(false);
    trySaved(millis());
  }

  if (settings->networks.size() > 1 && socketWaitAt &&
      millis() - *socketWaitAt >= kSocketFailoverMs) {
    Serial.println("[bb] WebSocket timeout, switching Wi-Fi network");
    resetWifiSession();
    firstTries = kFirstTries;  // the backend is not reachable on this one: go straight to the other networks
    attempts = 0;
    tryWifi(millis());
  }
}

bool net::send(const char* type, const int64_t* id, const String* total) {
  JsonDocument doc;
  if (id) doc["id"] = *id;
  if (total) doc["total"] = *total;
  return sendJson(type, doc);
}

bool net::sendChoice(const char* id, int index, const char* method) {
  JsonDocument doc;
  doc["id"] = id;
  doc["index"] = index;
  if (method && *method) doc["method"] = method;
  return sendJson("choose", doc);
}

bool net::sendFoodPage(bool tap, bool refresh) {
  JsonDocument doc;
  doc["tap"] = tap;
  doc["refresh"] = refresh;
  return sendJson("food_page", doc);
}

bool net::sendOpenRow(const char* key) {
  JsonDocument doc;
  doc["key"] = key;
  return sendJson("open_row", doc);
}

bool net::sendRowTarget(const char* key) {
  if (remoteConnected()) return false;  // targets the next microphone turn only
  JsonDocument doc;
  doc["key"] = key;
  return sendJson("row_target", doc);
}

bool net::sendTaskAgent(const char* agent) {
  if (remoteConnected()) return false;  // likewise, the next spoken task
  JsonDocument doc;
  doc["agent"] = agent;
  return sendJson("task_agent", doc);
}

bool net::sendCard(const char* type, const char* id) {
  JsonDocument doc;
  doc["id"] = id;
  return sendJson(type, doc);
}

bool net::sendClearRow(const char* key, uint32_t wait) {
  JsonDocument doc;
  doc["key"] = key;
  doc["wait"] = wait;  // the row as the panel showed it: the lab hides a "needs you" row only if it is still that one
  return sendJson("clear_row", doc);
}

bool net::sendSuggestion(const char* key, uint32_t wait) {
  JsonDocument doc;
  doc["key"] = key;
  doc["wait"] = wait;  // the lab supplies the stored reply only if this wait is still current
  return sendJson("send_suggestion", doc);
}

bool net::pttTargets = false;
bool net::cardQueue = false;

bool net::sendCardHold(bool on) {
  JsonDocument doc;
  doc["on"] = on;
  return sendJson("card_hold", doc);
}

bool net::startTurn(uint32_t turn, const char* origin, const String& card) {
  JsonDocument doc;
  doc["turn"] = turn;
  if (origin && pttTargets) doc["origin"] = origin;
  if (!card.isEmpty() && pttTargets) doc["card_id"] = card;
  return sendJson("ptt_start", doc);
}

bool net::sendTurn(const char* type, uint32_t turn) {
  JsonDocument doc;
  doc["turn"] = turn;
  return sendJson(type, doc);
}

bool net::sendPcm(const uint8_t* pcm, size_t bytes) {
  if (active != &lan || WiFi.status() != WL_CONNECTED) return false;
  if (lan.sendMic(pcm, bytes)) return true;
  lan.abortConnection();
  return false;
}
