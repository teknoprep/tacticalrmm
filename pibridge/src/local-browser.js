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
const CDP_TIMEOUT_MS = Number(process.env.PI_BROWSER_CDP_TIMEOUT_MS || 10000);
const DEFAULT_VIEWPORT_WIDTH = 1280;
const DEFAULT_VIEWPORT_HEIGHT = 1024;
const LARGE_BOX_MIN_WIDTH = 900;
const LARGE_VIEWPORT_TARGET_WIDTH = 1600;
// Scale the requested panel box up while keeping its exact aspect ratio, so the live page
// fills the whole box edge-to-edge with no letterbox bars. Small floating panels stay at
// a desktop 1280x1024-class view; expanded/pop-out boxes get a 1600px-wide desktop view.
function fitViewport(width, height) {
  if (width == null && height == null) {
    return { width: DEFAULT_VIEWPORT_WIDTH, height: DEFAULT_VIEWPORT_HEIGHT };
  }
  const bw = Math.max(1, Number(width) || DEFAULT_VIEWPORT_WIDTH);
  const bh = Math.max(1, Number(height) || DEFAULT_VIEWPORT_HEIGHT);
  const large = bw >= LARGE_BOX_MIN_WIDTH;
  const minW = large ? LARGE_VIEWPORT_TARGET_WIDTH : DEFAULT_VIEWPORT_WIDTH;
  const minH = large ? 0 : DEFAULT_VIEWPORT_HEIGHT;
  const scale = Math.max(1, minW / bw, minH ? minH / bh : 0);
  return {
    width: Math.min(4096, Math.round(bw * scale)),
    height: Math.min(4096, Math.round(bh * scale)),
  };
}

export function localBrowserPromptSection() {
  return (
    `\n\nLIVE SHARED BROWSER (not a remote desktop):\n` +
    `This window has a real Chromium browser, shown to the technician as a picture-in-picture panel and in a pop-out window. ` +
    `You and the technician share the SAME page, cookies and session. Use it when a task needs a website or a web login.\n` +
    `Tools: browser_navigate {url} opens a page; browser_observe returns the current URL, title, visible text and interactive controls; ` +
    `browser_click {label} clicks a control; browser_fill {label,text} fills a non-secret field; browser_press {key} presses Enter/Tab/Backspace/Escape/arrows.\n` +
    `If a page needs a password, MFA, consent or anything you cannot/should not type, STOP and ask the technician to finish it in the Browser panel or its pop-out window, then call browser_observe when they say they are done. ` +
    `You keep the logged-in browser session without ever seeing the password. This is for temporary/undocumented access - use normal credential paths first when they exist. ` +
    `Pages render at a desktop viewport (about ${DEFAULT_VIEWPORT_WIDTH}-${LARGE_VIEWPORT_TARGET_WIDTH}px wide, matched to the panel's aspect ratio) even when the panel is smaller (the panel scales the image down); work with the full-size page layout and controls. ` +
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
  const ctxToPage = new Map();      // browserContextId -> page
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
          ctxToPage.clear();
        }
      });
      ws = sock;
      // Follow tabs/pop-ups the page opens (e.g. Microsoft 365 app tiles open a new tab).
      send("Target.setDiscoverTargets", { discover: true }).catch(() => {});
      return sock;
    })().catch((e) => { connecting = null; throw e; });
    return connecting;
  }

  function send(method, params = {}, sessionId = undefined, timeoutMs = CDP_TIMEOUT_MS) {
    return connect().then((sock) => new Promise((resolve, reject) => {
      const id = ++seq;
      const frame = { id, method, params };
      if (sessionId) frame.sessionId = sessionId;
      const timer = setTimeout(() => {
        if (!pending.delete(id)) return;
        const err = new Error(`browser CDP ${method} timed out`);
        const page = sessionId ? bySession.get(sessionId) : null;
        const recoverable = page && !page.dead && !page.recovering && !page.recoveryQueued
          && /^(Input|Runtime|Page)\./.test(method)
          && !/^Page\.(stopScreencast|screencastFrameAck|handleJavaScriptDialog)/.test(method);
        if (recoverable) {
          page.recoveryQueued = true;
          log("local_browser_cdp_timeout", page.key, method);
          queuePageSwitch(page, async () => {
            page.recoveryQueued = false;
            await recoverPageNow(page, `browser command timed out (${method})`);
          });
        }
        reject(err);
      }, timeoutMs);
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
      width: page.width || DEFAULT_VIEWPORT_WIDTH,
      height: page.height || DEFAULT_VIEWPORT_HEIGHT,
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
    const method = m.method;
    const params = m.params || {};
    if (method === "Target.targetCreated") {
      onTargetCreated(params.targetInfo || {});
      return;
    }
    if (method === "Target.targetDestroyed") {
      onTargetDestroyed(params.targetId);
      return;
    }
    if (method === "Target.targetCrashed") {
      onTargetCrashed(params.targetId);
      return;
    }
    if (method === "Target.targetInfoChanged") return;
    const page = m.sessionId ? bySession.get(m.sessionId) : null;
    if (!page) return;
    if (method === "Inspector.targetCrashed" || method === "Inspector.detached") {
      onPageCrashed(page, method === "Inspector.detached" ? "page detached" : "page crashed");
      return;
    }
    if (method === "Page.javascriptDialogOpening") {
      const kind = String(params.type || "alert");
      const accept = kind === "beforeunload" || kind === "alert";
      log("local_browser_dialog", page.key, kind, String(params.message || "").slice(0, 120));
      send("Page.handleJavaScriptDialog", { accept }, page.sessionId, 5000).catch((e) => {
        log("local_browser_dialog_error", String(e?.message || e).slice(0, 160));
      });
      if (!accept) emitState(page, `Dismissed ${kind} dialog: ${String(params.message || "").slice(0, 140)}`);
      return;
    }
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

  function queuePageSwitch(page, fn) {
    page.switchChain = (page.switchChain || Promise.resolve()).then(fn, fn).catch((e) => {
      log("local_browser_tab_switch_error", String(e?.message || e).slice(0, 160));
    });
    return page.switchChain;
  }

  function forgetTarget(page, targetId) {
    if (!page || !targetId) return;
    page.knownTargetIds?.delete(targetId);
    page.ignoreTargets?.delete(targetId);
    page.prevTargets = (page.prevTargets || []).filter((t) => t !== targetId);
  }

  async function attachPageTarget(page, targetId) {
    if (!page || page.dead || !targetId) return page;
    const oldSession = page.sessionId;
    if (oldSession) {
      if (page.streaming) {
        try { await send("Page.stopScreencast", {}, oldSession, 3000); } catch { /* gone */ }
      }
      bySession.delete(oldSession);
      try { await send("Target.detachFromTarget", { sessionId: oldSession }, undefined, 3000); } catch { /* gone */ }
    }
    const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
    page.targetId = targetId;
    page.sessionId = sessionId;
    page.streaming = false;
    page.loading = true;
    page.url = "about:blank";
    page.title = "";
    page.lastFrame = "";
    page.lastState = null;
    page.knownTargetIds?.add(targetId);
    bySession.set(sessionId, page);
    await send("Page.enable", {}, sessionId);
    await send("Runtime.enable", {}, sessionId);
    await send("Inspector.enable", {}, sessionId).catch(() => {});
    await send("Page.setLifecycleEventsEnabled", { enabled: true }, sessionId).catch(() => {});
    await send("Emulation.setDeviceMetricsOverride", {
      width: page.width, height: page.height, deviceScaleFactor: 1, mobile: false,
    }, sessionId);
    await refreshMeta(page).catch(() => {});
    emitState(page);
    await startScreencast(page).catch(() => {});
    return page;
  }

  async function recoverPageNow(page, reason) {
    if (!page || page.dead || page.recovering) return;
    page.recovering = true;
    const oldTargetId = page.targetId;
    const oldSession = page.sessionId;
    const now = Date.now();
    if (!page.lastRecoverAt || now - page.lastRecoverAt > 60000) page.recoveryCount = 0;
    page.recoveryCount = (page.recoveryCount || 0) + 1;
    page.lastRecoverAt = now;
    const keepUrl = page.recoveryCount <= 2 && page.url && page.url !== "about:blank" ? page.url : "";
    try {
      log("local_browser_recover", page.key, String(reason).slice(0, 160), keepUrl.slice(0, 160));
      if (oldSession) {
        bySession.delete(oldSession);
        try { await send("Target.detachFromTarget", { sessionId: oldSession }, undefined, 3000); } catch { /* gone */ }
      }
      // Replace only the tab; cookies and login state stay in the same browser context.
      const { targetId: newId } = await send("Target.createTarget", {
        url: "about:blank", browserContextId: page.browserContextId,
      });
      page.ignoreTargets.add(newId);
      await attachPageTarget(page, newId);
      if (oldTargetId && oldTargetId !== newId) {
        send("Target.closeTarget", { targetId: oldTargetId }, undefined, 3000).catch(() => {});
      }
      if (keepUrl && /^https?:\/\//i.test(keepUrl)) {
        try { await navigatePage(page, keepUrl, { wait: true }); } catch (e) {
          log("local_browser_recover_nav_error", page.key, String(e?.message || e).slice(0, 160));
        }
      } else {
        emitState(page, page.recoveryCount > 2 ? "Page kept hanging, so this tab was replaced with a clean blank page." : "");
      }
      log("local_browser_recovered", page.key, newId.slice(0, 8), String(page.url || "").slice(0, 160));
    } catch (e) {
      log("local_browser_recover_error", page.key, String(e?.message || e).slice(0, 200));
      page.dead = true;
      emitState(page, "browser page unavailable");
    } finally {
      page.recovering = false;
    }
  }

  function onPageCrashed(page, reason) {
    if (!page || page.dead || page.recovering || page.recoveryQueued) return;
    page.recoveryQueued = true;
    queuePageSwitch(page, async () => {
      page.recoveryQueued = false;
      await recoverPageNow(page, reason);
    });
  }

  function onTargetCrashed(targetId) {
    for (const page of pages.values()) {
      if (page && !page.dead && page.targetId === targetId) onPageCrashed(page, "page crashed");
    }
  }

  function onTargetCreated(info) {
    if (!info || info.type !== "page" || !info.targetId) return;
    const page = ctxToPage.get(info.browserContextId);
    if (!page || page.dead || page.recovering) return;
    if (info.targetId === page.targetId || page.ignoreTargets?.has(info.targetId)) return;
    // Before our first page is ready, ignore the target we just created. After that, a
    // new page target in this chat's browser context is a site-opened tab or pop-up.
    if (!page.ready && !info.openerId) return;
    if (info.openerId && !page.knownTargetIds.has(info.openerId) && page.ready === false) return;
    if (page.attachInFlight) return;
    const opener = info.openerId || "";
    queuePageSwitch(page, async () => {
      if (page.dead || page.targetId === info.targetId) return;
      const old = page.targetId;
      if (old && old !== info.targetId) {
        page.prevTargets = page.prevTargets.filter((t) => t !== old);
        page.prevTargets.push(old);
        if (page.prevTargets.length > 12) page.prevTargets.shift();
      }
      try {
        page.attachInFlight = true;
        await attachPageTarget(page, info.targetId);
        if (info.url && info.url !== "about:blank") {
          page.url = info.url;
          page.title = info.title || page.title;
          emitState(page);
        }
        log("local_browser_tab_followed", page.key, String(info.targetId).slice(0, 8),
            String(info.url || info.title || "").slice(0, 160));
      } catch (e) {
        forgetTarget(page, info.targetId);
        log("local_browser_tab_follow_error", String(e?.message || e).slice(0, 160));
      } finally {
        page.attachInFlight = false;
      }
    });
  }

  function onTargetDestroyed(targetId) {
    if (!targetId) return;
    for (const page of pages.values()) {
      if (!page || page.dead) continue;
      page.knownTargetIds?.delete(targetId);
      page.ignoreTargets?.delete(targetId);
      if (page.targetId !== targetId) {
        page.prevTargets = (page.prevTargets || []).filter((t) => t !== targetId);
        continue;
      }
      if (page.attachInFlight) return;
      queuePageSwitch(page, async () => {
        if (page.dead || page.targetId !== targetId) return;
        try {
          page.attachInFlight = true;
          let prev = page.prevTargets.pop();
          while (prev && prev === targetId) prev = page.prevTargets.pop();
          if (prev) {
            await attachPageTarget(page, prev);
            log("local_browser_tab_returned", page.key, String(prev).slice(0, 8));
            return;
          }
          // The only tab closed: keep the chat's browser alive with a blank page.
          const { targetId: newId } = await send("Target.createTarget", {
            url: "about:blank", browserContextId: page.browserContextId,
          });
          page.ignoreTargets.add(newId);
          page.prevTargets = [];
          await attachPageTarget(page, newId);
          page.url = "about:blank";
          page.title = "";
          page.loading = false;
          emitState(page);
          log("local_browser_tab_replaced", page.key, String(newId).slice(0, 8));
        } catch (e) {
          log("local_browser_tab_recover_error", String(e?.message || e).slice(0, 160));
          page.dead = true;
          emitState(page, "browser page closed");
        } finally {
          page.attachInFlight = false;
        }
      });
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

  async function ensurePage(key, { width, height, url = "" } = {}) {
    if (!enabled()) throw new Error("Shared browser is not configured.");
    const k = String(key || "");
    if (!k) throw new Error("browser session key is missing");
    let existing = pages.get(k);
    if (existing && !existing.dead) {
      if (existing.recovering || existing.recoveryQueued) {
        try { await existing.switchChain; } catch { /* recovery failed; retry below */ }
      }
      if (existing.dead) existing = null;
    }
    if (existing && !existing.dead) {
      // Only an explicit resize changes the page viewport. Page tools call ensurePage()
      // without dimensions, so browser_observe/click/navigate never shrink the page.
      if (width != null || height != null) {
        const want = fitViewport(width ?? existing.width, height ?? existing.height);
        if (Math.abs(existing.width - want.width) > 2 || Math.abs(existing.height - want.height) > 2) {
          await resizePage(existing, want.width, want.height);
        }
      }
      return existing;
    }
    if (opening.has(k)) return opening.get(k);
    const initial = fitViewport(width, height);
    const initialW = initial.width;
    const initialH = initial.height;
    const p = (async () => {
      await connect();
      const ctx = await send("Target.createBrowserContext", { disposeOnDetach: false });
      const { targetId } = await send("Target.createTarget", { url: "about:blank", browserContextId: ctx.browserContextId });
      const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
      const page = {
        key: k, browserContextId: ctx.browserContextId, targetId, sessionId,
        width: initialW,
        height: initialH,
        url: "about:blank", title: "", loading: true, listeners: new Set(), loadWaiters: new Set(),
        lastFrame: "", lastState: null, streaming: false, dead: false, createdAt: Date.now(),
        prevTargets: [], knownTargetIds: new Set([targetId]), ignoreTargets: new Set([targetId]),
        ready: false, attachInFlight: true, switchChain: Promise.resolve(),
        recovering: false, recoveryQueued: false, recoveryCount: 0, lastRecoverAt: 0,
      };
      pages.set(k, page);
      ctxToPage.set(ctx.browserContextId, page);
      bySession.set(sessionId, page);
      try {
        await send("Page.enable", {}, sessionId);
        await send("Runtime.enable", {}, sessionId);
        await send("Inspector.enable", {}, sessionId).catch(() => {});
        await send("Page.setLifecycleEventsEnabled", { enabled: true }, sessionId).catch(() => {});
        await send("Emulation.setDeviceMetricsOverride", {
          width: page.width, height: page.height, deviceScaleFactor: 1, mobile: false,
        }, sessionId);
        page.ready = true;
        page.attachInFlight = false;
        emitState(page);
        if (url) navigatePage(page, url, { wait: false }).catch(() => {});
        return page;
      } catch (e) {
        page.dead = true;
        page.attachInFlight = false;
        pages.delete(k);
        ctxToPage.delete(ctx.browserContextId);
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
    const fitted = fitViewport(width ?? page.width, height ?? page.height);
    const w = fitted.width;
    const h = fitted.height;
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

  const MOUSE_BUTTONS = { left: "left", middle: "middle", right: "right" };
  const MOUSE_MASKS = { left: 1, middle: 4, right: 2 };

  function mouseButton(button) {
    const b = String(button || "left").toLowerCase();
    return MOUSE_BUTTONS[b] ? b : "left";
  }

  function mouseMask(button) {
    return MOUSE_MASKS[button] || 1;
  }

  async function click(key, { x, y, button = "left", clickCount = 1 } = {}) {
    const page = await ensurePage(key);
    const px = Number(x), py = Number(y);
    if (!Number.isFinite(px) || !Number.isFinite(py)) throw new Error("Click coordinates are required.");
    const btn = mouseButton(button);
    await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: px, y: py, button: "none" }, page.sessionId);
    const buttons = mouseMask(btn);
    await send("Input.dispatchMouseEvent", { type: "mousePressed", x: px, y: py, button: btn, buttons, clickCount: Number(clickCount) || 1 }, page.sessionId);
    await send("Input.dispatchMouseEvent", { type: "mouseReleased", x: px, y: py, button: btn, buttons: 0, clickCount: Number(clickCount) || 1 }, page.sessionId);
    return { ok: true };
  }

  async function mouseDown(key, { x, y, button = "left", clickCount = 1 } = {}) {
    const page = await ensurePage(key);
    const px = Number(x), py = Number(y);
    if (!Number.isFinite(px) || !Number.isFinite(py)) throw new Error("Mouse coordinates are required.");
    const btn = mouseButton(button);
    await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: px, y: py, button: "none", buttons: 0 }, page.sessionId);
    await send("Input.dispatchMouseEvent", {
      type: "mousePressed", x: px, y: py, button: btn,
      buttons: mouseMask(btn), clickCount: Number(clickCount) || 1,
    }, page.sessionId);
    return { ok: true };
  }

  async function mouseMove(key, { x, y, button = "left", buttons } = {}) {
    const page = await ensurePage(key);
    const px = Number(x), py = Number(y);
    if (!Number.isFinite(px) || !Number.isFinite(py)) throw new Error("Mouse coordinates are required.");
    const btn = mouseButton(button);
    const mask = Number.isFinite(Number(buttons)) ? Number(buttons) : mouseMask(btn);
    await send("Input.dispatchMouseEvent", {
      type: "mouseMoved", x: px, y: py, button: btn, buttons: mask,
    }, page.sessionId);
    return { ok: true };
  }

  async function mouseUp(key, { x, y, button = "left", clickCount = 1 } = {}) {
    const page = await ensurePage(key);
    const px = Number(x), py = Number(y);
    if (!Number.isFinite(px) || !Number.isFinite(py)) throw new Error("Mouse coordinates are required.");
    const btn = mouseButton(button);
    await send("Input.dispatchMouseEvent", {
      type: "mouseReleased", x: px, y: py, button: btn, buttons: 0, clickCount: Number(clickCount) || 1,
    }, page.sessionId);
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

  async function evaluatePage(page, expression) {
    const r = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true }, page.sessionId);
    if (r?.exceptionDetails) throw new Error(r.exceptionDetails.text || "page script failed");
    return r?.result?.value;
  }

  async function evaluate(key, expression) {
    const page = await ensurePage(key);
    return evaluatePage(page, expression);
  }

  async function observePage(page) {
    await refreshMeta(page).catch(() => {});
    if (page.recovering || page.recoveryQueued) throw new Error("browser page is recovering");
    const raw = await evaluatePage(page, `(() => {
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
    if (page.recovering || page.recoveryQueued) throw new Error("browser page is recovering");
    return {
      url: page.url, title: page.title, width: page.width, height: page.height,
      text: extra.text || "", controls: Array.isArray(extra.controls) ? extra.controls : [],
    };
  }

  async function observe(key) {
    const page = await ensurePage(key);
    for (let attempt = 0; attempt < 3; attempt++) {
      if (page.recovering || page.recoveryQueued) {
        try { await page.switchChain; } catch { /* recovery failed; retry */ }
      }
      try {
        const out = await observePage(page);
        if (page.recovering || page.recoveryQueued) {
          try { await page.switchChain; } catch {}
          continue;
        }
        return out;
      } catch (e) {
        if (attempt < 2 && (page.recovering || page.recoveryQueued)) {
          try { await page.switchChain; } catch {}
          continue;
        }
        throw e;
      }
    }
    return observePage(page);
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
      case "browser_mouse_down":
        await mouseDown(key, msg); return { ok: true };
      case "browser_mouse_move":
        await mouseMove(key, msg); return { ok: true };
      case "browser_mouse_up":
        await mouseUp(key, msg); return { ok: true };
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
    page.dead = true;
    if (page.listeners) {
      for (const fn of page.listeners) { try { fn({ type: "browser_closed" }); } catch {} }
    }
    pages.delete(k);
    if (ctxToPage.get(page.browserContextId) === page) ctxToPage.delete(page.browserContextId);
    bySession.delete(page.sessionId);
    try { await send("Target.closeTarget", { targetId: page.targetId }); } catch {}
    try { await send("Target.disposeBrowserContext", { browserContextId: page.browserContextId }); } catch {}
  }

  return {
    enabled,
    ensurePage, subscribe, navigate, resize, click, wheel, insertText, keyEvent,
    clickLabel, fillLabel, pressKey, evaluate, observe, applyAction, mouseDown, mouseMove, mouseUp,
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
        || t === "browser_mouse_down" || t === "browser_mouse_move" || t === "browser_mouse_up"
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
