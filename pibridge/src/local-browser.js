// Shared live browser for PiChat / AI Decision.
//
// A headless Chromium runs next to the bridge (container trmm-prod-browser). The bridge
// owns one isolated browser context per chat, streams the page to the chat window over
// the existing WebSocket (JPEG screencast frames), forwards the technician's mouse and
// keyboard input to the same page, and gives the AI a small browser tool belt.
//
// That is the important difference from MeshCentral Take Control: this is a BROWSER
// (page viewport + address bar + tabs not required), not the whole remote Windows
// desktop. The technician can log into a site in the pop-out window; the AI keeps the
// same cookies/context and can carry on without ever seeing the password.
import crypto from "node:crypto";
import dns from "node:dns/promises";
import { WebSocket } from "ws";
import { defineTool } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const safeJson = (v) => { try { return JSON.stringify(v, null, 2); } catch { return String(v); } };

export function localBrowserPromptSection() {
  return (
    `\n\nLIVE SHARED BROWSER (not a remote desktop):\n` +
    `This window has a real Chromium browser, shown to the technician as a picture-in-picture panel and in a pop-out window. ` +
    `You and the technician share the SAME page, cookies and session. Use it when a task needs a website or a web login.\n` +
    `Tools: browser_navigate {url} opens a page; browser_observe returns the current URL, title, visible text and interactive controls; ` +
    `browser_click {label} clicks a control; browser_fill {label,text} fills a non-secret field; browser_press {key} presses Enter/Tab/Backspace/Escape/arrows.\n` +
    `If a page needs a password, MFA, consent or anything you cannot/should not type, STOP and ask the technician to finish it in the Browser panel or its pop-out window, then call browser_observe when they say they are done. ` +
    `You keep the logged-in browser session without ever seeing the password. This is for temporary/undocumented access - use normal credential paths first when they exist. ` +
    `Do NOT use operator_desktop_* / MeshCentral Take Control merely to show a website; those are for full desktop work on the Operator workstation.\n`
  );
}

export function makeLocalBrowser({ baseUrl = "", log = () => {} } = {}) {
  const base = String(baseUrl || "").replace(/\/+$/, "");
  const enabled = () => !!base;
  let ws = null;
  let connecting = null;
  let seq = 0;
  const pending = new Map();
  const pages = new Map();          // key -> page
  const bySession = new Map();      // CDP sessionId -> page
  const opening = new Map();        // key -> Promise<page>
  const popouts = new Map();        // token -> { key, at }

  function failPending(err) {
    for (const [, p] of pending) { try { p.reject(err); } catch {} }
    pending.clear();
  }

  async function connect() {
    if (ws && ws.readyState === 1) return ws;
    if (connecting) return connecting;
    connecting = (async () => {
      const baseUrlObj = new URL(base);
      let host = baseUrlObj.hostname;
      // Chromium refuses a Host header that is not an IP/localhost. Resolve the docker
      // service name to its current IP and talk to the container by IP.
      if (!/^\d+\.\d+\.\d+\.\d+$/.test(host) && host !== "localhost") {
        try { host = (await dns.lookup(host)).address; } catch { /* keep the name for a clearer fetch error */ }
      }
      const portPart = baseUrlObj.port ? `:${baseUrlObj.port}` : "";
      const connectBase = `${baseUrlObj.protocol}//${host}${portPart}`;
      const res = await fetch(`${connectBase}/json/version`, { signal: AbortSignal.timeout(8000) });
      if (!res.ok) throw new Error(`browser CDP returned HTTP ${res.status}`);
      const info = await res.json();
      const target = new URL(info.webSocketDebuggerUrl);
      const wsUrl = `${baseUrlObj.protocol === "https:" ? "wss:" : "ws:"}//${host}${portPart}${target.pathname}${target.search}`;
      const sock = new WebSocket(wsUrl, { perMessageDeflate: false });
      await new Promise((resolve, reject) => {
        const t = setTimeout(() => reject(new Error("browser CDP connect timed out")), 8000);
        sock.once("open", () => { clearTimeout(t); resolve(); });
        sock.once("error", (e) => { clearTimeout(t); reject(e); });
      });
      sock.on("message", (data) => onMessage(sock, data));
      sock.on("error", (e) => log("local_browser_ws_error", String(e?.message || e).slice(0, 200)));
      sock.on("close", () => {
        if (ws === sock) {
          ws = null;
          connecting = null;
          failPending(new Error("browser CDP disconnected"));
          for (const p of pages.values()) {
            p.dead = true;
            emit(p, stateFrame(p, "browser disconnected"));
          }
          pages.clear();
          bySession.clear();
        }
      });
      ws = sock;
      return sock;
    })().catch((e) => { connecting = null; throw e; });
    return connecting;
  }

  function send(method, params = {}, sessionId = undefined) {
    return connect().then((sock) => new Promise((resolve, reject) => {
      const id = ++seq;
      const frame = { id, method, params };
      if (sessionId) frame.sessionId = sessionId;
      const timer = setTimeout(() => {
        if (pending.delete(id)) reject(new Error(`browser CDP ${method} timed out`));
      }, 25000);
      pending.set(id, {
        resolve: (v) => { clearTimeout(timer); resolve(v); },
        reject: (e) => { clearTimeout(timer); reject(e); },
      });
      try {
        sock.send(JSON.stringify(frame), (err) => {
          if (err && pending.delete(id)) { clearTimeout(timer); reject(err); }
        });
      } catch (e) {
        if (pending.delete(id)) { clearTimeout(timer); reject(e); }
      }
    }));
  }

  function stateFrame(page, error = "") {
    return {
      type: "browser_state",
      url: page.url || "about:blank",
      title: page.title || "",
      loading: !!page.loading,
      width: page.width || 1024,
      height: page.height || 768,
      error: error || page.error || "",
    };
  }

  function emit(page, frame) {
    if (!page || !page.listeners) return;
    if (frame.type === "browser_state") page.lastState = frame;
    if (frame.type === "browser_frame") page.lastFrame = frame.data;
    for (const fn of [...page.listeners]) {
      try { fn(frame); } catch { /* listener gone */ }
    }
  }

  function emitState(page, error = "") {
    emit(page, stateFrame(page, error));
  }

  function onMessage(sock, raw) {
    let m;
    try { m = JSON.parse(raw.toString()); } catch { return; }
    if (m.id != null) {
      const p = pending.get(m.id);
      if (!p) return;
      pending.delete(m.id);
      if (m.error) p.reject(new Error(m.error.message || `browser CDP error ${m.error.code || ""}`));
      else p.resolve(m.result || {});
      return;
    }
    const page = m.sessionId ? bySession.get(m.sessionId) : null;
    if (!page) return;
    const method = m.method;
    const params = m.params || {};
    if (method === "Page.screencastFrame") {
      page.lastFrame = params.data || "";
      page.lastMeta = params.metadata || null;
      try { send("Page.screencastFrameAck", { sessionId: params.sessionId }, m.sessionId).catch(() => {}); } catch {}
      emit(page, { type: "browser_frame", data: page.lastFrame });
      return;
    }
    if (method === "Page.frameNavigated") {
      const f = params.frame || {};
      if (!f.parentId) {
        page.url = f.url || page.url;
        page.title = "";
        page.loading = true;
        emitState(page);
      }
      return;
    }
    if (method === "Page.navigatedWithinDocument") {
      page.url = params.url || page.url;
      refreshMeta(page).then(() => emitState(page)).catch(() => {});
      return;
    }
    if (method === "Page.loadEventFired") {
      page.loading = false;
      refreshMeta(page).then(() => {
        emitState(page);
        for (const w of [...page.loadWaiters]) w();
        page.loadWaiters.clear();
      }).catch(() => {
        emitState(page);
        for (const w of [...page.loadWaiters]) w();
        page.loadWaiters.clear();
      });
      return;
    }
  }

  async function refreshMeta(page) {
    const r = await send("Runtime.evaluate", {
      expression: "JSON.stringify({url: location.href, title: document.title, ready: document.readyState})",
      returnByValue: true,
      awaitPromise: true,
    }, page.sessionId);
    const raw = r?.result?.value;
    if (typeof raw === "string") {
      try {
        const m = JSON.parse(raw);
        if (m.url) page.url = m.url;
        if (typeof m.title === "string") page.title = m.title;
        if (m.ready === "complete") page.loading = false;
      } catch { /* ignore */ }
    }
    return { url: page.url, title: page.title };
  }

  async function startScreencast(page) {
    if (!page || page.dead || page.streaming) return;
    page.streaming = true;
    try {
      await send("Page.startScreencast", {
        format: "jpeg", quality: 72, maxWidth: page.width, maxHeight: page.height, everyNthFrame: 1,
      }, page.sessionId);
    } catch (e) {
      page.streaming = false;
      log("local_browser_screencast_error", String(e?.message || e).slice(0, 160));
    }
  }

  async function stopScreencast(page) {
    if (!page || page.dead || !page.streaming) return;
    page.streaming = false;
    try { await send("Page.stopScreencast", {}, page.sessionId); } catch { /* gone */ }
  }

  async function ensurePage(key, { width = 1024, height = 768, url = "" } = {}) {
    if (!enabled()) throw new Error("Shared browser is not configured.");
    const k = String(key || "");
    if (!k) throw new Error("browser session key is missing");
    const existing = pages.get(k);
    if (existing && !existing.dead) {
      if (width && height && (Math.abs(existing.width - width) > 2 || Math.abs(existing.height - height) > 2)) {
        await resizePage(existing, width, height);
      }
      return existing;
    }
    if (opening.has(k)) return opening.get(k);
    const p = (async () => {
      await connect();
      const ctx = await send("Target.createBrowserContext", { disposeOnDetach: false });
      const { targetId } = await send("Target.createTarget", { url: "about:blank", browserContextId: ctx.browserContextId });
      const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
      const page = {
        key: k, browserContextId: ctx.browserContextId, targetId, sessionId,
        width: Math.max(240, Math.min(4096, Math.round(width || 1024))),
        height: Math.max(200, Math.min(4096, Math.round(height || 768))),
        url: "about:blank", title: "", loading: true, listeners: new Set(), loadWaiters: new Set(),
        lastFrame: "", lastState: null, streaming: false, dead: false, createdAt: Date.now(),
      };
      pages.set(k, page);
      bySession.set(sessionId, page);
      try {
        await send("Page.enable", {}, sessionId);
        await send("Runtime.enable", {}, sessionId);
        await send("Page.setLifecycleEventsEnabled", { enabled: true }, sessionId).catch(() => {});
        await send("Emulation.setDeviceMetricsOverride", {
          width: page.width, height: page.height, deviceScaleFactor: 1, mobile: false,
        }, sessionId);
        emitState(page);
        if (url) navigatePage(page, url, { wait: false }).catch(() => {});
        return page;
      } catch (e) {
        pages.delete(k);
        bySession.delete(sessionId);
        try { await send("Target.closeTarget", { targetId }); } catch {}
        try { await send("Target.disposeBrowserContext", { browserContextId: ctx.browserContextId }); } catch {}
        throw e;
      }
    })();
    opening.set(k, p);
    try { return await p; } finally { opening.delete(k); }
  }

  async function resizePage(page, width, height) {
    const w = Math.max(240, Math.min(4096, Math.round(width || page.width)));
    const h = Math.max(200, Math.min(4096, Math.round(height || page.height)));
    if (w === page.width && h === page.height) return page;
    page.width = w; page.height = h;
    await send("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: 1, mobile: false }, page.sessionId);
    if (page.streaming) {
      try { await send("Page.stopScreencast", {}, page.sessionId); } catch {}
      page.streaming = false;
      await startScreencast(page);
    }
    emitState(page);
    return page;
  }

  function validateUrl(raw, allowBlank = true) {
    const s = String(raw || "").trim();
    if (!s) throw new Error("URL is required.");
    if (allowBlank && s === "about:blank") return s;
    let u;
    try { u = new URL(s); } catch { throw new Error("That is not a valid URL."); }
    if (u.protocol !== "https:" && u.protocol !== "http:") throw new Error("Only http:// and https:// pages can be opened.");
    return u.href;
  }

  async function navigatePage(page, rawUrl, { wait = true } = {}) {
    const url = validateUrl(rawUrl);
    page.loading = true;
    emitState(page);
    const waitLoad = new Promise((resolve) => {
      page.loadWaiters.add(resolve);
      setTimeout(() => { page.loadWaiters.delete(resolve); resolve(); }, 12000);
    });
    const res = await send("Page.navigate", { url }, page.sessionId);
    if (res?.errorText) {
      page.loading = false;
      emitState(page, res.errorText);
      throw new Error(res.errorText);
    }
    if (wait) await waitLoad;
    await refreshMeta(page).catch(() => {});
    emitState(page);
    return { url: page.url, title: page.title };
  }

  async function navigate(key, url, opts = {}) {
    const page = await ensurePage(key, opts);
    return navigatePage(page, url, { wait: opts.wait !== false });
  }

  async function subscribe(key, listener) {
    const page = await ensurePage(key);
    page.listeners.add(listener);
    startScreencast(page).catch(() => {});
    if (page.lastState) { try { listener(page.lastState); } catch {} }
    if (page.lastFrame) { try { listener({ type: "browser_frame", data: page.lastFrame }); } catch {} }
    return () => {
      page.listeners.delete(listener);
      if (!page.listeners.size) stopScreencast(page).catch(() => {});
    };
  }

  async function resize(key, width, height) {
    const page = await ensurePage(key);
    return resizePage(page, width, height);
  }

  async function goHistory(key, delta) {
    const page = await ensurePage(key);
    const h = await send("Page.getNavigationHistory", {}, page.sessionId);
    const idx = Number(h.currentIndex || 0) + delta;
    const entry = (h.entries || [])[idx];
    if (!entry) return { url: page.url, title: page.title };
    page.loading = true;
    emitState(page);
    await send("Page.navigateToHistoryEntry", { entryId: entry.id }, page.sessionId);
    await sleep(500);
    await refreshMeta(page).catch(() => {});
    emitState(page);
    return { url: page.url, title: page.title };
  }

  async function reload(key) {
    const page = await ensurePage(key);
    page.loading = true;
    emitState(page);
    await send("Page.reload", { ignoreCache: false }, page.sessionId);
    await sleep(500);
    await refreshMeta(page).catch(() => {});
    emitState(page);
    return { url: page.url, title: page.title };
  }

  async function click(key, { x, y, button = "left", clickCount = 1 } = {}) {
    const page = await ensurePage(key);
    const px = Number(x), py = Number(y);
    if (!Number.isFinite(px) || !Number.isFinite(py)) throw new Error("Click coordinates are required.");
    const btn = button === "right" ? "right" : "left";
    await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: px, y: py, button: "none" }, page.sessionId);
    const buttons = btn === "right" ? 2 : 1;
    await send("Input.dispatchMouseEvent", { type: "mousePressed", x: px, y: py, button: btn, buttons, clickCount: Number(clickCount) || 1 }, page.sessionId);
    await send("Input.dispatchMouseEvent", { type: "mouseReleased", x: px, y: py, button: btn, buttons: 0, clickCount: Number(clickCount) || 1 }, page.sessionId);
    return { ok: true };
  }

  async function wheel(key, { x, y, deltaX = 0, deltaY = 0 } = {}) {
    const page = await ensurePage(key);
    const px = Number.isFinite(Number(x)) ? Number(x) : page.width / 2;
    const py = Number.isFinite(Number(y)) ? Number(y) : page.height / 2;
    await send("Input.dispatchMouseEvent", { type: "mouseWheel", x: px, y: py, deltaX: Number(deltaX) || 0, deltaY: Number(deltaY) || 0, button: "none" }, page.sessionId);
    return { ok: true };
  }

  async function insertText(key, text) {
    const page = await ensurePage(key);
    if (!text) return { ok: true };
    await send("Input.insertText", { text: String(text) }, page.sessionId);
    return { ok: true };
  }

  const KEY_MAP = {
    Enter: { code: "Enter", vk: 13, text: "\r" },
    Tab: { code: "Tab", vk: 9 },
    Escape: { code: "Escape", vk: 27 },
    Backspace: { code: "Backspace", vk: 8 },
    Delete: { code: "Delete", vk: 46 },
    ArrowLeft: { code: "ArrowLeft", vk: 37 },
    ArrowUp: { code: "ArrowUp", vk: 38 },
    ArrowRight: { code: "ArrowRight", vk: 39 },
    ArrowDown: { code: "ArrowDown", vk: 40 },
    Home: { code: "Home", vk: 36 },
    End: { code: "End", vk: 35 },
    PageUp: { code: "PageUp", vk: 33 },
    PageDown: { code: "PageDown", vk: 34 },
    Space: { code: "Space", vk: 32, text: " " },
  };

  async function keyEvent(key, { key: name, code, modifiers = 0, text } = {}) {
    const page = await ensurePage(key);
    const n = String(name || "");
    const def = KEY_MAP[n];
    if (!def && n.length === 1 && !modifiers) {
      await send("Input.insertText", { text: n }, page.sessionId);
      return { ok: true };
    }
    const codeName = def?.code || code || (n.length === 1 ? `Key${n.toUpperCase()}` : n);
    const vk = def?.vk || (n.length === 1 ? n.toUpperCase().charCodeAt(0) : 0);
    const base = { key: n, code: codeName, modifiers: Number(modifiers) || 0 };
    if (vk) { base.windowsVirtualKeyCode = vk; base.nativeVirtualKeyCode = vk; }
    await send("Input.dispatchKeyEvent", { type: def?.text ? "keyDown" : "rawKeyDown", ...base, ...(def?.text ? { text: def.text } : {}), ...(text ? { text } : {}) }, page.sessionId);
    await send("Input.dispatchKeyEvent", { type: "keyUp", ...base }, page.sessionId);
    return { ok: true };
  }

  async function evaluate(key, expression) {
    const page = await ensurePage(key);
    const r = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true }, page.sessionId);
    if (r?.exceptionDetails) throw new Error(r.exceptionDetails.text || "page script failed");
    return r?.result?.value;
  }

  async function observe(key) {
    const page = await ensurePage(key);
    await refreshMeta(page).catch(() => {});
    const raw = await evaluate(key, `(() => {
      const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
      const lbl = (e) => {
        const ls = e.labels && e.labels.length ? [...e.labels].map((l) => l.innerText || l.textContent || '').join(' ') : '';
        return String(ls || e.innerText || e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.getAttribute('name') || e.id || '').replace(/\\s+/g, ' ').trim();
      };
      const els = [...document.querySelectorAll('a,button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[role="combobox"]')].filter(vis).slice(0, 90);
      const controls = els.map((e, i) => ({
        index: i,
        tag: String(e.tagName || '').toLowerCase(),
        type: String(e.type || ''),
        label: lbl(e).slice(0, 90),
        value: (e.tagName === 'INPUT' && e.type !== 'password') ? String(e.value || '').slice(0, 80) : '',
        disabled: !!e.disabled,
        password: e.type === 'password',
      }));
      return JSON.stringify({ text: String(document.body ? document.body.innerText : '').trim().slice(0, 6000), controls });
    })()`).catch(() => "{}");
    let extra = {};
    try { extra = JSON.parse(String(raw || "{}")); } catch {}
    return {
      url: page.url, title: page.title, width: page.width, height: page.height,
      text: extra.text || "", controls: Array.isArray(extra.controls) ? extra.controls : [],
    };
  }

  async function findClickable(key, label) {
    return evaluate(key, `(() => {
      const want = ${JSON.stringify(String(label || "").trim().toLowerCase())};
      if (!want) return JSON.stringify({ ok: false, error: "label is required" });
      const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
      const lbl = (e) => {
        const ls = e.labels && e.labels.length ? [...e.labels].map((l) => l.innerText || l.textContent || '').join(' ') : '';
        return String(ls || e.innerText || e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.getAttribute('name') || e.id || e.value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
      };
      const txt = (e) => lbl(e) + ' ' + String(e.getAttribute('name') || e.id || '').toLowerCase();
      const els = [...document.querySelectorAll('a,button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[role="combobox"]')].filter(vis);
      let hit = els.find((e) => txt(e) === want) || els.find((e) => txt(e).includes(want));
      if (!hit) return JSON.stringify({ ok: false, error: "no visible control matched " + want });
      const info = { tag: hit.tagName.toLowerCase(), type: String(hit.type || ''), label: String(hit.innerText || hit.getAttribute('aria-label') || hit.value || '').trim().slice(0, 90), password: hit.type === 'password' };
      if (hit.tagName === 'INPUT' && hit.type !== 'password') { hit.focus(); return JSON.stringify({ ok: true, focused: info }); }
      hit.click();
      return JSON.stringify({ ok: true, clicked: info });
    })()`).then((v) => { try { return JSON.parse(String(v || "{}")); } catch { return { ok: false, error: "page returned an unreadable result" }; } });
  }

  async function clickLabel(key, label) {
    const r = await findClickable(key, label);
    if (!r.ok) throw new Error(r.error || "control not found");
    await sleep(200);
    return r;
  }

  async function fillLabel(key, label, text) {
    const r = await evaluate(key, `(() => {
      const want = ${JSON.stringify(String(label || "").trim().toLowerCase())};
      const value = ${JSON.stringify(String(text ?? ""))};
      const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
      const lbl = (e) => {
        const ls = e.labels && e.labels.length ? [...e.labels].map((l) => l.innerText || l.textContent || '').join(' ') : '';
        return String(ls || e.innerText || e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.getAttribute('name') || e.id || e.value || '').replace(/\\s+/g, ' ').trim().toLowerCase();
      };
      const txt = (e) => lbl(e) + ' ' + String(e.getAttribute('name') || e.id || '').toLowerCase();
      const els = [...document.querySelectorAll('input,textarea,select')].filter(vis);
      const hit = els.find((e) => txt(e) === want) || els.find((e) => txt(e).includes(want));
      if (!hit) return JSON.stringify({ ok: false, error: "no visible field matched " + want });
      if (hit.type === 'password' || /password|passcode|totp|secret/i.test((hit.name || '') + ' ' + (hit.id || '') + ' ' + (hit.autocomplete || ''))) {
        return JSON.stringify({ ok: false, error: "password/secret fields cannot be filled by the AI; ask the technician to type it in the browser panel." });
      }
      const proto = hit.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      if (setter) setter.call(hit, value); else hit.value = value;
      hit.dispatchEvent(new Event('input', { bubbles: true }));
      hit.dispatchEvent(new Event('change', { bubbles: true }));
      return JSON.stringify({ ok: true, filled: { label: String(hit.getAttribute('name') || hit.id || hit.getAttribute('placeholder') || '').slice(0, 80) } });
    })()`);
    const out = JSON.parse(String(r || "{}"));
    if (!out.ok) throw new Error(out.error || "field not found");
    return out;
  }

  async function pressKey(key, name) {
    const r = await keyEvent(key, { key: name });
    await sleep(200);
    return r;
  }

  async function applyAction(key, msg) {
    const t = String(msg?.type || "");
    switch (t) {
      case "browser_open":
        await ensurePage(key, { width: msg.width, height: msg.height });
        return { ok: true };
      case "browser_navigate":
        await navigate(key, msg.url, { wait: false });
        return { ok: true };
      case "browser_back":
        await goHistory(key, -1); return { ok: true };
      case "browser_forward":
        await goHistory(key, 1); return { ok: true };
      case "browser_reload":
        await reload(key); return { ok: true };
      case "browser_resize":
        await resize(key, msg.width, msg.height); return { ok: true };
      case "browser_click":
        await click(key, msg); return { ok: true };
      case "browser_wheel":
        await wheel(key, msg); return { ok: true };
      case "browser_insert":
        await insertText(key, msg.text); return { ok: true };
      case "browser_key":
        await keyEvent(key, msg); return { ok: true };
      default:
        return { handled: false };
    }
  }

  function createPopout(key) {
    const token = crypto.randomBytes(24).toString("hex");
    popouts.set(token, { key: String(key), at: Date.now() });
    const now = Date.now();
    for (const [t, v] of popouts) if (now - v.at > 4 * 3600 * 1000) popouts.delete(t);
    return token;
  }

  function lookupPopout(token) {
    return popouts.get(String(token || "")) || null;
  }

  async function closeKey(key) {
    const k = String(key || "");
    const page = pages.get(k);
    if (!page) return;
    if (page.listeners) {
      for (const fn of page.listeners) { try { fn({ type: "browser_closed" }); } catch {} }
    }
    pages.delete(k);
    bySession.delete(page.sessionId);
    try { await send("Target.closeTarget", { targetId: page.targetId }); } catch {}
    try { await send("Target.disposeBrowserContext", { browserContextId: page.browserContextId }); } catch {}
  }

  return {
    enabled,
    ensurePage, subscribe, navigate, resize, click, wheel, insertText, keyEvent,
    clickLabel, fillLabel, pressKey, evaluate, observe, applyAction,
    goBack: (key) => goHistory(key, -1),
    goForward: (key) => goHistory(key, 1),
    reload,
    createPopout, lookupPopout, closeKey,
    pages,
  };
}

/** Panel bridge for one chat hub: relays browser frames and browser_open/input frames. */
export function makeBrowserPanel({ browser, key, emit, log = () => {} }) {
  const keyOf = typeof key === "function" ? key : () => String(key || "");
  let unsub = null;
  let subscribing = null;
  let lastError = "";

  async function ensureListener() {
    if (unsub) return;
    if (subscribing) return subscribing;
    subscribing = browser.subscribe(keyOf(), (frame) => {
      try { emit(frame); } catch { /* socket gone */ }
    }).then((u) => { unsub = u; lastError = ""; })
      .catch((e) => { lastError = String(e?.message || e); log("local_browser_subscribe_error", lastError.slice(0, 160)); })
      .finally(() => { subscribing = null; });
    return subscribing;
  }

  async function handle(msg) {
    const t = String(msg?.type || "");
    if (!t.startsWith("browser_")) return false;
    try {
      if (t === "browser_close") {
        if (unsub) { try { unsub(); } catch {} unsub = null; }
        emit({ type: "browser_state", open: false });
        return true;
      }
      if (t === "browser_popout") {
        const token = browser.createPopout(keyOf());
        emit({ type: "browser_popout_ready", token });
        return true;
      }
      if (t === "browser_open") {
        await ensureListener();
        await browser.applyAction(keyOf(), msg);
        const page = browser.pages?.get(keyOf());
        if (page) emit({
          type: "browser_state", url: page.url, title: page.title, loading: !!page.loading,
          width: page.width, height: page.height, error: lastError,
        });
        return true;
      }
      if (t === "browser_navigate" || t === "browser_back" || t === "browser_forward" || t === "browser_reload"
        || t === "browser_resize" || t === "browser_click" || t === "browser_wheel"
        || t === "browser_insert" || t === "browser_key") {
        await browser.applyAction(keyOf(), msg);
        return true;
      }
    } catch (e) {
      const er = String(e?.message || e);
      emit({ type: "browser_state", error: er });
      log("local_browser_action_error", t, er.slice(0, 200));
      return true;
    }
    return false;
  }

  return { ensureListener, handle };
}

/** Tools the AI uses to drive the shared browser. */
export function makeLocalBrowserTools({ browser, key, onOpen = null }) {
  if (!browser || !browser.enabled()) return [];
  const keyOf = typeof key === "function" ? key : () => String(key || "");
  const text = (s) => ({ content: [{ type: "text", text: typeof s === "string" ? s : safeJson(s) }], details: {} });
  const observeText = async () => {
    const o = await browser.observe(keyOf());
    return text(safeJson(o));
  };
  const ensureOpen = () => { try { if (typeof onOpen === "function") onOpen(); } catch {} };

  return [
    defineTool({
      name: "browser_navigate",
      label: "Open page in shared browser",
      description:
        "Open an http(s) URL in the shared browser this window shows to the technician (the Browser panel). " +
        "Returns the page URL, title, visible text and interactive controls. Use this for websites and web logins; " +
        "NOT operator_desktop_* / remote desktop. If a login/MFA needs the technician, ask them to finish it in the Browser panel or its pop-out.",
      parameters: Type.Object({
        url: Type.String({ description: "http:// or https:// URL to open" }),
      }),
      execute: async (_id, p) => {
        try {
          ensureOpen();
          await browser.navigate(keyOf(), p.url, { wait: true });
          return await observeText();
        } catch (e) {
          return text(`browser_navigate failed: ${e?.message || e}`);
        }
      },
    }),
    defineTool({
      name: "browser_observe",
      label: "Read shared browser page",
      description:
        "Read the shared browser's current URL, title, visible page text and interactive controls without navigating. " +
        "Use after the technician finishes logging in or filling something in the Browser panel.",
      parameters: Type.Object({}),
      execute: async () => {
        try {
          ensureOpen();
          return await observeText();
        } catch (e) {
          return text(`browser_observe failed: ${e?.message || e}`);
        }
      },
    }),
    defineTool({
      name: "browser_click",
      label: "Click in shared browser",
      description:
        "Click a button, link or control in the shared browser by its visible label (or aria-label/placeholder/name). " +
        "Use after browser_observe to get the label. Do not use for destructive actions the technician has not approved.",
      parameters: Type.Object({
        label: Type.String({ description: "Visible label/text of the control to click" }),
      }),
      execute: async (_id, p) => {
        try {
          ensureOpen();
          await browser.clickLabel(keyOf(), p.label);
          return await observeText();
        } catch (e) {
          return text(`browser_click failed: ${e?.message || e}`);
        }
      },
    }),
    defineTool({
      name: "browser_fill",
      label: "Fill a field in shared browser",
      description:
        "Fill a non-secret text field in the shared browser identified by its visible label/name/placeholder. " +
        "Passwords, passcodes, TOTP and secret fields are refused - ask the technician to type those in the Browser panel. " +
        "Use after browser_observe to see the fields.",
      parameters: Type.Object({
        label: Type.String({ description: "Visible label/name/placeholder of the field" }),
        text: Type.String({ description: "Non-secret text to enter" }),
      }),
      execute: async (_id, p) => {
        try {
          ensureOpen();
          await browser.fillLabel(keyOf(), p.label, p.text);
          return await observeText();
        } catch (e) {
          return text(`browser_fill failed: ${e?.message || e}`);
        }
      },
    }),
    defineTool({
      name: "browser_press",
      label: "Press a key in shared browser",
      description: "Press Enter, Tab, Escape, Backspace, Arrow keys, Home, End or Space in the shared browser.",
      parameters: Type.Object({
        key: Type.String({ description: "Enter | Tab | Escape | Backspace | ArrowLeft/Right/Up/Down | Home | End | Space" }),
      }),
      execute: async (_id, p) => {
        try {
          ensureOpen();
          await browser.pressKey(keyOf(), p.key);
          return await observeText();
        } catch (e) {
          return text(`browser_press failed: ${e?.message || e}`);
        }
      },
    }),
  ];
}
