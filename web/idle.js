// Busy Beaver Watcher: the idle carousel, mirrored from board.idle.
//
// When nothing runs, the lab sends board.idle and the beaver swaps its rows for views you swipe through: Today,
// Limits, Queue, The dam and Hungry. Late and quiet, Night takes over with a dim clock. Everything is placed in device
// pixels exactly as the lab firmware draws it: one device pixel is var(--p), so 320 by 240 fills the screen.
// watch.js calls window.beaverIdle.render(board) on every state message; nothing here talks to the lab.
(() => {
  "use strict";
  const W = 320;
  const QUIET_MS = 60000;   // back to home, and Night allowed, after this long without a touch
  const SWIPE = 40;         // device pixels sideways, and 1.5 times the vertical movement
  const VIEWS = ["today", "limits", "queue", "dam", "hungry"];
  const screen = document.getElementById("screen");
  if (!screen) return;

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  };
  const str = (value) => (value == null ? "" : String(value));
  const int = (value, fallback = 0) => (Number.isFinite(Number(value)) ? Math.trunc(Number(value)) : fallback);
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

  // The overlay sits on the device screen; the arrows sit under it for mouse users.
  const root = el("div", "idle");
  root.id = "idle";
  root.hidden = true;
  root.setAttribute("role", "group");
  root.setAttribute("aria-roledescription", "carousel");
  const lcd = el("div", "idle-lcd");
  root.append(lcd);
  screen.append(root);
  const nav = el("div", "idle-nav");
  nav.hidden = true;
  const prev = el("button", "idle-arrow", "‹"), next = el("button", "idle-arrow", "›");
  prev.type = next.type = "button";
  prev.setAttribute("aria-label", "Previous view");
  next.setAttribute("aria-label", "Next view");
  nav.append(prev, next);
  screen.after(nav);

  let idle = null, usage = [], card = false, receivedAt = 0;
  let view = null, lastTouch = -Infinity, nightShown = false, drawnKey = "";

  // ---- drawing helpers: absolutely placed boxes in device pixels -------------------------------------------------
  function put(className, x, y, o = {}) {
    const node = el(o.tag || "div", `idle-el${className ? ` ${className}` : ""}`);
    node.style.setProperty("--x", x);
    node.style.setProperty("--y", y);
    if (o.w != null) node.style.setProperty("--w", o.w);
    if (o.h != null) node.style.setProperty("--h", o.h);
    if (o.fs != null) node.style.setProperty("--fs", o.fs);
    if (o.text != null) node.textContent = str(o.text);
    (o.parent || lcd).append(node);
    return node;
  }
  const LOGOS = ["claude", "codex", "openai", "devin"];  // the ones the lab serves
  function logo(name, x, y, size) {
    if (!LOGOS.includes(name)) return null;
    const img = put("idle-logo", x, y, { tag: "img", w: size, h: size });
    img.alt = "";
    img.onerror = () => img.remove();
    img.src = `/logos/${encodeURIComponent(str(name))}.png`;
    return img;
  }
  const TONES = { normal: "normal", good: "good", warn: "warn", ahead: "warn", over: "over", dim: "dim" };
  const tone = (value) => TONES[value] || "normal";

  // ---- the beaver: 64 by 48 pixel art, ported from watch.js (moods: idle, finished, sleep) ------------------------
  const PALETTE = { fur: "#8A5A35", darkFur: "#5B3A22", belly: "#DDB98E", tooth: "#F6A23A", darkTooth: "#E48A22",
    nose: "#2A1A12", white: "#FFF8EC", log: "#A9743F", darkLog: "#74491F", lightLog: "#C08A52" };
  const SKIES = { idle: "#C5DECF", finished: "#FFE680", sleep: "#22343A" };
  function pen(canvas) {
    const c = canvas.getContext("2d");
    const rect = (x, y, w, h, color) => { c.fillStyle = color; c.fillRect(x, y, w, h); };
    const round = (x, y, w, h, color) => { rect(x + 2, y, w - 4, h, color); rect(x + 1, y + 1, w - 2, h - 2, color); rect(x, y + 2, w, h - 4, color); };
    return { c, rect, round };
  }
  function beaver(x, y, w, h, mood, withSky = true) {
    const canvas = put("idle-px", x, y, { tag: "canvas", w, h });
    canvas.width = 64;
    canvas.height = 48;
    canvas.setAttribute("aria-hidden", "true");
    const { rect, round } = pen(canvas);
    const { fur, darkFur, belly, tooth, darkTooth, nose, white, log, darkLog, lightLog } = PALETTE;
    if (withSky) {
      rect(0, 0, 64, 48, SKIES[mood] || SKIES.idle);
      rect(0, 41, 64, 7, log); rect(0, 41, 64, 1, lightLog); rect(0, 43, 64, 1, darkLog); rect(0, 46, 64, 1, darkLog);
      for (let i = 0; i < 6; i++) { rect(4 + i * 11, 41, 1, 2, darkLog); rect(9 + i * 11, 44, 1, 2, darkLog); }
    }
    const head = 9;
    round(40, 33, 11, 7, darkFur);
    for (let i = 0; i < 3; i++) { rect(43 + i * 3, 35, 1, 1, fur); rect(42 + i * 3, 37, 1, 1, fur); }
    rect(25, 40, 4, 1, darkFur); rect(35, 40, 4, 1, darkFur);
    round(23, 26, 18, 14, fur); round(27, 29, 10, 10, belly);
    round(20, head - 2, 6, 6, darkFur); round(38, head - 2, 6, 6, darkFur);
    rect(22, head - 1, 2, 2, "#C99072"); rect(40, head - 1, 2, 2, "#C99072");
    round(21, head, 22, 17, fur); round(26, head + 9, 12, 8, belly);
    rect(30, head + 9, 4, 2, nose);
    const open = mood === "finished";
    if (open) rect(29, head + 12, 6, 4, nose); else rect(29, head + 11, 6, 1, darkFur);
    rect(30, head + 12, 2, open ? 2 : 3, tooth); rect(32, head + 12, 2, open ? 2 : 3, darkTooth);
    const eye = (ex, ey) => {
      if (mood === "sleep") rect(ex - 1, ey + 1, 4, 1, nose);
      else if (mood === "finished") { rect(ex - 1, ey + 1, 1, 1, nose); rect(ex, ey, 2, 1, nose); rect(ex + 2, ey + 1, 1, 1, nose); }
      else { rect(ex, ey, 2, 3, nose); rect(ex, ey, 1, 1, white); }
    };
    eye(26, head + 5); eye(36, head + 5);
    rect(21, 29, 3, 5, darkFur); rect(40, 29, 3, 5, darkFur);
    return canvas;
  }
  // A pixel burrito, 32 by 14 art pixels: tan wrap with fold lines, the open end showing the filling in stripes.
  function burrito(x, y) {
    const canvas = put("idle-px", x, y, { tag: "canvas", w: 64, h: 28 });
    canvas.width = 32;
    canvas.height = 14;
    canvas.setAttribute("aria-hidden", "true");
    const { rect, round } = pen(canvas);
    round(0, 1, 28, 12, "#D9B07A");
    rect(2, 1, 24, 1, "#EBCB98");
    rect(2, 12, 24, 1, "#B88A50");
    for (const k of [7, 14, 21]) { rect(k, 3, 1, 3, "#B88A50"); rect(k + 1, 6, 1, 3, "#B88A50"); rect(k + 2, 9, 1, 2, "#B88A50"); }
    round(24, 0, 8, 14, "#C99A5E");
    rect(26, 2, 4, 2, "#6DBE45");
    rect(26, 4, 4, 2, "#E2553D");
    rect(26, 6, 4, 2, "#F2C14E");
    rect(26, 8, 4, 2, "#7A4A2A");
    rect(26, 10, 4, 2, "#F4EFE2");
    return canvas;
  }

  // ---- the usage bar, as the board draws it (firmware usageBar: kBarTop 206, line 6 above, logo 22) -----------------
  function usageBar() {
    if (!usage.length) return;
    put("idle-rule", 14, 200, { w: 292, h: 1 });
    const bar = put("idle-usage", 14, 206, { w: 292, h: 24 });
    for (const group of usage) {
      const items = Array.isArray(group && group.items) ? group.items : [];
      if (!items.length) continue;
      const box = el("span", "idle-usage-group");
      if (LOGOS.includes(group.logo)) {
        const img = el("img", "idle-usage-logo");
        img.alt = "";
        img.src = `/logos/${group.logo}.png`;
        box.append(img);
      }
      for (const item of items) {
        const t = group.stale ? "dim" : tone(item.tone);
        const pct = clamp(int(item.pct), 0, 999);
        const cell = el("span", "idle-usage-item");
        const line = el("span", "idle-usage-text");
        line.append(el("span", "idle-dim", `${str(item.label)} `), el("span", `idle-t-${t}`, `${pct}%`));
        const meter = el("span", "idle-usage-meter"), fill = el("span", `idle-bg-${t}`);
        fill.style.width = `${clamp(pct, 0, 100)}%`;
        meter.append(fill);
        cell.append(line, meter);
        box.append(cell);
      }
      bar.append(box);
    }
  }
  // Like the firmware: a group shows only when its logo and first number fit; numbers that do not fit are dropped.
  function fitUsage() {
    const bar = lcd.querySelector(".idle-usage");
    if (!bar) return;
    const right = bar.clientWidth;
    let full = false;
    for (const group of [...bar.children]) {
      if (full) { group.remove(); continue; }
      const cells = [...group.querySelectorAll(".idle-usage-item")];
      if (!cells.length || cells[0].offsetLeft + cells[0].offsetWidth > right) { group.remove(); full = true; continue; }
      for (const cell of cells) {
        if (full || cell.offsetLeft + cell.offsetWidth > right) { cell.remove(); full = true; }
      }
    }
  }

  const hourLabel = (h) => { const hour = ((h % 24) + 24) % 24; return `${hour % 12 || 12}${hour < 12 ? "a" : "p"}`; };
  function age(seconds) {
    const s = Math.max(0, int(seconds));
    if (s < 60) return "now";
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    if (s < 86400) return `${Math.floor(s / 3600)}h`;
    return `${Math.floor(s / 86400)}d`;
  }
  const sinceReceipt = (now) => Math.max(0, Math.floor((now - receivedAt) / 1000));

  // ---- the views ---------------------------------------------------------------------------------------------------
  const DRAW = {
    today(d) {
      beaver(8, 8, 96, 72, "idle");
      put("idle-b", 116, 8, { fs: 34, w: 148, text: d.busy });
      put("idle-dim", 117, 50, { fs: 13, w: 195, text: "of agent work today" });
      put("idle-dim", 117, 67, { fs: 12, w: 195, text: d.peak });
      const hours = (Array.isArray(d.hours) ? d.hours : []).slice(0, 24).map((m) => clamp(Number(m) || 0, 0, 60));
      const slots = clamp(Math.max(int(d.slots), hours.length), 1, 24);
      const start = clamp(int(d.start, 8), 0, 23);
      const gap = slots > 16 ? 2 : 4, width = (296 - gap * (slots - 1)) / slots, base = 161;
      put("idle-axis", 12, base, { w: 296, h: 1 });
      for (let i = 0; i < slots; i++) {
        const x = 12 + i * (width + gap);
        if (i >= hours.length) { put("idle-bar later", x, base - 3, { w: width, h: 3 }); continue; }
        const now = i === hours.length - 1;
        const h = Math.max(now ? 3 : 0, Math.round((hours[i] / 60) * 64));
        if (h) put(`idle-bar${now ? " now" : ""}`, x, base - h, { w: width, h });
      }
      for (let i = 0; i < slots; i += 2) put("idle-dim", 12 + i * (width + gap), 166, { fs: 10, w: 2 * width + gap, text: hourLabel(start + i) });
      put("", 12, 186, { fs: 12, w: 296, text: d.line });
      usageBar();
    },

    limits(d) {
      beaver(8, 8, 48, 36, "idle");
      put("idle-b", 66, 10, { fs: 17, w: 196, text: d.title });
      put("idle-dim", 66, 31, { fs: 11, w: 246, text: d.sub });
      let y = 56;
      for (const group of Array.isArray(d.groups) ? d.groups : []) {
        const rows = Array.isArray(group && group.rows) ? group.rows : [];
        if (!rows.length || y + 16 > 240) continue;
        logo(group.logo, 10, y, 20);
        for (const row of rows) {
          const note = str(row.note);
          if (y + (note ? 26 : 16) > 240) break;
          const t = tone(row.tone), pct = clamp(int(row.pct), 0, 999);
          put("", 38, y, { fs: 12, w: 62, text: row.label });
          const meter = put("idle-meter", 104, y + 5, { w: 150, h: 7 });
          const fill = el("b", `idle-bg-${t}`);
          fill.style.width = `${clamp(pct, 0, 100)}%`;
          meter.append(fill);
          put(`idle-b idle-t-${t}`, 262, y, { fs: 12, w: 50, text: `${pct}%` });
          if (note) put("idle-dim", 104, y + 14, { fs: 10, w: 206, text: note });
          y += note ? 32 : 24;
        }
        y += 8;
      }
    },

    queue(d, now) {
      beaver(8, 8, 48, 36, "idle");
      put("idle-b", 66, 10, { fs: 17, w: 196, text: d.title });
      put("idle-dim", 66, 31, { fs: 11, w: 246, text: d.sub });
      const rows = (Array.isArray(d.rows) ? d.rows : []).slice(0, 3);
      if (!rows.length) put("idle-dim idle-center", 0, 112, { fs: 13, w: W, text: d.empty });
      rows.forEach((row, i) => {
        const y = 58 + i * 42;
        const kind = ["fail", "you", "ready", "run", "wait"].includes(row.icon) ? row.icon : "wait";
        const icon = put(`idle-qi idle-qi-${kind}`, 10, y + 4, { w: 14, h: 14 });
        if (kind === "run") icon.append(el("i"), el("i"), el("i"));
        put("", 32, y, { fs: 13, w: 230, text: row.title });
        put("idle-dim", 32, y + 17, { fs: 11, w: 276, text: row.where });
        put("idle-dim idle-right", 266, y, { fs: 11, w: 42, text: age(int(row.age) + sinceReceipt(now)) });
      });
      if (d.footer) put("idle-dim", 10, 214, { fs: 11, w: 300, text: d.footer });
    },

    dam(d) {
      put("idle-b", 12, 10, { fs: 17, w: 248, text: d.title });
      put("idle-dim", 12, 32, { fs: 11, w: 296, text: d.sub });
      put("idle-water", 0, 150, { w: W, h: 56 });
      put("idle-ripple", 24, 166, { w: 40 }); put("idle-ripple", 96, 180, { w: 28 }); put("idle-ripple", 40, 194, { w: 34 });
      // One log per merged PR, stacked like a dam, narrower as it rises; a dashed outline where the next one goes.
      const logs = clamp(int(d.logs), 0, 8);
      const step = logs > 1 ? Math.min(18, Math.floor((162 - 50) / (logs - 1))) : 18;
      const slot = (i) => { const w = 124 - i * 10, center = 240 + i * 3; return { x: center - w / 2, y: 162 - i * step, w }; };
      for (let i = 0; i < logs; i++) { const s = slot(i); put("idle-log", s.x, s.y, { w: s.w, h: 16 }); }
      if (logs < 8) {
        const s = slot(logs), y = logs ? s.y - 4 : s.y;
        if (y >= 50) put("idle-next", s.x + 5, y, { w: s.w - 10, h: 16 });
      }
      beaver(96, 91, 96, 72, "finished", false);
      const lines = [];
      if (!logs && d.empty) lines.push({ text: d.empty, cls: "idle-dim" });
      if (d.ticker) lines.push({ text: d.ticker, cls: "", check: /\bmerged\b/i.test(str(d.ticker)) });
      lines.forEach((line, i) => {
        const y = lines.length > 1 ? 209 + i * 15 : 214;
        const node = put(line.cls, 12, y, { fs: lines.length > 1 ? 11 : 12, w: 296 });
        if (line.check) node.append(el("span", "idle-t-good", "✓ "));
        node.append(str(line.text));
      });
    },

    hungry(d) {
      beaver(8, 8, 96, 72, "idle");
      put("idle-b", 116, 10, { fs: 32, w: 148, text: d.title || "Hungry?" });
      burrito(118, 52);
      put("", 12, 94, { fs: 13, w: 296, text: d.line });
      if (d.hint) {
        put("idle-hint", 12, 120, { w: 296, h: 36 });
        put("idle-mic-head", 25, 126, { w: 6, h: 10 });
        put("idle-mic-arc", 22, 131, { w: 12, h: 9 });
        put("idle-mic-stem", 27.25, 140, { w: 1.5, h: 3 });
        put("idle-mic-stem", 24, 143, { w: 8, h: 1.5 });
        put("", 42, 130, { fs: 13, w: 258, text: d.hint });
      }
      put("idle-dim", 12, 186, { fs: 11, w: 296, text: d.last });
      put("idle-dim", 12, 204, { fs: 11, w: 296, text: d.note });
    },

    night(d, now) {
      const clock = clockText(now);
      if (clock) {
        const node = put("idle-b idle-center idle-clock", 0, 46, { fs: 58, w: W });
        node.append(clock[0], el("span", "idle-ampm", clock[1]));
      }
      put("idle-dim idle-center", 0, 124, { fs: 12, w: W, text: d.line1 });
      put("idle-dim idle-center", 0, 142, { fs: 12, w: W, text: d.line2 });
      beaver(128, 172, 64, 48, "sleep").classList.add("idle-asleep");
      put("idle-zz", 196, 170, { fs: 11, text: "z" });
      put("idle-zz", 204, 160, { fs: 14, text: "z" });
    },
  };

  function clockText(now) {
    const base = Number(idle && idle.clock);
    if (!Number.isFinite(base)) return null;
    const t = (((Math.floor(base) + sinceReceipt(now)) % 86400) + 86400) % 86400;
    const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60);
    return [`${h % 12 || 12}:${String(m).padStart(2, "0")}`, h < 12 ? "AM" : "PM"];
  }

  function dots(list, current) {
    const n = list.length, size = 5, gap = 5;
    const box = put("idle-dots", 310 - (n * size + (n - 1) * gap), 5, { h: size });
    for (const name of list) box.append(el("i", name === current ? "on" : ""));
  }

  // ---- what shows, and when ----------------------------------------------------------------------------------------
  const isObject = (value) => !!value && typeof value === "object";
  function views() {
    const order = Array.isArray(idle && idle.order) ? idle.order : [];
    return order.filter((name, i) => VIEWS.includes(name) && order.indexOf(name) === i && isObject(idle[name]));
  }
  function isNight(now) {
    const wait = Number(idle.night_in);
    return isObject(idle.night) && Number.isFinite(wait) && wait >= 0 && now - receivedAt >= wait * 1000
      && now - lastTouch >= QUIET_MS;
  }
  // Agent events win: an active idle, no card, and the lab connected (watch.js marks the screen "no_backend").
  const carouselAllowed = () => !!idle && idle.active === true && !card && screen.dataset.mood !== "no_backend";

  function update() {
    const now = Date.now();
    const list = idle ? views() : [];
    const allowed = carouselAllowed();
    nightShown = allowed && isNight(now);
    const visible = allowed && (nightShown || list.length > 0);
    root.hidden = !visible;
    nav.hidden = !visible || list.length < 2;
    if (!visible) { drawnKey = ""; return; }
    // After a minute without a touch (or when the view went away) it is back on home; a new home takes over the same way.
    if (now - lastTouch >= QUIET_MS || !list.includes(view)) view = list.includes(idle.home) ? idle.home : list[0];
    const name = nightShown ? "night" : view;
    const rows = name === "queue" && Array.isArray(idle.queue.rows) ? idle.queue.rows : [];
    const live = name === "night" ? clockText(now) : rows.map((r) => age(int(r && r.age) + sinceReceipt(now)));
    const key = JSON.stringify([name, list, idle[name], name === "today" ? usage : null, live]);
    root.setAttribute("aria-label", nightShown ? "Night" : `Idle view ${list.indexOf(name) + 1} of ${list.length}`);
    if (key === drawnKey) return;
    drawnKey = key;
    lcd.replaceChildren();
    lcd.classList.toggle("night", name === "night");
    lcd.dataset.view = name;
    DRAW[name](idle[name], now);
    if (name !== "night" && list.length > 1) dots(list, name);
    if (name === "today") fitUsage();
  }

  function step(delta) {
    lastTouch = Date.now();
    if (nightShown) { update(); return; }  // the first touch on Night only wakes the carousel
    const list = views();
    if (list.length < 2) return;
    const i = Math.max(0, list.indexOf(view));
    view = list[(i + delta + list.length) % list.length];
    update();
  }

  // Swipe: more than 40 device pixels sideways (and 1.5 times the vertical) moves; anything else stays a tap, which
  // watch.js sends as today. A swipe, or the touch that wakes Night, sends nothing.
  let press = null, swallow = false;
  root.addEventListener("pointerdown", (event) => {
    swallow = false;
    press = null;
    if (nightShown) { swallow = true; step(0); return; }
    lastTouch = Date.now();
    press = { id: event.pointerId, x: event.clientX, y: event.clientY };
    try { root.setPointerCapture(event.pointerId); } catch {}
  });
  root.addEventListener("pointermove", (event) => {
    if (!press || press.id !== event.pointerId) return;
    const scale = root.clientWidth / W || 1;
    const dx = (event.clientX - press.x) / scale, dy = (event.clientY - press.y) / scale;
    if (Math.abs(dx) > SWIPE && Math.abs(dx) > 1.5 * Math.abs(dy)) {
      press = null;
      swallow = true;
      step(dx < 0 ? 1 : -1);
    }
  });
  for (const type of ["pointerup", "pointercancel"]) root.addEventListener(type, () => { press = null; });
  root.addEventListener("click", (event) => {
    if (swallow) { event.stopPropagation(); swallow = false; }
  });
  prev.addEventListener("click", () => step(-1));
  next.addEventListener("click", () => step(1));

  // The clock, the ages, Night and the minute back to home move on their own; a lost connection hides the carousel.
  setInterval(update, 1000);
  new MutationObserver(update).observe(screen, { attributes: true, attributeFilter: ["data-mood"] });

  window.beaverIdle = {
    render(board) {
      idle = isObject(board) && isObject(board.idle) ? board.idle : null;
      usage = isObject(board) && Array.isArray(board.usage) ? board.usage : [];
      card = isObject(board) && !!board.card;
      receivedAt = Date.now();
      update();
    },
  };
})();
