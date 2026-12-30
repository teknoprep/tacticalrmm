// PI RELAY (owner, 2026-09-27) - see docs/PI-RELAY.md.
//
// Lets a pi running ANYWHERE (a laptop, another server) use one RMM agent group through
// this bridge: the RMM's provider keys, its group config and its spend ledger. The client
// is a pi extension (relay-client/index.ts) that registers a provider "rmm" whose
// streamSimple() POSTs pi's own request (transcript + options) here; the bridge runs it
// with ITS pi runtime and streams pi's own events back as NDJSON. pi on both ends means
// nothing is translated - provider quirks (DeepSeek reasoning round-trip, Anthropic
// caching, thinking levels) behave exactly as in the RMM's own chats.
//
// PUBLIC through nginx at https://api.blueuc.com/pi/relay/v1/ (every other /pi/ path stays
// localhost-only). Auth: HTTP Basic = RMM username (or email) + AIRelayKey. Credentials are
// checked by Django (POST /core/ai/relay/verify/, guarded by the bridge's TRMM API key AND
// PI_RELAY_INTERNAL_SECRET) and cached for 30s, so a revoked key / disabled user / spent
// budget stops working within 30 seconds.
//
// Defences here: generic 401s (no oracle), per-IP failure lockout, per-key concurrency cap,
// body size cap, no client control over api keys / headers / base URLs, thinking level
// capped at the group's setting, every call on the spend ledger as surface "relay".
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { CONFIG } from "./config.js";
import { makeCostMeter } from "./cost-meter.js";
import { ledgerSink } from "./spend-ledger.js";
import { readDocumentText } from "./doc-link.js";
import { trmm } from "./trmm.js";
import { isAutoGroup, isPolishGroup, orchestratorRole } from "./agent-groups.js";
import { buildContract, supervise, judgeLadder, normaliseState, markEmailed, polish, newPolish, POLISH, briefParkMail, parkedItems, blockedItems } from "./auto-supervisor.js";
import { backupPolicy } from "./auto-backup.js";
import { SECRETS } from "./secret-store.js";
import { makeRelayWorkLedger, defaultStateFile } from "./relay-work.js";
import { sanitizeThinking, withoutThinking, isThinkingBindingError } from "./thinking-strip.js";
// Polish stops a client may lift again (the human's own "off" / "good enough", then /auto polish on).
const HUMAN_OFF = ["polish is off for this run", "you said it is good as it is"];

// 2 (2026-09-27): one key can reach SEVERAL groups. whoami returns `groups: [...]` (was
// `group: {...}`) and /stream takes `group` (the slug) alongside `role`.
export const RELAY_PROTOCOL = 2;
const PREFIX = "/pi/relay/v1";
const MAX_BODY = Number(process.env.PI_RELAY_MAX_BODY || 32 * 1024 * 1024);
const CACHE_MS = 30_000;
const FAIL_WINDOW_MS = 15 * 60_000;
const FAIL_LIMIT = 20;
const MAX_CONCURRENT_PER_KEY = Number(process.env.PI_RELAY_MAX_CONCURRENT || 6);
// Per-key cap from RMM Settings > AI > pi Relay Keys (AIRelayKey.max_concurrent); null = the
// server-wide PI_RELAY_MAX_CONCURRENT default above.
function keyConcurrency(auth) {
  const n = Number(auth?.key?.max_concurrent);
  return Number.isFinite(n) && n > 0 ? n : MAX_CONCURRENT_PER_KEY;
}
const HEARTBEAT_MS = 15_000;
const LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];
const CLIENT_DIR = path.join(path.dirname(new URL(import.meta.url).pathname), "..", "relay-client");


// ------------------------------------------------------------------ small helpers
function json(res, status, body, extraHeaders = {}) {
  res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store", ...extraHeaders });
  res.end(JSON.stringify(body));
}

export function clientIp(req) {
  const peer = String(req.socket?.remoteAddress || "");
  const local = peer === "127.0.0.1" || peer === "::1" || peer === "::ffff:127.0.0.1";
  // Only trust the proxy's header when the connection really came from the local proxy.
  if (local) {
    const real = String(req.headers["x-real-ip"] || "").trim();
    if (real) return real;
    const fwd = String(req.headers["x-forwarded-for"] || "").split(",")[0].trim();
    if (fwd) return fwd;
  }
  return peer.replace(/^::ffff:/, "");
}

export function parseBasic(header) {
  const m = /^Basic\s+([A-Za-z0-9+/=_-]+)\s*$/i.exec(String(header || ""));
  if (!m) return null;
  let raw = "";
  try { raw = Buffer.from(m[1], "base64").toString("utf8"); } catch { return null; }
  const i = raw.indexOf(":");
  if (i <= 0) return null;
  const username = raw.slice(0, i).trim();
  const key = raw.slice(i + 1).trim();
  if (!username || !key || username.length > 254 || key.length > 200) return null;
  return { username, key };
}

export function effectiveReasoning(requested, roleLevel, model) {
  if (!model?.reasoning) return undefined;
  const cap = LEVELS.indexOf(String(roleLevel || "medium"));
  const want = requested == null ? cap : LEVELS.indexOf(String(requested));
  const idx = want < 0 ? cap : Math.min(want, cap < 0 ? LEVELS.length - 1 : cap);
  const level = LEVELS[Math.max(0, idx)];
  return level === "off" ? undefined : level;
}

// Strip the delta events' `partial` (the whole answer-so-far) for the two high-volume event
// types; the client rebuilds it. Everything else goes as pi produced it.
export function wireEvent(ev) {
  if (ev && (ev.type === "text_delta" || ev.type === "thinking_delta")) {
    const { partial, ...rest } = ev;
    return rest;
  }
  return ev;
}

async function readBody(req, limit) {
  return await new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on("data", (c) => {
      size += c.length;
      if (size > limit) { reject(Object.assign(new Error("body too large"), { status: 413 })); req.destroy(); return; }
      chunks.push(c);
    });
    req.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    req.on("error", reject);
  });
}

// ------------------------------------------------------------------ verification
async function djangoVerify(username, key, ip, client = "") {
  const secret = process.env.PI_RELAY_INTERNAL_SECRET || "";
  if (!secret) return { ok: false, status: 503, reason: "PI_RELAY_INTERNAL_SECRET not set", message: "Relay is not configured on the server." };
  const res = await fetch(`${CONFIG.trmmApiUrl}/core/ai/relay/verify/`, {
    method: "POST",
    headers: { "X-API-KEY": CONFIG.trmmApiKey, "X-Relay-Internal": secret, "Content-Type": "application/json" },
    // client: the X-Relay-Client header ("rmm-relay/1.2.1"), kept with the key's usage history.
    body: JSON.stringify({ username, key, ip, client }),
    signal: AbortSignal.timeout(15_000),
  });
  if (!res.ok) return { ok: false, status: 503, reason: `verify HTTP ${res.status}`, message: "Relay authentication service unavailable." };
  return await res.json();
}

export function makeRelay({ log = () => {}, piRuntime, verify = djangoVerify, ledger = null, work = undefined, sendEmail = (msg, opts) => trmm.sendEmail(msg, opts) } = {}) {
  const sink = ledger || ledgerSink(log);
  // TIME in the work ledger (src/relay-work.js): the PI addon's hours and what they cost, per
  // technician. `work: null` turns it off (tests); default posts through the RMM API.
  const workLedger = work !== undefined ? work : makeRelayWorkLedger({
    post: (entry) => trmm.logWork(entry), log,
    redact: (s) => SECRETS.redact(String(s || "")),
    stateFile: defaultStateFile(CONFIG.sessionsRoot),
  });
  // Per-instance state (one relay per bridge process).
  const verifyCache = new Map();   // sha256(user\0key\0ip) -> { at, result }
  const failures = new Map();      // ip -> [timestamps]
  const inFlight = new Map();      // key_id -> count
  const runtimes = new Map();      // sha256(provider keys) -> { at, rt }
  function locked(ip) {
    const now = Date.now();
    const list = (failures.get(ip) || []).filter((t) => now - t < FAIL_WINDOW_MS);
    if (list.length) failures.set(ip, list); else failures.delete(ip);
    return list.length >= FAIL_LIMIT;
  }
  function recordFailure(ip) {
    const list = failures.get(ip) || [];
    list.push(Date.now());
    failures.set(ip, list.slice(-FAIL_LIMIT * 2));
  }
  async function authenticate(req, res) {
    const ip = clientIp(req);
    if (locked(ip)) {
      json(res, 429, { error: "Too many failed sign-ins from this address. Try again in 15 minutes." });
      return null;
    }
    const cred = parseBasic(req.headers.authorization);
    if (!cred) {
      recordFailure(ip);
      json(res, 401, { error: "Relay credentials required (username + relay key)." }, { "WWW-Authenticate": 'Basic realm="pi-relay"' });
      return null;
    }
    const ck = crypto.createHash("sha256").update(`${cred.username.toLowerCase()}\0${cred.key}\0${ip}`).digest("hex");
    const hit = verifyCache.get(ck);
    let result = hit && Date.now() - hit.at < CACHE_MS ? hit.result : null;
    if (!result) {
      const client = String(req.headers["x-relay-client"] || "").slice(0, 64);
      try { result = await verify(cred.username, cred.key, ip, client); }
      catch (e) {
        log("relay_verify_error", ip, String(e?.message || e).slice(0, 200));
        json(res, 503, { error: "Relay authentication service unavailable." });
        return null;
      }
      if (result?.ok) verifyCache.set(ck, { at: Date.now(), result });
    }
    if (!result?.ok) {
      const status = Number(result?.status || 401);
      if (status === 401) recordFailure(ip);
      log("relay_denied", ip, cred.username, result?.reason || "?");
      // Credential problems all look the same to the caller; budget/disabled/IP say why.
      json(res, status, { error: status === 401 ? "Invalid, expired or revoked relay credentials." : (result?.message || "Denied.") });
      return null;
    }
    return { ...result, ip };
  }

  async function runtimeFor(providerKeys) {
    const h = crypto.createHash("sha256").update(JSON.stringify(Object.entries(providerKeys || {}).sort())).digest("hex");
    const hit = runtimes.get(h);
    if (hit && Date.now() - hit.at < 5 * 60_000) return hit.rt;
    const rt = await piRuntime(providerKeys || {});
    runtimes.set(h, { at: Date.now(), rt });
    for (const [k, v] of runtimes) if (Date.now() - v.at > 10 * 60_000) runtimes.delete(k);
    return rt;
  }

  function modelInfo(rt, role) {
    const m = rt.findModel(role.provider, role.model_id);
    if (!m) return null;
    return {
      provider: m.provider, model_id: m.id, name: m.name || role.display_name || m.id,
      reasoning: !!m.reasoning, input: m.input || ["text"], cost: m.cost || null,
      contextWindow: m.contextWindow || 128000, maxTokens: m.maxTokens || 16384,
      thinkingLevelMap: m.thinkingLevelMap || null,
    };
  }

  async function whoami(auth, res) {
    const rt = await runtimeFor(auth.provider_keys);
    // SELECTABLE MODELS IN THE CLIENT PICKER (owner, 2026-12-23): the client exposes one model per
    // group (its orchestrator) when the key has no explicit role scope. Roles stay in the payload
    // for delegation (a specialist child pi) and for the bridge's auto engine, but every role is
    // no longer shown as a separate model in Pi/OMP. A key narrowed to specific roles exposes
    // exactly those roles, as before.
    const roleScopeAll = !auth.scope || auth.scope.roles === "all";
    const groups = (auth.groups || []).map((g) => ({
      id: g.id, name: g.name, slug: g.slug, kind: g.kind, description: g.description,
      auto_summarize_tokens: g.auto_summarize_tokens,
      roles: (g.roles || []).map((r) => ({
        role: r.role, provider: r.provider, model_id: r.model_id, display_name: r.display_name,
        thinking_level: r.thinking_level, definition: r.definition || "", model: modelInfo(rt, r),
        selectable: roleScopeAll ? r.role === "orchestrator" : true,
      })),
    }));
    json(res, 200, {
      protocol: RELAY_PROTOCOL,
      user: auth.user,
      key: { key_id: auth.key.key_id, label: auth.key.label, expires_at: auth.key.expires_at, max_concurrent: keyConcurrency(auth),
        daily_budget_usd: auth.key.daily_budget_usd, monthly_budget_usd: auth.key.monthly_budget_usd, spend: auth.key.spend },
      groups,
    });
  }

  async function stream(auth, req, res) {
    const startedAt = Date.now();
    let body;
    try { body = JSON.parse(await readBody(req, MAX_BODY)); }
    catch (e) { json(res, e?.status || 400, { error: e?.status === 413 ? "Request too large." : "Body must be JSON." }); return; }
    if (Number(body?.protocol) !== RELAY_PROTOCOL) {
      json(res, 400, { error: `Relay protocol mismatch: server speaks ${RELAY_PROTOCOL}, client sent ${body?.protocol}. Update the rmm-relay extension.` });
      return;
    }
    const wanted = String(body.group || "").trim();
    const grp = wanted
      ? (auth.groups || []).find((g) => g.slug === wanted)
      : (auth.groups || [])[0];
    if (!grp) {
      json(res, 404, { error: `This key does not reach the group '${wanted}'. It reaches: ${(auth.groups || []).map((g) => g.slug).join(", ")}` });
      return;
    }
    const roleName = String(body.role || "orchestrator");
    const role = (grp.roles || []).find((r) => r.role === roleName);
    if (!role) {
      json(res, 404, { error: `Group '${grp.slug}' has no role '${roleName}'. Roles: ${(grp.roles || []).map((r) => r.role).join(", ")}` });
      return;
    }
    const messages = body?.context?.messages;
    if (!Array.isArray(messages) || !messages.length) { json(res, 400, { error: "context.messages is required." }); return; }

    const keyId = auth.key.key_id;
    const limit = keyConcurrency(auth);
    const n = inFlight.get(keyId) || 0;
    if (n >= limit) { json(res, 429, { error: `Too many simultaneous requests for this key (max ${limit}).` }); return; }
    inFlight.set(keyId, n + 1);

    const abort = new AbortController();
    const onClose = () => { if (!res.writableEnded) abort.abort(); };
    res.on("close", onClose);
    let heartbeat = null;
    const requestId = crypto.randomUUID();
    try {
      const rt = await runtimeFor(auth.provider_keys);
      // AUTO SEATS ARE CHOSEN HERE (owner, 2026-12-23). The client stays on rmm/<auto group>; the
      // bridge routes an orchestrator request to orchestrator / orchestrator-2 / orchestrator-3
      // from the server-side auto run record (/auto/supervise, /auto/seat). A client-named
      // seat is never trusted to raise the model.
      const o = body.options || {};
      let effectiveRole = role;
      if (isAutoGroup(grp) && /^orchestrator(-\d+)?$/.test(roleName)) {
        const runId = String(body.runId || o.runId || "").trim();
        const run = runId ? autoRuns.get(`${auth.key.key_id} ${runId}`) : null;
        if (run) {
          const level = Math.max(0, Math.min(2, Number(run.orchestrator_level) || 0));
          for (let l = level; l >= 0; l--) {
            const seat = (grp.roles || []).find((r) => r.role === orchestratorRole(l));
            if (seat) { effectiveRole = seat; break; }
          }
        }
      }
      const effectiveRoleName = effectiveRole.role;
      const model = rt.findModel(effectiveRole.provider, effectiveRole.model_id);
      if (!model) { json(res, 502, { error: `The server cannot run ${effectiveRole.provider}/${effectiveRole.model_id} (group '${grp.slug}', role '${effectiveRoleName}').` }); return; }
      const options = {
        signal: abort.signal,
        reasoning: effectiveReasoning(o.reasoning, effectiveRole.thinking_level, model),
        maxTokens: Math.min(Number(o.maxTokens) || model.maxTokens || 16384, model.maxTokens || 16384),
        ...(typeof o.temperature === "number" ? { temperature: o.temperature } : {}),
        ...(o.cacheRetention ? { cacheRetention: String(o.cacheRetention) } : {}),
        ...(o.toolChoice ? { toolChoice: o.toolChoice } : {}),
        // Scoped by key so two users can never share a provider-side cache session.
        sessionId: `relay-${keyId}-${String(o.sessionId || "").replace(/[^A-Za-z0-9_-]/g, "").slice(0, 40)}`,
      };

      res.writeHead(200, { "Content-Type": "application/x-ndjson", "Cache-Control": "no-store", "X-Accel-Buffering": "no" });
      const write = (obj) => { if (!res.writableEnded) res.write(JSON.stringify(obj) + "\n"); };
      write({ type: "relay_start", protocol: RELAY_PROTOCOL, request_id: requestId, group: grp.slug,
        provider: model.provider, model: model.id, reasoning: options.reasoning || "off" });
      let last = Date.now();
      heartbeat = setInterval(() => { if (Date.now() - last > HEARTBEAT_MS) { write({ type: "relay_ping" }); last = Date.now(); } }, 5000);

      // Local pi sends its whole conversation; after a move from one model to another it still holds the first
      // model's thinking blocks, which the SDK would replay to this one as plain text (thinking-strip.js).
      // On a signature/prefix refusal (a compacted or rewritten client transcript) retry once with every
      // thinking block dropped before the caller sees an error.
      const runModel = async (msgs, allowRetry, skipStart = false) => {
        const s = rt.raw.streamSimple(model, { messages: msgs }, options);
        let msg = null, errEv = null, sawContent = false, sawStart = false;
        for await (const ev of s) {
          if (ev.type === "error") {
            errEv = ev; msg = ev.error;
            if (sawContent) write(wireEvent(ev));
            break;
          }
          if (ev.type === "start") { sawStart = true; if (skipStart) continue; }
          else sawContent = true;
          write(wireEvent(ev)); last = Date.now();
          if (ev.type === "done") msg = ev.message;
        }
        if (!msg && !errEv) { try { msg = await s.result(); } catch { /* reported as an error event already */ } }
        if (errEv && !sawContent && allowRetry && isThinkingBindingError(msg)) {
          log("relay_thinking_retry", auth.user.username, keyId, grp.slug, effectiveRoleName, String(msg?.errorMessage || "").slice(0, 120));
          return await runModel(withoutThinking(messages).messages, false, sawStart);
        }
        if (errEv && !sawContent) write(wireEvent(errEv));
        return msg;
      };
      const final = await runModel(sanitizeThinking(messages, model), true);

      // Every request that reached a model is time on the technician's ledger - including an
      // aborted or failed one: they were working, and whatever it cost was spent.
      try {
        workLedger?.observe({ auth, messages, role: effectiveRoleName, group: grp.slug, model: `${model.provider}/${model.id}`,
          piSessionId: String(o.sessionId || ""), startedAt,
          cost: Number(final?.usage?.cost?.total || 0) });
      } catch { /* bookkeeping must never cost the answer */ }

      if (final?.usage) {
        const meter = makeCostMeter({
          send: () => {}, visible: false, log, key: `relay:${keyId}`,
          sessionId: `relay-${keyId}-${requestId}`,
          ledger: sink,
          context: { surface: "relay", role: effectiveRoleName === "orchestrator" ? "chat" : effectiveRoleName, actorUsername: auth.user.username },
        });
        meter.record(final);
      }
      log("relay", auth.user.username, keyId, grp.slug, effectiveRoleName, `${model.provider}/${model.id}`,
          `stop=${final?.stopReason || "?"}`, `$${Number(final?.usage?.cost?.total || 0).toFixed(5)}`, auth.ip);
      write({ type: "relay_end", request_id: requestId });
      res.end();
    } catch (e) {
      log("relay_error", auth.user?.username, keyId, String(e?.message || e).slice(0, 300));
      if (!res.headersSent) json(res, 500, { error: String(e?.message || e).slice(0, 300) });
      else { try { res.write(JSON.stringify({ type: "relay_error", error: String(e?.message || e).slice(0, 300) }) + "\n"); res.end(); } catch { /* gone */ } }
    } finally {
      if (heartbeat) clearInterval(heartbeat);
      res.off("close", onClose);
      inFlight.set(keyId, Math.max(0, (inFlight.get(keyId) || 1) - 1));
    }
  }

  // DOCUMENT READ (owner, 2026-11-02). A relay client (a laptop, another server) may be asked to
  // read a SharePoint/OneDrive link. The provider keys and the M365 app credentials live HERE, so
  // the document is fetched by the bridge and only the text crosses the wire. Same auth, same
  // ledger, same log line every other relay action leaves.
  async function readDocument(auth, req, res) {
    let body;
    try {
      body = JSON.parse(await readBody(req, 64 * 1024));
    } catch (e) {
      json(res, e?.status === 413 ? 413 : 400, { ok: false, error: e?.status === 413 ? "request too large" : "invalid JSON body" });
      return;
    }
    const url = String(body?.url || "").trim();
    if (!url) { json(res, 400, { ok: false, error: "url is required" }); return; }
    const offset = Math.max(0, Number(body?.offset || 0) || 0);
    try {
      const r = await readDocumentText(url, { offset });
      log("relay_document", auth.user?.username || "?", auth.key?.key_id || "-", url.slice(0, 200),
          r.ok ? `${r.totalChars || 0} chars` : `failed: ${String(r.error || "").slice(0, 140)}`);
      json(res, 200, r);
    } catch (e) {
      log("relay_document_error", auth.user?.username || "?", String(e?.message || e).slice(0, 200));
      json(res, 500, { ok: false, error: String(e?.message || e).slice(0, 300) });
    }
  }

  // CODING-AUTO (docs/AUTO.md). The supervisor, judges, the critic (/auto/polish, polish groups only) and the park mail for a local pi in auto
  // mode run HERE: the same code the RMM chats use (auto-supervisor.js), on the group's models,
  // billed to the ledger as surface "auto". The key must reach an auto group (one with a
  // supervisor). Responses carry decisions and state only - never tool output or secrets.
  const autoParked = new Map();   // `${key_id} ${state.id} ${item}` -> at (server-side once-per-item)
  // The cap counters of every auto run, kept HERE (key id + state.id): the client's cycle,
  // started_at and cap window are ignored, and its spend can only raise ours, never lower it.
  const autoRuns = new Map();     // `${key_id} ${state.id}` -> { cycle, spend_usd, started_at, cap_base, stop_reason, at }
  const RUN_TTL_MS = 7 * 86400_000;
  function autoRun(auth, state) {
    const k = `${auth.key.key_id} ${state.id}`;
    let r = autoRuns.get(k);
    if (!r) {
      r = { cycle: 0, spend_usd: 0, started_at: new Date().toISOString(), cap_base: null, day: null, stop_reason: "", orchestrator_level: 0, at: Date.now() };
      autoRuns.set(k, r);
    }
    r.at = Date.now();
    for (const [kk, v] of autoRuns) if (Date.now() - v.at > RUN_TTL_MS) autoRuns.delete(kk);
    return r;
  }
  /** Overwrite the client's cap fields with the server's record. */
  function applyRun(state, r) {
    state.cycle = r.cycle;
    state.spend_usd = Math.max(r.spend_usd, Number(state.spend_usd) || 0);
    r.spend_usd = state.spend_usd;
    state.started_at = r.started_at;
    state.cap_base = r.cap_base;
    // The day's allowance is the server's record too (auto-supervisor.js CAPS).
    if (r.day) state.day = r.day; else delete state.day;
    // Only the server can say a cap stopped this run (a client "cap" would reset the cap window).
    if (r.stop_reason === "cap") { state.stop_reason = "cap"; state.status = "stopped"; }
    else if (state.stop_reason === "cap") state.stop_reason = "";
  }
  function autoGroup(auth, wanted) {
    const groups = (auth.groups || []).filter(isAutoGroup);
    if (!groups.length) return null;
    const w = String(wanted || "").trim();
    return w ? groups.find((g) => g.slug === w) || null : groups[0];
  }
  function autoAsk(auth, rt, requestId, signal, spent) {
    return async ({ role, member, text, maxTokens = 4000 }) => {
      if (signal?.aborted) throw Object.assign(new Error("client disconnected"), { fatal: true });
      const model = rt.findModel(member.provider, member.model_id);
      if (!model) throw Object.assign(new Error(`the server cannot run ${member.provider}/${member.model_id} (${role})`), { fatal: true });
      const s = rt.raw.streamSimple(model, { messages: [{ role: "user", content: text, timestamp: Date.now() }] }, {
        reasoning: effectiveReasoning(null, member.thinking_level, model),
        maxTokens: Math.min(maxTokens, model.maxTokens || 16384),
        sessionId: `relay-auto-${auth.key.key_id}-${requestId}`,
        signal,
      });
      let final = null;
      for await (const ev of s) {
        if (ev.type === "done") final = ev.message;
        if (ev.type === "error") final = ev.error;
      }
      if (!final) { try { final = await s.result(); } catch { /* error event already seen */ } }
      if (final?.usage) {
        spent.usd += Number(final.usage.cost?.total || 0);
        makeCostMeter({
          send: () => {}, visible: false, log, key: `relay:${auth.key.key_id}`,
          sessionId: `relay-auto-${auth.key.key_id}-${requestId}-${crypto.randomUUID().slice(0, 8)}`,
          ledger: sink,
          context: { surface: "auto", role, actorUsername: auth.user.username },
        }).record(final);
      }
      if (final?.stopReason === "error" || final?.stopReason === "aborted") throw Object.assign(new Error(String(final.errorMessage || final.stopReason).slice(0, 200)), { fatal: !!signal?.aborted });
      const textOut = (final?.content || []).filter((c) => c.type === "text").map((c) => c.text).join("\n");
      return { text: textOut, cost: Number(final?.usage?.cost?.total || 0) };
    };
  }

  // Same per-key concurrency cap as /stream, and a client that hangs up aborts the model calls.
  async function auto(auth, req, res, op) {
    const keyId = auth.key.key_id;
    const limit = keyConcurrency(auth);
    const n = inFlight.get(keyId) || 0;
    if (n >= limit) { json(res, 429, { error: `Too many simultaneous requests for this key (max ${limit}).` }); return; }
    inFlight.set(keyId, n + 1);
    const abort = new AbortController();
    const onClose = () => { if (!res.writableEnded) abort.abort(); };
    res.on("close", onClose);
    try { await autoOp(auth, req, res, op, abort.signal); }
    finally {
      res.off("close", onClose);
      inFlight.set(keyId, Math.max(0, (inFlight.get(keyId) || 1) - 1));
    }
  }

  /** A client-sent ledger, reduced to what the code check and the prompts read. null = none sent. */
  function ledgerFrom(b) {
    const es = Array.isArray(b) ? b : Array.isArray(b?.entries) ? b.entries : null;
    if (!es) return null;
    return es.slice(-200).filter((e) => e && typeof e === "object").map((e) => ({
      id: String(e.id || "").slice(0, 60), target: String(e.target || "").slice(0, 200), agent_id: String(e.agent_id || "").slice(0, 80),
      host: String(e.host || "").slice(0, 120), kind: String(e.kind || "").slice(0, 10), spec: { preset: String(e.spec?.preset || "").slice(0, 30) },
      baseline: !!e.baseline, status: ["kept", "restored", "purged"].includes(e.status) ? e.status : "kept",
      created_at: String(e.created_at || "").slice(0, 40),
    }));
  }

  async function autoOp(auth, req, res, op, signal) {
    let body;
    try { body = JSON.parse(await readBody(req, 2 * 1024 * 1024)); }
    catch (e) { json(res, e?.status === 413 ? 413 : 400, { error: e?.status === 413 ? "Request too large." : "Body must be JSON." }); return; }
    if (!body || typeof body !== "object") { json(res, 400, { error: "Body must be a JSON object." }); return; }
    const grp = autoGroup(auth, body.group);
    if (!grp) {
      json(res, 404, { error: body.group ? `'${body.group}' is not an auto group this key reaches.` : "This key reaches no auto group (a group with a Diety / supervisor seat)." });
      return;
    }
    // The local kit's session-backup policy: the same mutation heuristics and preset scripts the
    // chats use (auto-backup.js). No model call, no state.
    if (op === "backup-policy") {
      log("relay_auto", auth.user?.username || "?", auth.key.key_id, grp.slug, "backup-policy");
      json(res, 200, backupPolicy());
      return;
    }
    let state = null;
    if (op !== "contract") {
      try { state = normaliseState(body.state); }
      catch (e) { json(res, 400, { error: `Bad state: ${String(e?.message || e).slice(0, 200)}` }); return; }
      // Mail goes to the KEY's owner, whatever the client put in its state.
      state.owner_email = String(auth.user?.email || "");
    }
    // POLISH (coding-auto-best): only a group with a critic. Refused before any model is touched.
    if (op === "polish" && !isPolishGroup(grp)) {
      json(res, 409, { error: `'${grp.slug}' is not a polish group (no critic member).` });
      return;
    }
    // The local auto loop asks the bridge to remember which orchestrator seat the run is on; /stream
    // then routes that run's orchestrator calls to it (no model switch on the local PC).
    if (op === "seat") {
      const lv = Math.max(0, Math.min(2, Number(state.orchestrator_level) || 0));
      const run = autoRun(auth, state);
      run.orchestrator_level = lv;
      log("relay_auto", auth.user?.username || "?", auth.key.key_id, grp.slug, "seat", `level=${lv}`, orchestratorRole(lv));
      json(res, 200, { level: lv, role: orchestratorRole(lv) });
      return;
    }
    const requestId = crypto.randomUUID();
    const rt = await runtimeFor(auth.provider_keys);
    const spent = { usd: 0 };
    const ask = autoAsk(auth, rt, requestId, signal, spent);
    const run = state ? autoRun(auth, state) : null;
    if (run) applyRun(state, run);
    const who = auth.user?.username || "?";
    try {
      if (op === "contract") {
        const request = String(body.request || "").trim();
        if (!request) { json(res, 400, { error: "request is required." }); return; }
        // previous: the client's last auto request ({kind, request, no_changes}) - a "try again" inherits its kind.
        const p = body.previous && typeof body.previous === "object" && typeof body.previous.request === "string"
          ? { kind: String(body.previous.kind || ""), request: body.previous.request.slice(0, 4000), no_changes: !!body.previous.no_changes } : null;
        const c = await buildContract({ ask, group: grp, request, context: body.context || "", previous: p });
        log("relay_auto", who, auth.key.key_id, grp.slug, "contract", `${c.items.length} items`, `$${c.cost.toFixed(5)}`);
        // cost_usd: what THIS call cost (the client adds it to its supervisor spend).
        json(res, 200, { kind: c.kind, items: c.items, phases: c.phases, why: c.why, ...(c.inherited ? { inherited: c.inherited } : {}), ...(c.quality_bar ? { quality_bar: c.quality_bar } : {}), cost_usd: +spent.usd.toFixed(6) });
        return;
      }
      if (op === "supervise") {
        const d = body.digest && typeof body.digest === "object" ? body.digest : {};
        const digest = {
          last_assistant: String(d.last_assistant || "").slice(0, 4000),
          tool_calls: (Array.isArray(d.tool_calls) ? d.tool_calls : []).slice(-60).map((c) => ({
            name: String(c?.name || "tool").slice(0, 80), args160: String(c?.args160 || "").slice(0, 160), error: String(c?.error || "").slice(0, 160) })),
          human_since_last: (Array.isArray(d.human_since_last) ? d.human_since_last : []).map((h) => String(h).slice(0, 1500)).slice(0, 20),
          context_pct: d.context_pct == null ? null : Number(d.context_pct),
        };
        const before = state.spend_usd;
        let out;
        // The client's backup ledger (optional; newer kits send it) - ids/targets/status only.
        try { out = await supervise({ ask, group: grp, state, digest, backups: ledgerFrom(body.backups) }); }
        finally { run.spend_usd += spent.usd; }
        // The server's counters are the truth: cycle as supervise() advanced it, spend as metered here.
        run.cycle = out.state.cycle;
        run.cap_base = out.state.cap_base || null;
        run.day = out.state.day || null;
        run.stop_reason = out.state.stop_reason === "cap" ? "cap" : "";
        run.orchestrator_level = Math.max(0, Math.min(2, Number(out.state.orchestrator_level) || 0));
        out.state.spend_usd = run.spend_usd;
        if (signal.aborted) { log("relay_auto", who, auth.key.key_id, grp.slug, "supervise", "client gone"); return; }
        log("relay_auto", who, auth.key.key_id, grp.slug, "supervise", `cycle=${out.state.cycle}`, out.decision.action, out.decision.risk, `$${(out.state.spend_usd - before).toFixed(5)}`);
        json(res, 200, { ...out, cost_usd: +spent.usd.toFixed(6) });
        return;
      }
      if (op === "judge") {
        const proposed = String(body.proposed_action || "").trim();
        if (!proposed) { json(res, 400, { error: "proposed_action is required." }); return; }
        let r;
        // With a ledger in the body the code check applies (yellow needs a backed-up target); an
        // older kit that sends none is judged by the models alone, as before.
        try { r = await judgeLadder({ ask, group: grp, state, item: body.item ? String(body.item) : null, proposed_action: proposed, why: String(body.why || ""),
          target: String(body.target || "").slice(0, 200), backups: ledgerFrom(body.backups) }); }
        finally { run.spend_usd += spent.usd; }
        if (signal.aborted) { log("relay_auto", who, auth.key.key_id, grp.slug, "judge", "client gone"); return; }
        log("relay_auto", who, auth.key.key_id, grp.slug, "judge", r.verdict, `level=${r.level}`);
        json(res, 200, { verdict: r.verdict, level: r.level, reasons: r.reasons, ...(r.uncovered !== undefined ? { uncovered: r.uncovered } : {}), cost_usd: +spent.usd.toFixed(6) });
        return;
      }
      if (op === "polish") {
        // The critic step at done: the client's last reply, its evidence digest and ledger. The server keeps the
        // polish spend base and round count of the run (a client cannot reset its own polish budget).
        if (!state.polish) state.polish = newPolish(state.kind);
        const before = state.spend_usd;
        const pol = state.polish;
        if (run.polish_base != null) pol.usd_base = run.polish_base;
        else if (pol.usd_base != null) pol.usd_base = Math.min(pol.usd_base, state.spend_usd);
        pol.round = Math.max(Number(pol.round) || 0, run.polish_round || 0);
        // Client-sent bookkeeping never goes beyond the server's: max_rounds at most the kind's cap, a stop the
        // server decided stays (only the human's own "off" may be lifted by the client), the pending improvements
        // are the server's, and "my last round was never sent" (which takes the round back) counts once per round.
        pol.max_rounds = Math.min(pol.max_rounds, POLISH.rounds[state.kind] ?? POLISH.rounds.do);
        if (run.polish_stopped && !HUMAN_OFF.includes(run.polish_stopped)) pol.stopped = run.polish_stopped;
        pol.pending = run.polish_pending || [];
        if (pol.pending.length && !pol.sent) {
          run.polish_takebacks = run.polish_takebacks || [];
          if (run.polish_takebacks.includes(pol.round)) pol.sent = true;
          else run.polish_takebacks.push(pol.round);
        }
        if (run.polish_round_usd_base != null) pol.round_usd_base = run.polish_round_usd_base;
        pol.last_round_usd = Math.max(Number(pol.last_round_usd) || 0, run.polish_last_round_usd || 0);
        const dec = body.decision && typeof body.decision === "object" ? body.decision : {};
        const decision = { action: "done", risk: "green", message: String(dec.message || "").slice(0, 2000), status_line: String(dec.status_line || "").slice(0, 200), why: String(dec.why || "").slice(0, 600) };
        const human = (Array.isArray(body.human_since_last) ? body.human_since_last : []).map((h) => String(h).slice(0, 1500)).slice(0, 20);
        let out;
        try { out = await polish({ ask, group: grp, state, decision, reply: String(body.reply || "").slice(0, 8000), evidence: String(body.evidence || "").slice(0, 6000),
          backups: ledgerFrom(body.backups), human }); }
        finally { run.spend_usd += spent.usd; }
        run.polish_base = out.state.polish?.usd_base ?? run.polish_base ?? null;
        run.polish_round = out.state.polish?.round || 0;
        run.polish_stopped = out.state.polish?.stopped || "";
        run.polish_pending = out.state.polish?.pending || [];
        run.polish_round_usd_base = out.state.polish?.round_usd_base ?? null;
        run.polish_last_round_usd = out.state.polish?.last_round_usd || 0;
        out.state.spend_usd = run.spend_usd;
        if (signal.aborted) { log("relay_auto", who, auth.key.key_id, grp.slug, "polish", "client gone"); return; }
        log("relay_auto", who, auth.key.key_id, grp.slug, "polish", out.decision.action, out.decision.risk, `round=${out.state.polish?.round}/${out.state.polish?.max_rounds}`, `$${(out.state.spend_usd - before).toFixed(5)}`);
        json(res, 200, { decision: out.decision, state: out.state, critic: out.critic, cost_usd: +spent.usd.toFixed(6) });
        return;
      }
      if (op === "park") {
        const item = String(body.item || "").trim();
        const question = String(body.question || "").trim();
        if (!item || !question) { json(res, 400, { error: "item and question are required." }); return; }
        const to = state.owner_email;
        const k = `${auth.key.key_id} ${state.id} ${item}`;
        let emailed = false;
        if (to && !autoParked.has(k) && markEmailed(state, `park:${item}`)) {
          autoParked.set(k, Date.now());
          try {
            // The briefest summary a human can act on; a registered credential value never reaches a mail, whatever the client sent.
            const parkedNow = parkedItems(state);
            const m = briefParkMail({
              question, item, request: state.request, ticketName: state.ticket?.name || "", redact: (t) => SECRETS.redact(t),
              parkedCount: Math.max(1, parkedNow.length), parked: parkedNow.map((i) => i.text), blockedCount: blockedItems(state).length,
            });
            await sendEmail({
              to,
              subject: SECRETS.redact(m.subject),
              body: SECRETS.redact(m.body),
              job_ref: `auto:${state.id}`,
              actor_email: to, actor_name: auth.user?.display || auth.user?.username || "",
            });
            emailed = true;
          } catch (e) {
            autoParked.delete(k);
            log("relay_auto_mail_error", who, auth.key.key_id, String(e?.message || e).slice(0, 200));
          }
        }
        for (const [kk, at] of autoParked) if (Date.now() - at > 7 * 86400_000) autoParked.delete(kk);
        log("relay_auto", who, auth.key.key_id, grp.slug, "park", item, emailed ? "emailed" : "not emailed");
        json(res, 200, { emailed });
        return;
      }
    } catch (e) {
      log("relay_auto_error", who, auth.key.key_id, op, String(e?.message || e).slice(0, 300));
      json(res, 502, { error: String(e?.message || e).slice(0, 300) });
    }
  }

  function serveClient(url, res) {
    const files = {
      "/client/index.ts": ["index.ts", "text/plain; charset=utf-8"],
      "/client/install.sh": ["install.sh", "text/x-shellscript; charset=utf-8"],
      "/client/install.ps1": ["install.ps1", "text/plain; charset=utf-8"],
    };
    const f = files[url.pathname.slice(PREFIX.length)];
    if (!f) return false;
    try {
      const body = fs.readFileSync(path.join(CLIENT_DIR, f[0]));
      res.writeHead(200, { "Content-Type": f[1], "Cache-Control": "no-cache" });
      res.end(body);
    } catch { json(res, 404, { error: "not found" }); }
    return true;
  }

  /** Returns true if the request was a relay request (handled). */
  async function handle(req, res, url) {
    if (!url.pathname.startsWith(PREFIX + "/") && url.pathname !== PREFIX) return false;
    try {
      if (url.pathname === `${PREFIX}/health` && req.method === "GET") {
        // Advertise the client version the installer is serving so a running client can tell
        // its user "a newer extension is available - re-run the installer" without an admin
        // having to chase everyone. Public and secret-free (the file is served publicly too).
        let clientVersion = "";
        try {
          const m = /const CLIENT_VERSION = "([^"]+)"/.exec(fs.readFileSync(path.join(CLIENT_DIR, "index.ts"), "utf8"));
          if (m) clientVersion = m[1];
        } catch { /* no client shipped on this deployment */ }
        json(res, 200, { ok: true, protocol: RELAY_PROTOCOL, client_version: clientVersion });
        return true;
      }
      if (req.method === "GET" && url.pathname.startsWith(`${PREFIX}/client/`)) { if (serveClient(url, res)) return true; }
      const auth = await authenticate(req, res);
      if (!auth) return true;
      if (url.pathname === `${PREFIX}/whoami` && req.method === "GET") { await whoami(auth, res); return true; }
      if (url.pathname === `${PREFIX}/stream` && req.method === "POST") { await stream(auth, req, res); return true; }
      if (url.pathname === `${PREFIX}/document` && req.method === "POST") { await readDocument(auth, req, res); return true; }
      {
        const m = /^\/pi\/relay\/v1\/auto\/(contract|supervise|judge|park|backup-policy|polish|seat)$/.exec(url.pathname);
        if (m && req.method === "POST") { await auto(auth, req, res, m[1]); return true; }
      }
      json(res, 404, { error: "Unknown relay endpoint." });
    } catch (e) {
      log("relay_error", "-", String(e?.message || e).slice(0, 300));
      if (!res.headersSent) json(res, 500, { error: "Relay error." });
    }
    return true;
  }

  return { handle, _test: { verifyCache, failures, inFlight } };
}
