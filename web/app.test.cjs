const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const app = readFileSync(join(__dirname, "app.js"), "utf8");
const html = readFileSync(join(__dirname, "index.html"), "utf8");
const settle = () => new Promise((resolve) => setImmediate(resolve));
const hello = { type: "hello", stream: true };
const cart = {
  store: "Demo Taqueria", items: ["1× Squash & pinto bean burrito", "1× Horchata"],
  items_count: 2, total: "$21.39", eta: "30–40 min",
};

function dispatch(target, type, fields = {}) {
  target.dispatchEvent(Object.assign(new Event(type, { cancelable: true }), fields));
}

class Element extends EventTarget {
  attributes = new Map();
  children = [];
  dataset = {};
  style = new Map();
  captured = null;

  constructor() {
    super();
    this.style.setProperty = this.style.set.bind(this.style);
  }

  getBoundingClientRect() { return { left: 0, top: 0, right: 50, bottom: 50 }; }
  get textContent() { return this.children.map((child) => child.textContent ?? child).join(""); }
  set textContent(text) { this.children = [text]; }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes.set(name, value); }
  toggleAttribute(name, on) { if (on) this.attributes.set(name, ""); else this.attributes.delete(name); }
  setPointerCapture(id) { this.captured = id; }
  hasPointerCapture(id) { return this.captured === id; }
  releasePointerCapture() { this.captured = null; }
}

function browser({ failure, failedIds = [1], stallAt, holdPlayback = false, sampleRate = 48000,
  audioState = "running" } = {}) {
  const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)]
    .map(([, id]) => [id, new Element()]));
  const byId = (id) => elements.get(id);
  const order = byId("order");
  const talk = byId("talk");
  const faceColors = new Set();
  byId("face").getContext = () => ({
    fillRect(x, y, width, height) {
      if (x === 0 && y === 0 && width === 64 && height === 48) faceColors.clear();
      faceColors.add(this.fillStyle);
    },
  });
  const window = Object.assign(new EventTarget(), { scrollTo() {} });
  const classes = new Set();
  let hit = () => order;
  const document = Object.assign(new EventTarget(), {
    currentScript: { src: "http://localhost/app.js" },
    documentElement: { classList: {
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
    } },
    hidden: false,
    elementFromPoint: (x, y) => hit(x, y),
    getElementById: byId,
    createElement: () => new Element(),
  });

  let now = 0;
  let frameId = 0;
  let timerId = 0;
  const frames = new Map();
  const timers = new Map();
  const sent = [];
  const requested = [];
  const uploads = [];
  const aborted = [];
  const stopped = [];
  const sources = [];
  const chimes = [];
  let micStops = 0;
  const failedPaths = new Set(failedIds.map((id) => `/tts/${id}.wav`));
  function stall(path, signal) {
    return new Promise((_, reject) => signal.addEventListener("abort", () => {
      aborted.push(path);
      reject(signal.reason);
    }, { once: true }));
  }
  let connection;
  class WebSocket extends EventTarget {
    static OPEN = 1;
    readyState = 0;
    constructor() { super(); connection = this; }
    send(data) {
      assert.equal(this.readyState, WebSocket.OPEN);
      sent.push(typeof data === "string" ? JSON.parse(data) : Buffer.from(data));
    }
    close() { this.readyState = 3; }
  }
  class AudioContext extends EventTarget {
    state = audioState;
    runningSince = this.state === "running" ? now : null;
    sampleRate = sampleRate;
    audioWorklet = { addModule: async () => {} };
    get currentTime() { return this.runningSince === null ? 0 : (now - this.runningSince) / 1000; }
    async resume() {
      this.runningSince ??= now;
      this.state = "running";
      dispatch(this, "statechange");
    }
    async decodeAudioData(path) { return { path, duration: 0.25 }; }
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createOscillator() {
      const chime = {};
      chimes.push(chime);
      return Object.assign(new EventTarget(), {
        frequency: { setValueAtTime() {}, exponentialRampToValueAtTime() {} },
        connect() {},
        disconnect() {},
        start: (when) => { chime.start = when; },
        stop: (when = this.currentTime) => { chime.stop = when; },
      });
    }
    createGain() {
      return {
        gain: { setValueAtTime() {}, linearRampToValueAtTime() {} },
        connect() {},
        disconnect() {},
      };
    }
    createBuffer(channels, length, rate) {
      assert.equal(channels, 1);
      const samples = new Float32Array(length);
      return { sampleRate: rate, duration: length / rate, getChannelData: () => samples };
    }
    createBufferSource() {
      const source = new EventTarget();
      source.connect = source.disconnect = () => {};
      source.start = (when = this.currentTime) => {
        if (failure === "playback" && failedPaths.has(source.buffer.path)) throw new Error("Playback failed");
        source.when = when;
        sources.push(source);
        if (!holdPlayback) queueMicrotask(() => dispatch(source, "ended"));
      };
      source.stop = () => {
        stopped.push(source.buffer.path ?? source.buffer);
        queueMicrotask(() => dispatch(source, "ended"));
      };
      return source;
    }
  }
  // Connect the page and its real worklet through asynchronous message ports.
  let processor;
  class AudioWorkletNode extends EventTarget {
    constructor() {
      super();
      let recorder;
      this.port = {
        close() {},
        postMessage: (data) => queueMicrotask(() => recorder.port.onmessage({ data })),
      };
      const recorderPort = {
        postMessage: (data) => queueMicrotask(() => this.port.onmessage?.({ data })),
      };
      runInNewContext(app, {
        AudioWorkletProcessor: class { port = recorderPort; }, ArrayBuffer, sampleRate,
        registerProcessor: (_, Recorder) => { recorder = new Recorder(); },
      });
      processor = recorder;
    }

    connect() {}
    disconnect() {}
  }
  runInNewContext(app, {
    document, window, WebSocket, AudioContext, AudioWorkletNode, AbortController, ArrayBuffer, Blob,
    URL, URLSearchParams,
    navigator: { mediaDevices: { getUserMedia: async () => {
      if (failure === "microphone") throw new Error("Microphone unavailable");
      return { getTracks: () => [{ stop: () => { micStops++; } }] };
    } } },
    location: new URL("http://localhost/"), localStorage: { getItem: () => "test-token" },
    matchMedia: () => ({ matches: false }), setInterval() {},
    setTimeout: (callback, delay) => {
      timers.set(++timerId, { callback, due: now + delay });
      return timerId;
    },
    clearTimeout: (id) => timers.delete(id),
    performance: { now: () => now },
    requestAnimationFrame: (callback) => { frames.set(++frameId, callback); return frameId; },
    cancelAnimationFrame: (id) => frames.delete(id),
    fetch: async (url, { signal, body }) => {
      const path = typeof url === "string" ? url : url.pathname;
      requested.push(path);
      if (body) uploads.push(Buffer.from(await body.arrayBuffer()));
      if (stallAt === "headers" && failedPaths.has(path)) return stall(path, signal);
      return {
        ok: failure !== "download" || !failedPaths.has(path),
        arrayBuffer: async () => stallAt === "body" && failedPaths.has(path) ? stall(path, signal) : path,
      };
    },
  });

  function open() {
    connection.readyState = WebSocket.OPEN;
    dispatch(connection, "open");
  }
  open();
  const raw = (data) => dispatch(connection, "message", { data });
  const receive = (message) => raw(JSON.stringify(message));
  const pointer = (target, type, fields) => dispatch(target, `pointer${type}`, {
    isPrimary: true, button: 0, buttons: 1, pointerId: 1, clientX: 20, clientY: 20, ...fields,
  });
  return {
    classes, document, window, order, talk, sent, byId, requested, aborted, stopped, raw, receive,
    faceColors, chimes, sources, open, uploads,
    get binaryType() { return connection.binaryType; },
    record: (samples) => {
      for (let i = 0; i < samples.length; i += 128) {
        if (!processor.process([[samples.subarray(i, i + 128)]])) break;
      }
    },
    micStops: () => micStops,
    finishPlayback: (index = sources.length - 1) => dispatch(sources[index], "ended"),
    disconnect: (code = 1000) => dispatch(connection, "close", { code }),
    caption: () => byId("caption").textContent,
    hitTest: (testHit) => { hit = testHit; },
    state: (mood = "confirm", caption = "Cart ready", fields = {}) => {
      const hasCart = mood === "confirm" || mood === "ordered";
      receive({ type: "state", mood, caption, dry_run: false, ...(hasCart ? cart : {
        store: null, items: [], items_count: 0, total: null, eta: null,
      }), ...fields });
    },
    speak: (id = 1, audio = `/tts/${id}.wav`, text = "2 items, total $21.39.") => {
      receive({ type: "speak", id, audio_url: audio, text });
    },
    stream: (id, fields = {}) => receive({
      type: "speak", id, stream: true, source: "relay", alert: true, audio_url: null,
      text: "2 items, total $21.39.", ...fields,
    }),
    chunk: (id, samples) => {
      const view = new DataView(new ArrayBuffer(4 + samples.length * 2));
      view.setUint32(0, id, true);
      samples.forEach((sample, i) => view.setInt16(4 + 2 * i, sample, true));
      raw(view.buffer);
    },
    pointer: (type, fields) => pointer(order, type, fields),
    talkPointer: (type, fields) => pointer(talk, type, fields),
    advance: (ms) => {
      now += ms;
      for (const [id, timer] of timers) {
        if (timer.due > now) continue;
        timers.delete(id);
        timer.callback();
      }
      const ready = [...frames.values()];
      frames.clear();
      for (const callback of ready) callback(now);
    },
  };
}

async function armedCart() {
  const page = browser();
  page.state();
  page.speak();
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }]);
  return page;
}

test("confirm shows all four item lines including the relay's overflow line", () => {
  const page = browser();
  const items = [...cart.items, "2× Tacos", "+2 more"];
  page.state("confirm", "Cart ready", { items, items_count: 6 });
  const { byId } = page;
  assert.equal(byId("cart").hidden, false);
  assert.equal(byId("store").textContent, cart.store);
  assert.deepEqual(byId("items").children.map((item) => item.textContent), items);
  assert.equal(byId("total").textContent, cart.total);
  assert.equal(byId("eta").textContent, `ETA ${cart.eta}`);
  for (const id of ["talk", "result", "enable-audio", "change-token", "connect"]) {
    assert.equal(byId(id).hidden, true, id);
  }
  assert.equal(byId("cart-actions").hidden, false);
  assert.equal(byId("order").attributes.get("aria-disabled"), "true");
  assert.equal(byId("cancel").disabled, false);
  dispatch(byId("cancel"), "click");
  assert.deepEqual(page.sent, [hello, { type: "cancel" }]);
});

test("confirm uses the count when item lines are absent and hides unknown fields", () => {
  const page = browser();
  page.state("confirm", "Cart ready", { items: [], store: null, eta: null });
  for (const id of ["store", "items", "eta"]) assert.equal(page.byId(id).hidden, true, id);
  assert.equal(page.byId("item-count").hidden, false);
  assert.equal(page.byId("item-count").textContent, "2 items");
});

for (const [dry_run, caption, transcript, badge, title] of [
  [true, "Dry run, nothing ordered", "Ordered", "Dry run", "Nothing ordered"],
  [false, "Ordered", "Dry run another taco", "✓", "Ordered"],
]) {
  test(`${caption} result stays until the relay changes mood`, async () => {
    const page = await armedCart();
    page.pointer("down");
    page.advance(1500);
    page.state("ordered", caption, { dry_run, eta: "25–35 min" });
    page.speak(2);
    await settle();
    page.advance(10000);
    const { byId } = page;
    assert.equal(byId("screen").dataset.mood, "ordered");
    assert.equal(byId("screen").attributes.has("data-dry-run"), dry_run);
    assert.equal(byId("result").hidden, false);
    assert.equal(byId("result-badge").textContent, badge);
    assert.equal(byId("result-title").textContent, title);
    assert.equal(byId("store").textContent, cart.store);
    assert.equal(byId("total").textContent, cart.total);
    assert.equal(byId("eta").textContent, "ETA 25–35 min");
    assert.equal(byId("cart-actions").hidden, true);
    assert.equal(byId("items").hidden, true);
    assert.equal(byId("talk").hidden, false);
    assert.equal(byId("talk").disabled, false);
    assert.equal(page.caption(), "");

    page.state("ordered", transcript, { dry_run });
    assert.equal(byId("result-badge").textContent, badge);
    assert.equal(byId("result-title").textContent, title);
    assert.equal(page.caption(), transcript);
    page.state("idle", "");
    assert.equal(byId("screen").dataset.mood, "idle");
    assert.equal(byId("cart").hidden, true);
  });
}

test("hold checks the last pointer position when it completes", async () => {
  const page = await armedCart();
  assert.equal(page.classes.has("confirming"), true);
  page.pointer("down");
  page.pointer("move", { clientX: 30 });
  page.advance(1499);
  assert.equal(page.sent.length, 2);
  page.hitTest((x) => x === 20 ? page.order : null);
  page.advance(1);
  assert.equal(page.sent.length, 2);

  page.hitTest(() => page.order);
  page.pointer("down");
  page.advance(1500);
  assert.deepEqual(page.sent.at(-1), { type: "confirm_hold", id: 1, total: cart.total });
  assert.equal(page.order.style.get("--hold"), 1);
  page.state("idle");
  assert.equal(page.classes.has("confirming"), false);
});

test("release, scrolling, resize, blur and visibility changes cancel a hold", async () => {
  const page = await armedCart();
  for (const interrupt of [
    () => page.pointer("up", { buttons: 0 }),
    () => page.pointer("move", { buttons: 0 }),
    () => dispatch(page.window, "scroll"),
    () => dispatch(page.window, "resize"),
    () => dispatch(page.window, "blur"),
    () => dispatch(page.document, "visibilitychange"),
  ]) {
    page.pointer("down");
    page.advance(1000);
    interrupt();
    page.advance(500);
    assert.equal(page.sent.length, 2);
  }
  dispatch(page.order, "keydown", { key: " " });
  page.advance(1500);
  assert.equal(page.sent.length, 2);
});

test("silent cart shows its text and a later tap asks for audio", () => {
  const page = browser();
  page.state();
  page.speak(1, null);
  assert.equal(page.caption(), "2 items, total $21.39.");
  page.pointer("down");
  page.advance(1500);
  page.pointer("up");
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }]);
  page.pointer("down");
  page.pointer("up");
  assert.deepEqual(page.sent.at(-1), { type: "tap" });
});

test("a reconnecting browser can tap to replay a cart whose speech it missed", () => {
  const page = browser();
  page.state();
  page.pointer("down");
  page.advance(1500);
  page.pointer("up");
  assert.deepEqual(page.sent, [hello]);
  page.pointer("down");
  page.pointer("up");
  assert.deepEqual(page.sent, [hello, { type: "tap" }]);
});

test("an order ending during agent playback still acknowledges that clause", async () => {
  const page = browser({ holdPlayback: true });
  page.state("thinking");
  page.stream(1_000_000, { source: "agent", text: "I hear you.", alert: false });
  page.chunk(1_000_000, [111]);
  page.receive({ type: "speak_end", id: 1_000_000 });
  page.state("error", "Couldn’t reach Devin.");
  await settle();
  assert.deepEqual(page.stopped, []);
  page.finishPlayback();
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1_000_000 }]);
});

for (const failure of ["download", "playback"]) {
  test(`${failure} failure requests one automatic replay across cart presentation IDs`, async () => {
    const page = browser({ failure, failedIds: [1, 2, 3, 5, 6] });
    page.state();
    page.speak();
    await settle();
    assert.deepEqual(page.sent, [hello, { type: "tap" }]);
    page.speak();
    await settle();
    assert.deepEqual(page.sent, [hello, { type: "tap" }]);
    page.state("confirm", "Replay", { eta: "25–35 min" });
    page.speak(2);
    await settle();
    page.state("idle", "Tap to hear the total again", cart);
    page.state();
    page.speak(3);
    await settle();
    assert.deepEqual(page.sent, [hello, { type: "tap" }]);
    assert.equal(page.order.attributes.get("aria-disabled"), "true");

    page.pointer("down");
    page.pointer("up");
    assert.deepEqual(page.sent, [hello, { type: "tap" }, { type: "tap" }]);
    page.speak(4);
    await settle();
    assert.deepEqual(page.sent.at(-1), { type: "speak_done", id: 4 });

    page.state("confirm", "Updated cart", { total: "$22.00" });
    assert.equal(page.order.attributes.get("aria-disabled"), "true");
    page.speak(5);
    await settle();
    assert.equal(page.sent.filter(({ type }) => type === "tap").length, 3);
    page.state("idle", "");
    page.state("confirm", "New order", { total: "$22.00" });
    page.speak(6);
    await settle();
    assert.equal(page.sent.filter(({ type }) => type === "tap").length, 4);
  });
}

for (const stallAt of ["headers", "body"]) {
  test(`10 s WAV deadline aborts stalled ${stallAt} and advances to cart speech`, async () => {
    const page = browser({ stallAt });
    page.state("thinking");
    page.speak(1);
    page.state();
    page.speak(2);
    await settle();
    page.advance(9999);
    assert.deepEqual(page.requested, ["/tts/1.wav"]);
    assert.deepEqual(page.aborted, []);
    assert.equal(page.order.attributes.get("aria-disabled"), "true");

    page.advance(1);
    await settle();
    assert.deepEqual(page.aborted, ["/tts/1.wav"]);
    assert.deepEqual(page.requested, ["/tts/1.wav", "/tts/2.wav"]);
    assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 2 }]);
    page.pointer("down");
    page.advance(1500);
    assert.deepEqual(page.sent.at(-1), { type: "confirm_hold", id: 2, total: cart.total });
  });
}

test("a timed-out cart WAV retries once without acknowledging either failure", async () => {
  const page = browser({ stallAt: "headers", failedIds: [1, 2] });
  page.state();
  page.speak(1);
  page.advance(10000);
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "tap" }]);
  page.speak(2);
  page.advance(10000);
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "tap" }]);
  assert.equal(page.order.attributes.get("aria-disabled"), "true");
});

test("the WAV deadline ends before playback and disconnect aborts silently", async () => {
  const page = browser({ holdPlayback: true, stallAt: "body", failedIds: [2] });
  page.state();
  page.speak(1);
  await settle();
  page.advance(10000);
  page.finishPlayback();
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }]);

  page.speak(2);
  await settle();
  page.disconnect();
  await settle();
  assert.deepEqual(page.aborted, ["/tts/2.wav"]);
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }]);
  assert.equal(page.byId("screen").dataset.mood, "no_backend");
});

test("caption update preserves the presentation and an in-progress hold", async () => {
  const page = await armedCart();
  page.pointer("down");
  page.advance(1000);
  page.state("confirm", "Late transcript");
  assert.equal(page.caption(), "Late transcript");
  page.advance(500);
  assert.deepEqual(page.sent.at(-1), { type: "confirm_hold", id: 1, total: cart.total });
});

test("the DoorDash thinking clock spans caption updates and resets when the relay leaves thinking", () => {
  const page = browser();
  page.state("idle", "Ready");
  page.advance(12000);
  page.state("thinking", "Looking for a burrito");
  assert.equal(page.caption(), "Looking for a burrito · 0:00");
  page.advance(38000);
  page.state("thinking", "Found a burrito.");
  assert.equal(page.caption(), "Found a burrito. · 0:38");
  page.advance(29000);
  assert.equal(page.caption(), "Found a burrito. · 1:07");
  page.state("confirm", "Cart ready");
  page.advance(2000);
  assert.equal(page.caption(), "Cart ready");
  page.state("thinking", "Updating your order");
  assert.equal(page.caption(), "Updating your order · 0:00");
  page.disconnect();
  page.advance(5000);
  assert.equal(page.caption(), "");
});

test("a streamed subtitle waits for the first sample after audio unlock and the alert chime", async () => {
  const page = browser({ audioState: "suspended", holdPlayback: true });
  page.state("confirm", "Cart ready");
  page.stream(1, { text: "Your total is $21.39." });
  assert.equal(page.caption(), "Cart ready");
  page.chunk(1, new Int16Array(2400));
  page.receive({ type: "speak_end", id: 1 });
  page.advance(500);
  assert.equal(page.caption(), "Cart ready");

  page.pointer("down");
  await settle();
  const startMs = page.sources[0].when * 1000;
  assert.ok(startMs > 0);
  page.advance(startMs - 1);
  assert.equal(page.caption(), "Cart ready");
  page.advance(1);
  assert.equal(page.caption(), "Your total is $21.39.");
  page.advance(150);
  page.finishPlayback();
  assert.equal(page.caption(), "Cart ready");
});

test("queued WAV and streamed subtitles follow playback and defer the latest state caption", async () => {
  const page = browser({ holdPlayback: true });
  page.state("thinking", "Looking up your order");
  page.speak(1, "/tts/1.wav", "I found the store.");
  assert.equal(page.caption(), "Looking up your order · 0:00");
  await settle();
  page.advance(0);
  assert.equal(page.caption(), "I found the store. · 0:00");

  page.stream(2, { text: "It opens at eight." });
  page.chunk(2, new Int16Array(2400));
  page.receive({ type: "speak_end", id: 2 });
  assert.equal(page.caption(), "I found the store. · 0:00");
  page.state("speaking", "Store hours received");
  assert.equal(page.caption(), "I found the store.");

  const wavEndMs = page.sources[0].buffer.duration * 1000;
  page.advance(wavEndMs);
  page.finishPlayback(0);
  assert.equal(page.caption(), "Store hours received");
  page.advance(page.sources[1].when * 1000 - wavEndMs);
  assert.equal(page.caption(), "It opens at eight.");
  page.state("idle", "Ready for another question");
  assert.equal(page.caption(), "It opens at eight.");
  page.advance(150);
  page.finishPlayback(1);
  assert.equal(page.caption(), "Ready for another question");
});

for (const [label, rejectState] of [
  ["malformed JSON", (page) => page.raw('{"type":"state",')],
  ["oversized item count", (page) => page.state("confirm", "Revised", {
    items_count: 2147483648, total: "$22.39",
  })],
  ["missing dry-run flag", (page) => page.state("confirm", "Revised", { dry_run: undefined })],
  ["oversized item list", (page) => page.state("confirm", "Revised", {
    items: [...cart.items, "Tacos", "Guacamole", "Churros"],
  })],
]) {
  test(`${label} revokes a hold and asks the relay for a fresh presentation`, async () => {
    const page = await armedCart();
    page.pointer("down");
    page.advance(1000);
    rejectState(page);
    page.speak(2);
    page.advance(500);
    await settle();
    assert.equal(page.byId("cart").hidden, true);
    assert.equal(page.order.attributes.get("aria-disabled"), "true");
    assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }, { type: "tap" }]);
    assert.deepEqual(page.requested, ["/tts/1.wav"]);

    page.state("confirm", "Re-presented", { total: "$22.39" });
    page.speak(3, "/tts/3.wav", "2 items, total $22.39.");
    await settle();
    page.pointer("down");
    page.advance(1500);
    assert.deepEqual(page.sent.at(-1), {
      type: "confirm_hold", id: 3, total: page.byId("total").textContent,
    });
    assert.equal(page.byId("total").textContent, "$22.39");
  });
}

test("a malformed initial state requests a replay over the open connection", () => {
  const page = browser();
  page.raw('{"type":"state",');
  assert.equal(page.byId("cart").hidden, true);
  assert.deepEqual(page.sent, [hello, { type: "tap" }]);
});

test("the open socket opts in to streaming before receiving state", () => {
  const page = browser();
  assert.deepEqual(page.sent, [hello]);
  assert.equal(page.binaryType, "arraybuffer");
});

test("a legacy-only server keeps its WAV connection and receives PCM by upload", async () => {
  const page = browser();
  page.disconnect(1003);
  page.advance(500);
  page.open();
  page.state("idle", "");
  page.talkPointer("down");
  await settle();
  page.record(new Float32Array(14400).fill(0.5));
  page.advance(300);
  page.talkPointer("up", { buttons: 0 });
  await settle();
  assert.deepEqual(page.sent, [hello]);
  assert.deepEqual(page.requested, ["/audio"]);
  assert.deepEqual(page.uploads, [Buffer.alloc(9600, Buffer.from([0, 64]))]);
});

test("a hold streams 100 ms PCM frames, then chimes and ends the turn on release", async () => {
  const page = browser({ sampleRate: 44100 });
  page.state("idle", "");
  page.talkPointer("down");
  assert.deepEqual(page.sent, [hello, { type: "ptt_start", turn: 1 }]);
  await settle();
  assert.equal(page.byId("screen").dataset.mood, "listening");

  const expected = [];
  for (const [value, bytes] of [[0.5, [0, 64]], [-0.5, [0, 192]], [1, [255, 127]]]) {
    page.record(new Float32Array(4410).fill(value));
    page.advance(100);
    await settle();
    expected.push(Buffer.alloc(3200, Buffer.from(bytes)));
    assert.deepEqual(page.sent.slice(2), expected);
  }
  assert.deepEqual(page.chimes, []);

  page.talkPointer("up", { buttons: 0 });
  assert.equal(page.byId("screen").dataset.mood, "thinking");
  assert.equal(page.faceColors.has("#FFD45E"), true);
  assert.deepEqual(page.chimes, [{ start: 0.3, stop: 0.42 }]);
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "ptt_start", turn: 1 }, ...expected, { type: "ptt_end", turn: 1 }]);
  assert.deepEqual(page.requested, []);
  assert.equal(page.micStops(), 1);

  page.receive({ type: "transcript", turn: 1, text: "I'd like a burrito" });
  assert.equal(page.caption(), "I'd like a burrito");
  page.state("speaking", "What would you like?");
  assert.equal(page.byId("screen").dataset.mood, "speaking");
  assert.equal(page.faceColors.has("#FFD45E"), false);
});

test("a short press cancels its turn and taps, and pointer cancellation skips the tap and chime", async () => {
  const page = browser();
  page.state("idle", "");
  page.talkPointer("down");
  await settle();
  page.record(new Float32Array(4800));
  await settle();
  page.advance(299);
  page.talkPointer("up", { buttons: 0 });
  assert.equal(page.byId("screen").dataset.mood, "idle");
  assert.deepEqual(page.chimes, []);

  page.talkPointer("down");
  page.advance(600);
  await settle();
  page.talkPointer("cancel");
  await settle();
  assert.equal(page.byId("screen").dataset.mood, "idle");
  assert.deepEqual(page.chimes, []);
  assert.deepEqual(page.sent, [
    hello, { type: "ptt_start", turn: 1 }, Buffer.alloc(3200), { type: "ptt_cancel", turn: 1 }, { type: "tap" },
    { type: "ptt_start", turn: 2 }, { type: "ptt_cancel", turn: 2 },
  ]);
});

test("a second press during the recorder flush preserves the first turn's final samples", async () => {
  const page = browser();
  page.state("idle", "");
  page.talkPointer("down");
  await settle();
  page.record(new Float32Array(2400).fill(-0.5));
  page.advance(300);
  page.talkPointer("up");
  page.talkPointer("down");
  page.talkPointer("up");
  assert.deepEqual(page.sent, [hello, { type: "ptt_start", turn: 1 }]);

  await settle();
  page.talkPointer("down");
  assert.deepEqual(page.sent, [
    hello, { type: "ptt_start", turn: 1 }, Buffer.alloc(1600, Buffer.from([0, 192])),
    { type: "ptt_end", turn: 1 }, { type: "ptt_start", turn: 2 },
  ]);
  page.talkPointer("cancel");
});

test("microphone failure cancels the open turn and clears local thinking", async () => {
  const page = browser({ failure: "microphone" });
  page.state("idle", "");
  page.talkPointer("down");
  await settle();
  page.advance(300);
  page.talkPointer("up", { buttons: 0 });
  assert.equal(page.byId("screen").dataset.mood, "idle");
  assert.match(page.byId("hint").textContent, /microphone/i);
  assert.deepEqual(page.sent, [hello, { type: "ptt_start", turn: 1 }, { type: "ptt_cancel", turn: 1 }]);
});

test("the recorder caps each turn at 15 seconds even if the user continues holding", async () => {
  const page = browser();
  page.state("idle", "");
  page.talkPointer("down");
  await settle();
  page.record(new Float32Array(16 * 48000));
  await settle();
  page.advance(16000);
  page.talkPointer("up");
  await settle();
  const frames = page.sent.filter(Buffer.isBuffer);
  assert.equal(frames.reduce((total, frame) => total + frame.length, 0), 15 * 16000 * 2);
  for (const frame of frames) assert.ok(frame.length >= 640 && frame.length <= 6400);
  assert.deepEqual(page.sent.at(-1), { type: "ptt_end", turn: 1 });
});

test("a price revision during a recording keeps capture until release and flushes the final frame", async () => {
  const page = browser();
  page.state("ordered", "Dry run, nothing ordered", { dry_run: true });
  page.talkPointer("down");
  page.advance(300);
  await settle();
  page.record(new Float32Array(2400));

  page.state("confirm", "Revised cart", { total: "$22.39" });
  page.talk.getBoundingClientRect = () => ({ left: 100, top: 100, right: 150, bottom: 150 });
  page.talkPointer("move");
  assert.equal(page.talk.hidden, false);
  assert.equal(page.talk.disabled, false);
  assert.equal(page.talk.hasPointerCapture(1), true);
  assert.equal(page.micStops(), 0);
  assert.equal(page.byId("hint").textContent, "Release to send.");

  page.talkPointer("up", { buttons: 0 });
  assert.equal(page.faceColors.has("#FFD45E"), true);
  await settle();
  assert.equal(page.micStops(), 1);
  assert.deepEqual(page.sent, [
    hello, { type: "ptt_start", turn: 1 }, Buffer.alloc(1600), { type: "ptt_end", turn: 1 },
  ]);
  assert.equal(page.byId("screen").dataset.mood, "confirm");
  assert.equal(page.byId("total").textContent, "$22.39");
  page.state("confirm", "Revised cart", { total: "$22.39" });
  assert.equal(page.faceColors.has("#FFD45E"), false);
});

for (const [label, endSpeech] of [
  ["the order resets", (page) => page.state("idle", "")],
  ["speak_cancel arrives", (page) => page.receive({ type: "speak_cancel" })],
]) {
  test(`stops playback and drops queued order speech when ${label}`, async () => {
    const page = browser({ holdPlayback: true });
    page.state("ordered", "Ordered");
    page.speak(1);
    page.speak(2);
    await settle();
    page.advance(0);
    assert.deepEqual(page.requested, ["/tts/1.wav"]);
    assert.equal(page.caption(), "2 items, total $21.39.");

    endSpeech(page);
    assert.equal(page.caption(), "");
    assert.deepEqual(page.stopped, ["/tts/1.wav"]);
    page.state("thinking", "Next order");
    page.speak(3);
    await settle();
    assert.deepEqual(page.requested, ["/tts/1.wav", "/tts/3.wav"]);
    assert.deepEqual(page.sent, [hello]);

    page.finishPlayback();
    await settle();
    assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 3 }]);
  });
}

test("speak_cancel aborts a stalled download without replaying or acknowledging it", async () => {
  const page = browser({ stallAt: "headers" });
  page.state();
  page.speak(1);
  page.speak(2);
  page.receive({ type: "speak_cancel" });
  await settle();

  assert.deepEqual(page.requested, ["/tts/1.wav"]);
  assert.deepEqual(page.aborted, ["/tts/1.wav"]);
  assert.deepEqual(page.sent, [hello]);
  assert.equal(page.order.attributes.get("aria-disabled"), "true");
});

test("interleaved PCM waits for 150 ms before playing each speech ID in sequence", async () => {
  const page = browser({ holdPlayback: true });
  const first = 0x83456789;
  const second = 0x89456783;
  page.state("speaking");
  page.stream(first, { source: "agent", alert: false });
  page.stream(second, { source: "agent", alert: false });
  const pcm = new Int16Array(1600).fill(-16384);
  pcm[0] = 0x0102;
  page.chunk(first, pcm);
  await settle();
  assert.equal(page.sources.length, 0);
  page.advance(120); // The first 100 ms would have drained without a startup buffer.
  page.chunk(second, [-32768]);
  page.chunk(first, new Int16Array(800).fill(16384));
  page.receive({ type: "speak_end", id: second });
  await settle();
  assert.equal(page.sources.length, 2);
  const head = page.sources[0];
  assert.equal(head.buffer.sampleRate, 16000);
  assert.equal(head.buffer.duration, 0.1);
  assert.equal(head.buffer.getChannelData(0)[0], 0x0102 / 32768);
  assert.equal(head.buffer.getChannelData(0)[1], -0.5);

  assert.equal(page.sources[1].buffer.getChannelData(0)[0], 0.5);
  assert.equal(page.sources[1].when, head.when + head.buffer.duration);
  page.advance(150);
  page.finishPlayback(0);
  page.finishPlayback(1);
  await settle();
  assert.deepEqual(page.sent, [hello]);
  page.receive({ type: "speak_end", id: first });
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: first }]);
  assert.equal(page.sources.length, 3);
  assert.equal(page.sources[2].buffer.getChannelData(0)[0], -1);
  page.advance(1);
  page.finishPlayback(2);
  await settle();
  assert.deepEqual(page.sent.at(-1), { type: "speak_done", id: second });
  assert.deepEqual(page.chimes, []);
});

test("an underrun waits for 100 ms of PCM or speak_end before resuming", () => {
  const page = browser({ holdPlayback: true });
  page.state("speaking", "Waiting for audio");
  page.stream(1, { alert: false, text: "Here are your options." });
  page.chunk(1, new Int16Array(2400)); // 150 ms starts playback.
  page.advance(100);
  const fiftyMs = new Int16Array(800);
  page.chunk(1, fiftyMs);
  assert.equal(page.sources.length, 2);
  assert.equal(page.sources[1].when, 0.15);

  page.advance(110);
  assert.equal(page.caption(), "Waiting for audio");
  page.finishPlayback(0);
  // The audio clock has drained both sources even though the second ended event is late.
  page.chunk(1, fiftyMs);
  assert.equal(page.sources.length, 2);
  page.finishPlayback(1);
  page.advance(80);
  page.chunk(1, fiftyMs);
  assert.equal(page.sources.length, 4);
  assert.equal(page.caption(), "Here are your options.");
  assert.equal(page.sources[2].when, 0.29);
  assert.equal(page.sources[3].when, page.sources[2].when + page.sources[2].buffer.duration);

  page.advance(101);
  page.finishPlayback(2);
  page.finishPlayback(3);
  page.chunk(1, [123]); // A final short tail must play even below the rebuffer threshold.
  assert.equal(page.sources.length, 4);
  page.receive({ type: "speak_end", id: 1 });
  assert.equal(page.sources.length, 5);
  assert.equal(page.sources[4].buffer.getChannelData(0)[0], 123 / 32768);
  assert.deepEqual(page.sent, [hello]);
  page.advance(1);
  page.finishPlayback(4);
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }]);
});

test("canceling a queued relay ID skips its PCM and acknowledgment and preserves the next ID", () => {
  const page = browser({ holdPlayback: true });
  page.state("speaking");
  for (const id of [1, 2, 3]) {
    page.stream(id, { alert: false, text: `Clause ${id}` });
    page.chunk(id, [id]);
    page.receive({ type: "speak_end", id });
  }
  assert.equal(page.sources.length, 1);
  page.advance(0);
  page.receive({ type: "speak_cancel", id: 2 });
  assert.equal(page.caption(), "Clause 1");
  page.chunk(2, [22]);
  page.receive({ type: "speak_end", id: 2 });
  assert.deepEqual(page.stopped, []);
  page.advance(1);
  page.finishPlayback(0);
  assert.equal(page.sources.length, 2);
  assert.equal(page.sources[1].buffer.getChannelData(0)[0], 3 / 32768);
  page.advance(1);
  page.finishPlayback(1);
  assert.equal(page.sources.length, 2);
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }, { type: "speak_done", id: 3 }]);
});

test("canceling an ID stops its scheduled audio and late frames cannot acknowledge it", async () => {
  const page = browser({ holdPlayback: true });
  page.state("speaking");
  page.stream(1, { alert: false });
  page.chunk(1, new Int16Array(1200).fill(16384));
  page.chunk(1, new Int16Array(1200).fill(-16384));
  page.stream(2, { alert: false });
  page.chunk(2, [-32768]);
  page.receive({ type: "speak_end", id: 2 });
  await settle();
  const scheduled = page.sources.map((source) => source.buffer);
  assert.equal(scheduled.length, 2);
  page.receive({ type: "speak_cancel", id: 1 });
  page.chunk(1, [42]);
  page.receive({ type: "speak_end", id: 1 });
  await settle();
  assert.deepEqual(page.stopped, scheduled);
  assert.equal(page.sources.length, 3);
  assert.deepEqual(page.sent, [hello]);
  page.finishPlayback(2);
  await settle();
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 2 }]);
});

test("barge-in clears the audible subtitle immediately", () => {
  const page = browser({ holdPlayback: true });
  page.state("speaking", "Cart ready");
  page.stream(1, { alert: false, text: "I have your cart." });
  page.chunk(1, new Int16Array(2400));
  assert.equal(page.caption(), "I have your cart.");
  page.talkPointer("down");
  assert.equal(page.caption(), "Cart ready");
});

test("barge-in immediately stops current speech and discards queued speech", async () => {
  const page = browser({ holdPlayback: true });
  page.state("speaking");
  page.stream(1);
  page.chunk(1, [16384]);
  page.chunk(1, [-16384]);
  page.receive({ type: "speak_end", id: 1 });
  page.stream(2, { alert: false });
  page.chunk(2, [123]);
  page.receive({ type: "speak_end", id: 2 });
  await settle();
  const scheduled = page.sources.map((source) => source.buffer);
  assert.equal(scheduled.length, 2);
  page.talkPointer("down");
  assert.deepEqual(page.stopped, scheduled);
  assert.equal(page.chimes[0].stop, 0);
  assert.deepEqual(page.sent, [hello, { type: "ptt_start", turn: 1 }]);
  page.receive({ type: "transcript", turn: 1, text: "Actually, two burritos." });
  page.advance(200);
  assert.equal(page.caption(), "Actually, two burritos.");
  await settle();
  assert.equal(page.sources.length, 2);
  assert.deepEqual(page.sent, [hello, { type: "ptt_start", turn: 1 }]);
});

test("the cart chimes before playback and a fresh hold unlocks only after its last sample", async () => {
  const page = browser({ holdPlayback: true });
  const locked = () => page.order.attributes.get("aria-disabled") === "true";
  page.state();
  page.stream(1000000, { source: "agent", alert: false, text: "Let me check." });
  page.chunk(1000000, [200]);
  page.receive({ type: "speak_end", id: 1000000 });
  await settle();
  page.finishPlayback(0);
  await settle();
  assert.ok(locked());
  page.stream(37);
  page.chunk(37, new Int16Array(1600));
  page.chunk(37, new Int16Array(1600));
  page.receive({ type: "speak_end", id: 37 });
  await settle();
  assert.ok(locked());
  assert.equal(page.chimes.length, 1);
  assert.ok(page.chimes[0].stop > page.chimes[0].start);
  assert.ok(page.sources[1].when >= page.chimes[0].stop);
  page.pointer("down");
  page.advance(1600);
  page.finishPlayback(1);
  await settle();
  assert.ok(locked());
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1000000 }]);
  page.finishPlayback(2);
  await settle();
  assert.equal(locked(), false);
  assert.deepEqual(page.sent.at(-1), { type: "speak_done", id: 37 });
  page.pointer("up");
  page.pointer("down");
  page.advance(1500);
  assert.deepEqual(page.sent.at(-1), {
    type: "confirm_hold", id: 37, total: page.byId("total").textContent,
  });
});

test("a confirm press can enable suspended audio without beginning a checkout hold", async () => {
  const page = browser({ audioState: "suspended", holdPlayback: true });
  page.state();
  page.stream(1);
  page.chunk(1, [77]);
  page.receive({ type: "speak_end", id: 1 });
  assert.match(page.byId("hint").textContent, /enable audio/i);
  page.pointer("down");
  await settle();
  assert.doesNotMatch(page.byId("hint").textContent, /enable audio/i);
  page.advance(1600);
  page.finishPlayback();
  await settle();
  page.advance(1500);
  assert.deepEqual(page.sent, [hello, { type: "speak_done", id: 1 }]);
});

test("an empty cart stream never unlocks checkout and only retries once per cart", () => {
  const page = browser();
  page.state();
  for (const id of [1, 2]) {
    page.stream(id);
    page.receive({ type: "speak_end", id });
    assert.deepEqual(page.sent, [hello, { type: "tap" }]);
    assert.equal(page.order.attributes.get("aria-disabled"), "true");
  }
  page.pointer("down");
  page.advance(1500);
  page.pointer("up");
  assert.deepEqual(page.sent, [hello, { type: "tap" }]);
});
