// Like web/app.test.cjs, run the page script with a stand-in DOM, socket and audio clock.
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const {runInNewContext} = require("node:vm");

const html = readFileSync(join(__dirname, "index.html"), "utf8");
const script = readFileSync(join(__dirname, "desktop.js"), "utf8");
const status = {id: 1, key: "codex:a", title: "Fix login", agent: "Codex", state: "finished", status: "finished"};
const board = {type: "board", show: true, card_queue: true, chime: 4, chime2: 2, headline: "All done",
  rows: [{...status, where: "api", wait: 4}]};
const question = {type: "choice", id: "q1", key: "claude:b", title: "Ship", agent: "Claude Code",
  question: "Commit?", options: ["Yes", "No"], answer_limit: 300};
const permission = {...question, id: "p1", answer_limit: undefined, other: false, question: "Allow this command?"};
const waiting = {state: "waiting", key: question.key, wait: 7, title: question.title, agent: question.agent,
  where: "api", detail: "Which branch?"};

function desktop(mode, {native = true, initial = board, sessionStorage} = {}) {
  const sent = [], sources = [], tones = [], timers = new Set(), posts = [], sockets = [];
  class Element {
    classList = {toggle() {}};
    children = [];
    setAttribute(k, v) { this[k] = v; }
    getAttribute(k) { return this[k]; }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    focus() { document.activeElement = this; this.onfocus(); }
    blur() { if (document.activeElement === this) { document.activeElement = null; this.onblur(); } }
    getBoundingClientRect() { return {width: 125.4, height: 34}; }
  }
  const ui = Object.fromEntries([...html.matchAll(/id="(\w+)"/g)].map(m => [m[1], new Element()]));
  ui.sound.children = ["talk", "chime", "silent"].map(mode => ({dataset: {mode}, setAttribute() {}}));
  const document = {getElementById: id => ui[id], createElement: () => new Element()};
  let socket;
  class WebSocket {
    static OPEN = 1;
    readyState = 1;
    constructor() { socket = this; sockets.push(this); }
    send(json) { sent.push(JSON.parse(json)); }
  }
  class AudioContext {
    currentTime = 4;
    createOscillator() {
      return {frequency: {}, connect: () => ({connect() {}}), start: t => tones.push(t), stop() {}};
    }
    createGain() { return {gain: {setValueAtTime() {}, exponentialRampToValueAtTime() {}}}; }
    createBuffer(channels, n, rate) {
      const samples = new Float32Array(n);
      return {duration: n / rate, getChannelData: () => samples};
    }
    createBufferSource() {
      const source = {connect() {}, start(t) { this.startTime = t; }};
      sources.push(source);
      return source;
    }
    close() {}
  }
  let now = 0;
  function schedule(fn, ms, repeat = false) {
    const timer = {fn, ms, repeat, due: now + ms};
    timers.add(timer);
    return timer;
  }
  function advance(ms) {
    const end = now + ms;
    while (timers.size) {
      const next = [...timers].sort((a, b) => a.due - b.due)[0];
      if (next.due > end) break;
      now = next.due;
      if (next.repeat) next.due += next.ms;
      else timers.delete(next);
      next.fn();
    }
    now = end;
  }
  const window = {addEventListener() {}, webkit: {messageHandlers: {beaver: {postMessage: data => posts.push(data)}}}};
  if (!native) delete window.webkit;
  runInNewContext(script, {window, document, URLSearchParams, location: {search: "?token=test"}, history: {replaceState() {}},
    localStorage: {getItem: () => mode}, sessionStorage, AudioContext, ArrayBuffer, WebSocket, setTimeout: schedule,
    setInterval: (fn, ms) => schedule(fn, ms, true), clearInterval: id => timers.delete(id), clearTimeout: id => timers.delete(id)});
  socket.onopen();
  const receive = data => socket.onmessage({data: data instanceof ArrayBuffer ? data : JSON.stringify(data)});
  if (initial) receive(initial);
  return {ui, sent, timers, advance, posts, receive, sources, tones, sockets, drop() { socket.readyState = 3; socket.onclose(); }};
}

test("a finish in flight waits through typing and has eight seconds even after the board timer", () => {
  const {ui, sent, advance, receive} = desktop();
  receive(question);
  ui.answer.focus();
  ui.answer.value = "send this";
  assert.deepEqual(sent.at(-1), {type: "card_hold", on: true});
  receive({...board, card: status});
  assert.equal(ui.question.textContent, "Commit?");
  advance(8000);
  assert.equal(ui.answer.value, "send this");
  ui.reply.onsubmit({preventDefault() {}});
  assert.ok(sent.some(f => f.type === "answer_text" && f.id === "q1" && f.text === "send this"));
  receive({type: "choice", id: null});
  advance(4000);
  receive({...board, card: null});
  advance(3999);
  assert.equal(ui.card.hidden, false);
  assert.equal(ui.project.textContent, "api · click to open");
  advance(1);
  assert.deepEqual(sent.slice(-2), [{type: "card_away", id: 1}, {type: "card_hold", on: false}]);
  assert.equal(ui.card.hidden, true);
});

test("a finish and two questions share one slot, with Later and opening a row", () => {
  const {ui, sent, receive} = desktop();
  receive({...board, card: status});
  receive(question);
  assert.equal(ui.title.textContent, status.title);
  ui.open.onclick();
  assert.ok(sent.some(f => f.type === "open_row" && f.key === status.key));
  ui.options.children[1].onclick();
  assert.deepEqual(sent.at(-1), {type: "choose", id: "q1", index: 1});
  receive({...question, id: "q2", key: "claude:c", question: "What next?", options: []});
  assert.equal(ui.options.hidden, true);
  ui.close.onclick();
  assert.deepEqual(sent.at(-1), {type: "later", id: "q2"});
  receive({type: "choice", id: null});
  ui.pill.onclick();
  ui.rows.children[0].onclick();
  assert.deepEqual(sent.at(-1), {type: "open_row", key: status.key});
});

test("disconnect drops the draft and hold and asks the window to prove the service again", () => {
  const {ui, timers, advance, receive, drop, sockets, posts} = desktop();
  receive(question);
  ui.answer.focus();
  ui.answer.value = "old";
  drop();
  assert.equal(ui.headline.textContent, "Not connected");
  assert.equal(ui.answer.value, "");
  assert.equal(timers.size, 0);
  assert.equal(posts.at(-2).width, 126);
  assert.deepEqual({...posts.at(-1)}, {reconnect: true});
  advance(60000);
  assert.equal(sockets.length, 1);
});

test("in a browser the socket still reconnects with backoff", () => {
  const {advance, receive, drop, sockets, tones} = desktop(undefined, {native: false});
  drop();
  advance(499);
  assert.equal(sockets.length, 1);
  advance(1);
  assert.equal(sockets.length, 2);
  drop();
  advance(999);
  assert.equal(sockets.length, 2);
  advance(1);
  assert.equal(sockets.length, 3);
  receive({...board, chime: 10});
  assert.equal(tones.length, 0);
});

test("a native reload neither repeats existing chimes nor restores a dismissed wait", () => {
  const sessionStorage = {
    setItem(k, v) { this[k] = v; }, getItem(k) { return this[k] || null; }, removeItem(k) { delete this[k]; },
  };
  const rows = [waiting, ...board.rows];
  const frame = {...board, rows, card: status};
  const other = {...question, key: "claude:c"};
  const first = desktop("chime", {sessionStorage});
  first.receive({...board, rows});
  first.advance(2000);
  first.ui.close.onclick();
  first.receive(frame);
  first.receive(other);
  assert.equal(first.tones.length, 3);
  first.drop();

  const {ui, receive, advance, tones} = desktop("chime", {sessionStorage, initial: null});
  receive(other);
  receive(frame);
  receive(frame);
  assert.equal(tones.length, 0);
  receive({type: "choice", id: null});
  advance(8000);
  assert.equal(ui.card.hidden, true);
  receive({...board, rows: [{...waiting, wait: 8}]});
  advance(2000);
  assert.equal(ui.card.hidden, false);
  receive({...board, card: {...status, id: 2}});
  assert.equal(tones.length, 1);
});

test("only No, Later and OK are available until the entire question has been visible", () => {
  const {ui, sent, receive} = desktop();
  let height = 600;
  Object.defineProperties(ui.question, {
    clientHeight: {get: () => ui.card.hidden ? 0 : 260},
    scrollHeight: {get: () => ui.card.hidden ? 0 : height},
  });
  receive({...permission, options: ["Yes", "No", "Later", "OK", "Always"]});
  const buttons = ui.options.children;
  assert.deepEqual(buttons.map(b => b.disabled), [true, false, false, false, true]);
  buttons[0].onclick();
  assert.equal(sent.some(f => f.type === "choose"), false);
  ui.question.scrollTop = 339;
  ui.question.onscroll();
  assert.equal(buttons[0].disabled, true);
  ui.question.scrollTop = 340;
  ui.question.onscroll();
  assert.ok(buttons.every(b => !b.disabled));
  buttons[0].onclick();
  assert.deepEqual(sent.at(-1), {type: "choose", id: permission.id, index: 0});
  receive({...permission, id: "p2"});
  assert.equal(ui.question.scrollTop, 0);
  assert.equal(ui.options.children[0].disabled, true);
  height = 260;
  receive({...permission, id: "p3"});
  assert.equal(ui.options.children[0].disabled, false);
});

test("task confirmations never appear or replace a real question", () => {
  const {ui, tones, receive} = desktop();
  receive({type: "choice", id: "task:start", options: ["Start", "Cancel"]});
  assert.equal(ui.card.hidden, true);
  assert.equal(tones.length, 0);
  receive(question);
  ui.answer.value = "draft";
  receive({type: "choice", id: "task:commit", options: ["Yes", "Cancel"]});
  assert.equal(ui.question.textContent, question.question);
  assert.equal(ui.answer.value, "draft");
});

test("a waiting row gets a clickable card after two continuous seconds, without a hold or chime", () => {
  const {ui, sent, tones, receive, advance} = desktop();
  const frame = {...board, card: {...status, state: "waiting", key: waiting.key}, rows: [waiting]};
  receive(frame);
  advance(1000);
  receive({...frame, card: null});
  advance(999);
  assert.equal(ui.card.hidden, true);
  advance(1);
  assert.equal(ui.card.hidden, false);
  assert.equal(ui.logo.src, "/logos/claude.png");
  assert.equal(ui.agent.textContent, waiting.agent);
  assert.equal(ui.chip.textContent, "needs you");
  assert.equal(ui.title.textContent, waiting.title);
  assert.equal(ui.detail.textContent, waiting.detail);
  assert.equal(ui.detail.hidden, false);
  assert.equal(ui.project.textContent, "click to open");
  assert.ok(ui.options.hidden && ui.reply.hidden && !ui.open.disabled && !ui.close.hidden);
  assert.equal(tones.length, 0);
  assert.equal(sent.some(f => f.type === "card_hold" && f.on), false);
  receive({...frame, rows: [{...waiting, title: "New title", detail: "Which remote?"}]});
  assert.equal(ui.title.textContent, "New title");
  assert.equal(ui.detail.textContent, "Which remote?");
  ui.open.onclick();
  assert.deepEqual(sent.at(-1), {type: "open_row", key: waiting.key});
  assert.equal(ui.card.hidden, true);
});

test("closing a waiting card hides only its own chat and wait", () => {
  const {ui, sent, receive, advance} = desktop();
  const other = {...waiting, key: "claude:c", title: "Deploy", detail: ""};
  const both = {...board, rows: [waiting, other]};
  receive(both);
  advance(2000);
  assert.equal(ui.title.textContent, waiting.title);
  const count = sent.length;
  ui.close.onclick();
  assert.equal(ui.title.textContent, other.title);
  assert.equal(ui.detail.hidden, true);
  ui.close.onclick();
  assert.equal(sent.length, count);
  receive(both);
  advance(3000);
  assert.equal(ui.card.hidden, true);
  receive({...board, rows: [{...waiting, wait: 8}, other]});
  advance(1999);
  assert.equal(ui.card.hidden, true);
  advance(1);
  assert.equal(ui.title.textContent, waiting.title);
  assert.equal(ui.card.hidden, false);
});

test("a waiting card yields to real cards, and its matching choice cancels it", () => {
  const {ui, receive, advance} = desktop();
  const frame = {...board, rows: [waiting, ...board.rows]};
  receive({...frame, card: status});
  advance(2000);
  assert.equal(ui.title.textContent, status.title);
  ui.close.onclick();
  assert.equal(ui.detail.textContent, waiting.detail);
  receive({...question, id: "different", key: "claude:c", title: "Deploy"});
  assert.equal(ui.title.textContent, "Deploy");
  receive({type: "choice", id: null});
  assert.equal(ui.detail.textContent, waiting.detail);
  receive(question); // No explicit wait in this frame. Later keeps this choice open.
  assert.equal(ui.question.textContent, question.question);
  assert.equal(ui.detail.hidden, true);
  ui.close.onclick();
  receive({type: "choice", id: null});
  receive(frame);
  advance(3000);
  assert.equal(ui.card.hidden, true);
  receive({...frame, rows: [{...waiting, wait: 8}]});
  advance(2000);
  assert.equal(ui.card.hidden, false);
  assert.equal(ui.detail.textContent, waiting.detail);
});

test("only time without a matching choice counts, and stale rows and timers go away", () => {
  const {ui, receive, advance, drop, timers} = desktop();
  const frame = {...board, rows: [waiting]};
  receive(frame);
  advance(1500);
  receive({...question, wait: waiting.wait});
  advance(1000);
  receive({type: "choice", id: null});
  advance(1500);
  assert.equal(ui.card.hidden, true);
  receive({...board, rows: [{...waiting, state: "working"}]});
  advance(1000);
  assert.equal(ui.card.hidden, true);
  receive({...question, id: "older", wait: waiting.wait - 1});
  receive(frame);
  advance(2000);
  receive({type: "choice", id: null});
  assert.equal(ui.detail.textContent, waiting.detail);
  assert.equal(ui.card.hidden, false);
  receive(board);
  assert.equal(ui.card.hidden, true);
  receive(frame);
  drop();
  assert.equal(timers.size, 0);
});

for (const mode of ["chime", "talk"]) {
  test(mode + " chimes once per new finish, question or permission across server sound modes", () => {
    const {tones, sent, receive} = desktop(mode);
    receive({...board, sound: "talk", card: status});
    assert.deepEqual(tones, [4]);
    receive({...board, sound: "chime", chime: 5, chime2: 3, card: status});
    receive({type: "speak", alert: true, stream: true, id: 1});
    if (mode === "chime") assert.deepEqual(sent.at(-1), {type: "speak_done", id: 1});
    receive({...board, chime: 6, chime2: 4});
    receive({type: "speak", alert: true, id: 2});
    assert.equal(tones.length, 1);
    receive(question);
    receive(question);
    receive({...board, card: status});
    assert.deepEqual(tones.slice(1), [4, 4.14]);
    receive(permission);
    receive({type: "choice", id: null});
    receive(question);
    assert.deepEqual(tones.slice(3), [4, 4.14]);
    receive({...board, sound: "chime", card: {...status, id: 2}});
    assert.equal(tones.length, 6);
    receive({...question, compact: true, id: "draft", answer_limit: undefined});
    receive({type: "choice", id: "notice", options: ["OK"]});
    receive({...board, card: {...status, id: 3, state: "error"}});
    assert.equal(tones.length, 6);
  });
}

test("a choice in the hello waits for the mute flag, and unmuting never replays cards", () => {
  const {tones, receive} = desktop("talk", {initial: null});
  receive(question);
  receive({...board, muted: true, card: status});
  receive(permission);
  receive({...board, muted: false, card: status});
  assert.equal(tones.length, 0);
  receive({...question, id: "new"});
  assert.equal(tones.length, 2);
  const quiet = desktop("silent");
  quiet.receive({...board, card: status});
  quiet.receive(question);
  quiet.receive(permission);
  assert.equal(quiet.tones.length, 0);
});

test("Talk queues PCM on one clock and acknowledges each utterance at its own end", () => {
  const {sources, sent, receive} = desktop("talk");
  for (const id of [1, 2]) {
    receive({type: "speak", stream: true, id});
    receive(new Int16Array([id, 0, -32768, 16384]).buffer);
    receive({type: "speak_end", id});
  }
  assert.deepEqual([...sources[0].buffer.getChannelData(0)], [-1, 0.5]);
  assert.equal(sources[1].startTime, 4 + 2 / 16000);
  assert.equal(sent.some(f => f.type === "speak_done"), false);
  for (const [index, source] of sources.entries()) {
    source.onended();
    assert.deepEqual(sent.at(-1), {type: "speak_done", id: index + 1});
  }
});

test("permission buttons have no answer field and Silent stops queued speech", () => {
  const {ui, sent, sources, tones, receive} = desktop("talk");
  receive(permission);
  assert.equal(tones.length, 2);
  assert.equal(ui.reply.hidden, true);
  assert.equal(ui.options.children.length, 2);
  receive({type: "speak", id: 1, stream: true});
  receive(new Int16Array([1, 0, 500]).buffer);
  receive({type: "speak_end", id: 1});
  ui.pill.onclick();
  ui.sound.children[2].onclick();
  assert.equal(sources[0].onended, null);
  receive({type: "speak", id: 2, stream: true, alert: true});
  assert.equal(tones.length, 2);
  assert.deepEqual(sent.slice(-2), [{type: "speak_done", id: 1}, {type: "speak_done", id: 2}]);
});
