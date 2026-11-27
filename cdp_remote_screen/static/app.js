"use strict";

// The token comes in the address fragment of the link the server printed; it is kept for later visits.
const token = location.hash.slice(1) || localStorage.getItem("remote-screen-token") || "";
if (location.hash.length > 1) localStorage.setItem("remote-screen-token", token);

const $ = (id) => document.getElementById(id);
const picture = $("picture"), screenBox = $("screen"), keys = $("keys"), hint = $("hint"), message = $("message");
const urlInput = $("url"), tabsBox = $("tabs");
const phone = matchMedia("(pointer: coarse)").matches;

let messageTimer = null;
function say(text) {
  message.textContent = text || "";
  clearTimeout(messageTimer);
  if (text) messageTimer = setTimeout(() => { message.textContent = ""; }, 6000);
}

// Actions run one after the other. With `skipIfBusy` an action is dropped while two are waiting (moves, sizes).
let busy = 0, queue = Promise.resolve();
function act(action, data, skipIfBusy) {
  if (skipIfBusy && busy > 1) return queue;
  busy++;
  const body = JSON.stringify(Object.assign({ action }, data || {}));
  queue = queue
    .then(() => fetch("/do", { method: "POST", headers: { "Content-Type": "application/json", "X-Token": token }, body }))
    .then((r) => (r.ok ? r.json() : { ok: false, error: r.status === 403 ? "Token missing or wrong" : "HTTP " + r.status }))
    .then((j) => { busy--; if (!j.ok) say(j.error); return j; }, () => { busy--; say("Server not reachable"); });
  return queue;
}

// ---------------------------------------------------------------- picture

// One picture at a time: the next request goes out only after the current picture is shown, so nothing piles up
// on a slow connection. At most 6 pictures per second on a phone, 8 on a desktop.
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
let running = false, looping = false, frameNumber = -1, shownUrl = null;
function size() {
  const width = Math.round(screenBox.clientWidth) || 360;
  const height = Math.round(Math.min(window.innerHeight * 0.72, width * 2.1));
  return { width, height, dpr: window.devicePixelRatio || 2 };
}
function sendView() { act("view", phone ? size() : { off: 1 }, true); }
function show(blob) {
  return new Promise((done) => {
    const url = URL.createObjectURL(blob);
    picture.onload = picture.onerror = () => {
      if (shownUrl) URL.revokeObjectURL(shownUrl);
      shownUrl = url;
      done();
    };
    picture.src = url;
  });
}
async function pictures() {
  if (looping) return;
  looping = true;
  while (running) {
    const started = performance.now();
    try {
      const r = await fetch("/frame?after=" + frameNumber, { headers: { "X-Token": token }, cache: "no-store" });
      if (r.status === 403) { hint.hidden = false; hint.textContent = "Token missing or wrong."; break; }
      if (r.status === 200) {
        frameNumber = Number(r.headers.get("X-Frame"));
        await show(await r.blob());
        hint.hidden = true;
      }
    } catch (error) {
      hint.hidden = false;
      hint.textContent = "Connection lost, trying again ...";
      await sleep(2000);
    }
    const rest = 1000 / (phone ? 6 : 8) - (performance.now() - started);
    if (rest > 0) await sleep(rest);
  }
  looping = false;
}
function start() {
  if (!token) { hint.textContent = "Open the link with the token that the server printed at start."; return; }
  running = true;
  sendView();
  pictures();
}
function stop() { running = false; }

document.addEventListener("visibilitychange", () => (document.hidden ? stop() : start()));
let turn = null;
window.addEventListener("resize", () => {
  clearTimeout(turn);
  turn = setTimeout(() => { if (phone && running) sendView(); }, 300);
});

// ---------------------------------------------------------------- pointer: tap, hold, swipe, drag, wheel

function point(e) {
  const r = picture.getBoundingClientRect();
  const clamp = (v) => Math.max(0, Math.min(1, v));
  return { x: clamp((e.clientX - r.left) / (r.width || 1)), y: clamp((e.clientY - r.top) / (r.height || 1)) };
}
function ratio() { return phone ? 1 : (picture.naturalWidth || 1) / (picture.clientWidth || 1); }

let finger = null, mouseDown = false;
let wheel = { dx: 0, dy: 0, at: null, timer: null };
function scroll(dx, dy, at) {
  wheel.dx += dx * ratio();
  wheel.dy += dy * ratio();
  wheel.at = at;
  if (wheel.timer) return;
  wheel.timer = setTimeout(() => {
    act("wheel", { dx: Math.round(wheel.dx), dy: Math.round(wheel.dy), x: wheel.at.x, y: wheel.at.y });
    wheel = { dx: 0, dy: 0, at: null, timer: null };
  }, 50);
}
function focusKeys() { keys.focus({ preventScroll: true }); }

picture.addEventListener("pointerdown", (e) => {
  if (e.button !== 0) return;
  e.preventDefault();
  const at = point(e);
  if (e.pointerType === "touch") {
    finger = { at, x: e.clientX, y: e.clientY, lastX: e.clientX, lastY: e.clientY, swipe: false, hold: false };
    finger.timer = setTimeout(() => {
      if (finger && !finger.swipe) { finger.hold = true; act("down", at); } // press and hold
    }, 450);
    return;
  }
  mouseDown = true;
  act("down", at);
});
picture.addEventListener("pointermove", (e) => {
  if (e.pointerType === "touch") {
    if (!finger) return;
    if (!finger.swipe && !finger.hold && Math.hypot(e.clientX - finger.x, e.clientY - finger.y) > 10) {
      finger.swipe = true;
      clearTimeout(finger.timer);
    }
    if (finger.hold) act("move", point(e), true);
    else if (finger.swipe) scroll(finger.lastX - e.clientX, finger.lastY - e.clientY, finger.at);
    finger.lastX = e.clientX;
    finger.lastY = e.clientY;
    return;
  }
  if (mouseDown) act("move", point(e), true); // drag
});
function release(e) {
  if (e.pointerType === "touch") {
    if (!finger) return;
    clearTimeout(finger.timer);
    if (finger.hold) act("up", point(e));
    else if (!finger.swipe) { act("click", finger.at); focusKeys(); }
    finger = null;
    return;
  }
  if (!mouseDown) return;
  mouseDown = false;
  act("up", point(e));
  focusKeys();
}
picture.addEventListener("pointerup", release);
picture.addEventListener("pointercancel", () => { if (finger) clearTimeout(finger.timer); finger = null; });
picture.addEventListener("contextmenu", (e) => e.preventDefault());
picture.addEventListener("wheel", (e) => { e.preventDefault(); scroll(e.deltaX, e.deltaY, point(e)); }, { passive: false });

// ---------------------------------------------------------------- keyboard

const SPECIAL = new Set(["Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft",
  "ArrowRight", "Home", "End", "PageUp", "PageDown"]);
let typed = "", typedTimer = null;
function flush() {
  clearTimeout(typedTimer);
  typedTimer = null;
  if (typed) { const text = typed; typed = ""; act("type", { text }); }
}
keys.addEventListener("keydown", (e) => {
  if (e.isComposing || e.key === "Unidentified" || e.key === "Process") return; // phones: the input event follows
  const shortcut = e.ctrlKey ? "Control+" : e.metaKey ? "Meta+" : "";
  if (shortcut && /^[acxyz]$/i.test(e.key)) {
    e.preventDefault();
    flush();
    act("key", { key: shortcut + (e.shiftKey ? "Shift+" : "") + e.key.toLowerCase() });
    return;
  }
  if (SPECIAL.has(e.key)) {
    e.preventDefault();
    flush();
    act("key", { key: (e.shiftKey ? "Shift+" : "") + e.key });
    return;
  }
  if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    typed += e.key;
    if (!typedTimer) typedTimer = setTimeout(flush, 60);
  }
});
keys.addEventListener("input", () => {
  if (!keys.value) return;
  flush();
  act("type", { text: keys.value });
  keys.value = "";
});
keys.addEventListener("paste", (e) => {
  e.preventDefault();
  const text = (e.clipboardData || window.clipboardData).getData("text");
  if (text) { flush(); act("type", { text }); }
});
keys.addEventListener("focus", () => screenBox.classList.add("typing"));
keys.addEventListener("blur", () => screenBox.classList.remove("typing"));
$("keyboard").addEventListener("click", focusKeys);

// ---------------------------------------------------------------- address bar, buttons, tabs

$("address").addEventListener("submit", (e) => {
  e.preventDefault();
  const url = urlInput.value.trim();
  if (url) act("goto", { url });
  urlInput.blur();
});
document.querySelectorAll("[data-action]").forEach((b) => b.addEventListener("click", () => act(b.dataset.action)));

function showTabs(tabs) {
  tabsBox.replaceChildren(...tabs.map((t) => {
    const item = document.createElement("span");
    item.className = "tab" + (t.active ? " active" : "");
    const pick = document.createElement("button");
    pick.type = "button";
    pick.textContent = t.title || "New tab";
    pick.addEventListener("click", () => act("tab", { i: t.i }));
    item.append(pick);
    if (tabs.length > 1) {
      const close = document.createElement("button");
      close.type = "button";
      close.className = "close";
      close.textContent = "x";
      close.setAttribute("aria-label", "Close tab");
      close.addEventListener("click", () => act("close_tab", { i: t.i }));
      item.append(close);
    }
    return item;
  }));
}

function poll() {
  if (!token || document.hidden) return;
  fetch("/state", { headers: { "X-Token": token }, cache: "no-store" })
    .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
    .then((s) => {
      if (s.browser !== "on") {
        hint.hidden = false;
        hint.textContent = "No browser reachable. Is it running with a DevTools port?";
        return;
      }
      if (document.activeElement !== urlInput) urlInput.value = s.url || "";
      document.title = s.title ? s.title + " - Remote screen" : "Remote screen";
      showTabs(s.tabs || []);
      if (!(s.tabs || []).length) { hint.hidden = false; hint.textContent = "No tab open. Enter an address."; }
    })
    .catch((status) => { if (status === 403) say("Token missing or wrong"); });
}
setInterval(poll, 1000);
poll();
start();
