// NDAKUBET Local Session Bridge — MV3 service worker.
//
// Architectural invariants:
//
//   1. We never read, export, or copy cookies or sessionStorage out
//      of Chrome.  The ``cookies`` permission is deliberately NOT
//      requested, so this extension *cannot* enumerate them even if
//      a future bug tried to.  The user's Betway session stays inside
//      the user's Chrome where it belongs.
//
//   2. We act only inside a tab the user has EXPLICITLY attached by
//      clicking the popup's "Attach this tab" button.  No background
//      tab is ever driven, no other site is ever touched.
//
//   3. We talk to the local Companion through a Native Messaging
//      Host (``com.ndakubet.companion``) over stdio.  Chrome launches
//      the host, so there is no inbound port on the user's machine
//      and no public exposure of anything.
//
//   4. When the content script says Cloudflare / CAPTCHA / MFA is
//      showing, we PAUSE automation and tell the Companion.  We never
//      click, submit, or interact with the challenge.
//
//   5. Every open/close/command is logged to the service-worker
//      console for the user to audit via ``chrome://extensions``.
//
// Nothing in this file forges a user-agent, hides navigator.webdriver,
// strips automation indicators, or bypasses any security control.

import { DOM_ACTIONS } from "./dom_actions.js";

// Explicit list of allowed Betway hosts — must stay in sync with
// manifest.json ``host_permissions`` and ``content_scripts.matches``.
// Chrome MV3 does not accept wildcard TLD patterns like ``*.betway.co.*``,
// so every regional product is enumerated.
const BETWAY_HOST_RE =
  /^https:\/\/([^/]+\.)?betway\.(com|co\.za|com\.gh|ca)(?::\d+)?\//i;

const NATIVE_HOST = "com.ndakubet.companion";
const RECONNECT_MIN_MS  = 1500;
const RECONNECT_MAX_MS  = 30_000;

// ─── Attached-tab state ───────────────────────────────────────────
// Only mutated from the popup UI (user gesture) or when the attached
// tab closes / navigates away.  Persisted in chrome.storage.session
// so a service-worker eviction doesn't lose the attachment.
let attachedTabId = null;
let paused        = false;
let pausedReason  = "";

// Companion → host → extension → host → companion self-test, started
// by the Companion after "Attach this tab".  "ok" is set ONLY when the
// Companion confirms it received our reply (bridge.roundtrip.ok).
const ROUNDTRIP_TIMEOUT_MS = 10_000;
let roundTrip = { state: null, request_id: null, gen: 0 };

function startRoundTripWait() {
  const gen = roundTrip.gen + 1;
  roundTrip = { state: "pending", request_id: null, gen };
  setTimeout(() => {
    if (roundTrip.gen === gen && roundTrip.state === "pending") {
      roundTrip.state = "failed";
      warn("round trip: no reply within", ROUNDTRIP_TIMEOUT_MS, "ms");
    }
  }, ROUNDTRIP_TIMEOUT_MS);
}

// Keep a screenshot data URL under SHOT_MAX_CHARS (well inside the 1 MiB
// native-messaging frame): scale it down and lower the JPEG quality.
const SHOT_MAX_CHARS = 700 * 1024;
async function fitScreenshot(dataUrl) {
  if (!dataUrl || dataUrl.length <= SHOT_MAX_CHARS) return dataUrl;
  try {
    const bmp = await createImageBitmap(await (await fetch(dataUrl)).blob());
    let scale = Math.min(1, 1280 / bmp.width);
    for (const quality of [0.5, 0.4, 0.3]) {
      const w = Math.max(1, Math.round(bmp.width * scale));
      const h = Math.max(1, Math.round(bmp.height * scale));
      const canvas = new OffscreenCanvas(w, h);
      canvas.getContext("2d").drawImage(bmp, 0, 0, w, h);
      const buf = new Uint8Array(await (await canvas.convertToBlob({ type: "image/jpeg", quality })).arrayBuffer());
      let bin = "";
      for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode(...buf.subarray(i, i + 0x8000));
      const out = "data:image/jpeg;base64," + btoa(bin);
      if (out.length <= SHOT_MAX_CHARS) return out;
      scale *= 0.75;
    }
  } catch (e) {
    log("screenshot shrink failed: " + e);
  }
  return null;
}

async function loadState() {
  const s = await chrome.storage.session.get(["attachedTabId", "paused", "pausedReason"]);
  attachedTabId = s.attachedTabId || null;
  paused        = !!s.paused;
  pausedReason  = s.pausedReason || "";
}
async function saveState() {
  await chrome.storage.session.set({ attachedTabId, paused, pausedReason });
}

function stamp() { return new Date().toISOString(); }
function log(...args)  { console.log(`[${stamp()}] bridge`, ...args); }
function warn(...args) { console.warn(`[${stamp()}] bridge`, ...args); }
function err(...args)  { console.error(`[${stamp()}] bridge`, ...args); }

// ─── Native host port management ─────────────────────────────────
let port = null;
let backoff = RECONNECT_MIN_MS;

function connectNative() {
  try {
    port = chrome.runtime.connectNative(NATIVE_HOST);
    log("native host connected");
    backoff = RECONNECT_MIN_MS;
    port.onMessage.addListener(onNativeMessage);
    port.onDisconnect.addListener(() => {
      const lastErr = chrome.runtime.lastError?.message;
      warn("native host disconnected", lastErr || "");
      port = null;
      setTimeout(connectNative, backoff);
      backoff = Math.min(backoff * 2, RECONNECT_MAX_MS);
    });
    port.postMessage({ type: "bridge.hello", version: chrome.runtime.getManifest().version });
  } catch (e) {
    err("connectNative failed:", e);
    setTimeout(connectNative, backoff);
    backoff = Math.min(backoff * 2, RECONNECT_MAX_MS);
  }
}

function send(msg) {
  if (!port) {
    warn("drop (no port):", msg?.type);
    return;
  }
  port.postMessage(msg);
}

// ─── Command dispatch — Companion → extension ────────────────────
//
// Every command runs ONLY in `attachedTabId`.  Without an attachment
// the command fails fast; the user must press "Attach this tab" in
// the popup first.  Verification pauses override every command.
async function onNativeMessage(msg) {
  if (!msg || typeof msg !== "object") return;
  log("← native", msg.type);

  const reqId = msg.request_id || null;
  const reply = (payload) => send({ ...payload, request_id: reqId });

  try {
    switch (msg.type) {

      case "bridge.ping":
        return reply({ type: "bridge.pong" });

      case "bridge.roundtrip":
        roundTrip.request_id = reqId;
        return reply({ type: "bridge.roundtrip.result" });

      case "bridge.roundtrip.ok":
        if (reqId && reqId === roundTrip.request_id) {
          roundTrip.state = "ok";
          log("round trip OK", reqId);
        }
        return;

      case "bridge.status":
        return reply({
          type: "bridge.status.result",
          attached_tab_id: attachedTabId,
          paused,
          paused_reason: pausedReason,
        });

      case "bridge.exec": {
        // msg.action names one of the packaged DOM_ACTIONS; msg.args is
        // JSON data.  No source text is ever accepted or evaluated.
        const action = String(msg.action || "");
        if (!Object.hasOwn(DOM_ACTIONS, action)) {
          return reply({ type: "bridge.error", code: "unknown_action", detail: action });
        }
        if (!attachedTabId)   return reply({ type: "bridge.error", code: "no_tab" });
        if (paused)           return reply({ type: "bridge.paused", reason: pausedReason });
        const tab = await safeGetTab(attachedTabId);
        if (!tab)             return reply({ type: "bridge.error", code: "tab_closed" });
        // Runs in the tab's ISOLATED world — it CANNOT reach page
        // cookies or the real page scope; DOM read/write only.
        const [frame] = await chrome.scripting.executeScript({
          target: { tabId: attachedTabId },
          world:  "ISOLATED",
          func:   DOM_ACTIONS[action],
          args:   [msg.args || {}],
        });
        return reply({ type: "bridge.exec.result", action, result: frame?.result ?? null });
      }

      case "bridge.navigate": {
        if (!attachedTabId)   return reply({ type: "bridge.error", code: "no_tab" });
        if (paused)           return reply({ type: "bridge.paused", reason: pausedReason });
        const url = String(msg.url || "");
        if (!BETWAY_HOST_RE.test(url)) {
          return reply({ type: "bridge.error", code: "bad_origin" });
        }
        const loaded = waitForTabComplete(attachedTabId);
        await chrome.tabs.update(attachedTabId, { url });
        const outcome = await loaded;
        if (outcome !== "complete") {
          return reply({ type: "bridge.navigate.result", ok: false, reason: "load_timeout" });
        }
        if (!attachedTabId)   return reply({ type: "bridge.error", code: "tab_detached" });
        return reply({ type: "bridge.navigate.result", ok: true });
      }

      case "bridge.screenshot": {
        if (!attachedTabId)   return reply({ type: "bridge.error", code: "no_tab" });
        const tab = await safeGetTab(attachedTabId);
        if (!tab)             return reply({ type: "bridge.error", code: "tab_closed" });
        // A frame over the native host's 1 MiB limit never arrives (the slip
        // record then saves no screenshot): shrink large captures first.
        const data = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "jpeg", quality: 60 });
        return reply({ type: "bridge.screenshot.result", data_url: await fitScreenshot(data) });
      }

      case "bridge.resume":
        paused = false;
        pausedReason = "";
        await saveState();
        broadcastToAttached({ kind: "resumed" });
        return reply({ type: "bridge.resume.result", ok: true });

      default:
        return reply({ type: "bridge.error", code: "unknown_type", got: msg.type });
    }
  } catch (e) {
    err("command failed", msg.type, e);
    reply({ type: "bridge.error", code: "exception", detail: String(e) });
  }
}

async function safeGetTab(tabId) {
  try { return await chrome.tabs.get(tabId); }
  catch { return null; }
}

// Resolves "complete" when tabs.onUpdated reports status complete for
// tabId, or "timeout" after timeoutMs.  Register BEFORE tabs.update.
const NAV_TIMEOUT_MS = 20_000;
function waitForTabComplete(tabId, timeoutMs = NAV_TIMEOUT_MS) {
  return new Promise((resolve) => {
    const onUpdated = (id, info) => {
      if (id === tabId && info.status === "complete") finish("complete");
    };
    const finish = (outcome) => {
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(onUpdated);
      resolve(outcome);
    };
    const timer = setTimeout(() => finish("timeout"), timeoutMs);
    chrome.tabs.onUpdated.addListener(onUpdated);
  });
}

function broadcastToAttached(event) {
  if (!attachedTabId) return;
  chrome.tabs.sendMessage(attachedTabId, event).catch(() => {});
}

// ─── Verification events from the content script ─────────────────
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return;
  if (!sender.tab || sender.tab.id !== attachedTabId) return;

  switch (msg.type) {
    case "verification.detected":
      paused = true;
      pausedReason = msg.reason || "verification";
      saveState().then(() => {
        warn("PAUSE — verification detected:", pausedReason);
        send({ type: "bridge.verification.detected",
               reason: pausedReason,
               url: sender.tab.url });
      });
      return sendResponse({ ok: true });

    case "verification.cleared":
      if (paused && pausedReason) {
        log("RESUME — verification cleared");
        paused = false;
        pausedReason = "";
        saveState().then(() => {
          send({ type: "bridge.verification.cleared", url: sender.tab.url });
        });
      }
      return sendResponse({ ok: true });

    case "attached.tab":  // popup → background
      if (sender.tab?.id) {
        attachedTabId = sender.tab.id;
        saveState().then(() => {
          log("tab attached:", attachedTabId);
          send({ type: "bridge.tab.attached", tab_id: attachedTabId });
        });
      }
      return sendResponse({ ok: true });
  }
});

// Popup messages are not from a tab, handle separately.
chrome.runtime.onMessage.addListener(async (msg, sender, sendResponse) => {
  if (sender.tab) return;   // tab messages handled above
  if (!msg || typeof msg !== "object") return;

  if (msg.type === "popup.attach") {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (!tab?.url || !BETWAY_HOST_RE.test(tab.url)) {
      return sendResponse({ ok: false, error: "not_betway" });
    }
    attachedTabId = tab.id;
    await saveState();
    startRoundTripWait();
    log("tab attached from popup:", tab.id, tab.url);
    send({ type: "bridge.tab.attached", tab_id: tab.id, url: tab.url });
    return sendResponse({ ok: true, tab_id: tab.id });
  }

  if (msg.type === "popup.detach") {
    const old = attachedTabId;
    attachedTabId = null;
    paused = false;
    pausedReason = "";
    await saveState();
    log("tab detached:", old);
    send({ type: "bridge.tab.detached", tab_id: old });
    return sendResponse({ ok: true });
  }

  if (msg.type === "popup.status") {
    return sendResponse({
      ok: true, attached_tab_id: attachedTabId, paused, paused_reason: pausedReason,
      round_trip: roundTrip.state,
    });
  }
});

// Clean up if the attached tab closes or navigates to a non-Betway origin.
chrome.tabs.onRemoved.addListener((tabId) => {
  if (tabId === attachedTabId) {
    log("attached tab closed");
    attachedTabId = null;
    saveState().then(() => send({ type: "bridge.tab.closed", tab_id: tabId }));
  }
});
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (tabId !== attachedTabId || !changeInfo.url) return;
  if (!BETWAY_HOST_RE.test(changeInfo.url)) {
    warn("attached tab navigated off Betway, detaching:", changeInfo.url);
    attachedTabId = null;
    saveState().then(() => send({ type: "bridge.tab.detached", reason: "left_betway" }));
  }
});

// ─── Boot ────────────────────────────────────────────────────────
loadState().then(() => {
  log("boot v" + chrome.runtime.getManifest().version);
  connectNative();
});
