// PI ADDON TIME + COST IN THE WORK LEDGER (owner, 2026-11-16).
//
// "Time spent working through the PI addon needs to be tracked in the work ledger so I can see
// what my guys are working on - and the cost of that work needs to be in the ledger too."
//
// The pi relay (src/relay.js) is the PI addon: a technician's own pi, on a laptop or another
// server, running on the RMM's agent groups. Its MONEY already reached the spend ledger
// (AISpendEntry, surface "relay"), one row per model call. Its TIME reached nothing: the work
// ledger (TicketWorkEntry) only knew the RMM's own chats, so a tech who spent the afternoon in
// the PI addon looked idle in the productivity report while the bill showed the spend.
//
// How the time is measured - the SAME rule as the live chat recorder in server.js
// (makeWorkRecorder) and the transcript backfill, so a relay hour and a device-chat hour are the
// same hour:
//   * a request whose last message is the technician's ("user") is a HUMAN TURN; it opens or
//     extends a burst. A request that only carries tool results is the AI working - it extends
//     the burst's end, it is not a new turn - but only up to one idle cap after the last human
//     turn. Past that the technician is not shown to be there: a pi left running an overnight
//     poll loop (seen on prod: one tool call every 25 minutes until morning) is AI time and
//     money, not a person's hours. Its cost stays on the burst; evidence says how much of the
//     burst ran unattended.
//   * a silence longer than the idle cap (15 min) closes the burst ("walked away"); the burst
//     is then posted as ONE ledger row: span + lead-in + tail minutes, actor_kind tech_via_ai
//     (the tech was working, the AI was the tool), surface "relay".
//   * parallel pi windows are separate bursts and count in full (owner's ledger rule).
//
// What it was ABOUT: the row's note is the technician's own first request of the burst
// (redacted, cut short), and a TICKET/<n> they mention becomes the row's ticket_ref, so the
// ledger says what the time went on, not just how much.
//
// What it COST: every model call's reported cost (usage.cost.total - never recomputed) is added
// to the burst it belongs to, including the specialists the addon's `delegate` tool runs in a
// separate pi process (they fold into the same technician's open burst). It rides in the row's
// evidence (`cost_usd`, `cost_by_role`, `models`); the productivity report shows it beside the
// time, with the spend ledger's own "relay" total as the authoritative figure.
//
// A bridge restart must not lose an open burst, so open bursts are kept in a small state file
// and picked up again on start.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const MAX_PROMPTS = 5;
const PROMPT_CHARS = 160;
const NOTE_CHARS = 400;
const TICKET_RE = /\bTICKET\/\d{3,}\b/i;

/** The text of a pi message (string content or content blocks). */
export function messageText(m) {
  if (!m) return "";
  if (typeof m.content === "string") return m.content;
  if (!Array.isArray(m.content)) return "";
  return m.content.filter((c) => c && c.type === "text" && typeof c.text === "string").map((c) => c.text).join("\n");
}

/** One line, no runs of whitespace, cut to n characters. */
export function squash(s, n) {
  const t = String(s || "").replace(/\s+/g, " ").trim();
  return t.length > n ? `${t.slice(0, n - 1)}…` : t;
}

/**
 * Read one relay request: is it the technician speaking, the AI continuing, or a delegated
 * specialist? Pure, so it is tested without a network.
 */
export function classifyRequest({ messages, role }) {
  const list = Array.isArray(messages) ? messages : [];
  const last = list[list.length - 1] || null;
  const firstUser = list.find((m) => m?.role === "user") || null;
  const firstText = messageText(firstUser);
  // The addon's delegate tool starts a separate pi with "--no-session ... Task: <task>" on a
  // specialist role. Nobody is typing there: it is the orchestrator's tool call, so its cost
  // belongs to the technician's burst and its time is already inside that burst.
  const delegated = String(role || "orchestrator") !== "orchestrator" && /^Task:/.test(firstText.trim());
  const human = !delegated && last?.role === "user";
  const ts = Number(last?.timestamp);
  return {
    human,
    delegated,
    toolResult: last?.role === "toolResult",
    prompt: human ? messageText(last) : "",
    firstPrompt: firstText,
    userTimestamp: Number.isFinite(ts) && ts > 0 ? ts : null,
  };
}

function sessionKey(username, keyId, piSessionId, firstPrompt) {
  const sid = String(piSessionId || "").replace(/[^A-Za-z0-9_.:-]/g, "").slice(0, 80) ||
    // No session id from the client: the conversation's first message identifies it as well.
    `h${crypto.createHash("sha256").update(String(firstPrompt || "")).digest("hex").slice(0, 16)}`;
  return `${String(username || "").toLowerCase()}\u0000${keyId || ""}\u0000${sid}`;
}

/**
 * @param {object}   o
 * @param {Function} o.post       - posts one TicketWorkEntry (trmm.logWork); may reject
 * @param {Function} [o.log]
 * @param {Function} [o.redact]   - string -> string, applied to anything that leaves as text
 * @param {string}   [o.stateFile] - where open bursts survive a restart ("" = memory only)
 * @param {Function} [o.now]
 */
export function makeRelayWorkLedger({
  post, log = () => {}, redact = (s) => s, stateFile = "", now = () => Date.now(),
  idleCapMs = 15 * 60_000, leadIn = 2, tail = 2, sweepMs = 60_000, timers = true,
} = {}) {
  /** key -> session { username, display, keyId, keyLabel, sid, group, seq, burst|null } */
  const sessions = new Map();

  function persist() {
    if (!stateFile) return;
    try {
      const open = [...sessions.entries()].filter(([, s]) => s.burst).map(([k, s]) => [k, { ...s, burst: { ...s.burst, tickets: [...s.burst.tickets] } }]);
      const tmp = `${stateFile}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(open));
      fs.renameSync(tmp, stateFile);
    } catch (e) {
      log("relay_work_state_failed", String(e?.message || e).slice(0, 200));
    }
  }

  function restore() {
    if (!stateFile) return 0;
    try {
      if (!fs.existsSync(stateFile)) return 0;
      const rows = JSON.parse(fs.readFileSync(stateFile, "utf8"));
      for (const [k, s] of rows || []) {
        if (!s?.burst) continue;
        s.burst.tickets = new Set(s.burst.tickets || []);
        sessions.set(k, s);
      }
      return sessions.size;
    } catch (e) {
      log("relay_work_state_unreadable", String(e?.message || e).slice(0, 200));
      return 0;
    }
  }

  function newBurst(at) {
    return { start: at, last: at, attended: at, lastHuman: at, unattendedCalls: 0, turns: 0, calls: 0, toolResults: 0, delegatedCalls: 0,
      aiMs: 0, cost: 0, costByRole: {}, models: {}, prompts: [], tickets: new Set(), groups: [] };
  }

  /** Close a burst and post it. Returns the entry posted (or null if there was nothing to post). */
  function flush(s, reason) {
    const b = s.burst;
    s.burst = null;
    if (!b) return null;
    // Nothing a person did and nothing it cost: not work (a health probe, a dropped request).
    if (!b.turns && !(b.cost > 0)) return null;
    // Attended span: first human turn to the last moment the technician was shown to be there.
    const attendedTo = Math.min(b.last, b.attended ?? b.last);
    const span = Math.max(0, (attendedTo - b.start) / 60000);
    const minutes = b.turns ? Math.round((span + leadIn + tail) * 10) / 10 : 0;
    const cost = Math.round(b.cost * 1e6) / 1e6;
    s.seq = (s.seq || 0) + 1;
    const first = b.prompts[0] || "";
    const entry = {
      ticket_ref: [...b.tickets][0] || "",
      agent_id: "",
      surface: "relay",
      actor_kind: "tech_via_ai",
      actor_username: s.username,
      started_at: new Date(b.start).toISOString(),
      ended_at: new Date(b.turns ? attendedTo : b.last).toISOString(),
      human_minutes: minutes,
      ai_minutes: Math.round((b.aiMs / 60000) * 10) / 10,
      confidence: "measured",
      method: `relay-burst-split${Math.round(idleCapMs / 60000)}/lead${leadIn}/tail${tail}`,
      evidence: {
        source: "pi_relay",
        pi_session: s.sid,
        key_id: s.keyId,
        key_label: s.keyLabel || "",
        groups: b.groups,
        burst: s.seq,
        human_turns: b.turns,
        model_calls: b.calls,
        tool_result_calls: b.toolResults,
        delegated_calls: b.delegatedCalls,
        raw_span_min: Math.round(span * 10) / 10,
        unattended_calls: b.unattendedCalls || 0,
        unattended_min: Math.round(Math.max(0, (b.last - attendedTo) / 60000) * 10) / 10,
        ai_last_at: new Date(b.last).toISOString(),
        cost_usd: cost,
        cost_by_role: Object.fromEntries(Object.entries(b.costByRole).map(([k, v]) => [k, Math.round(v * 1e6) / 1e6])),
        models: b.models,
        prompts: b.prompts,
        tickets: [...b.tickets],
        closed_by: reason,
      },
      source: "live:relay",
      note: squash(first, NOTE_CHARS) || (b.turns ? "" : "delegated specialist work"),
    };
    Promise.resolve()
      .then(() => post(entry))
      .then(() => log("relay_work", s.username, s.keyId, `${minutes}m`, `$${cost.toFixed(4)}`, `turns=${b.turns}`, reason))
      .catch((e) => log("relay_work_post_failed", s.username, s.keyId, `${minutes}m $${cost.toFixed(4)}`, String(e?.message || e).slice(0, 200)));
    return entry;
  }

  /** The technician's most recently active burst - where a delegated specialist's cost lands. */
  function openBurstOf(username, at) {
    let best = null;
    for (const s of sessions.values()) {
      if (s.username !== username || !s.burst) continue;
      if (at - s.burst.last > idleCapMs) continue;
      if (!best || s.burst.last > best.burst.last) best = s;
    }
    return best;
  }

  /**
   * Record one finished relay request.
   * @param {object} r
   * @param {object} r.auth      - the verified relay auth ({ user:{username,display}, key:{key_id,label} })
   * @param {Array}  r.messages  - the request's context.messages
   * @param {string} r.role      - group role ("orchestrator", "coder", ...)
   * @param {string} r.group     - group slug
   * @param {string} r.model     - provider/model
   * @param {string} r.piSessionId - options.sessionId from the client
   * @param {number} r.startedAt - ms, when the request arrived
   * @param {number} r.cost      - usage.cost.total as reported (0 when unpriced/failed)
   */
  function observe({ auth, messages, role = "orchestrator", group = "", model = "", piSessionId = "", startedAt, cost = 0 }) {
    try {
      const username = String(auth?.user?.username || "");
      if (!username) return;
      const at = now();
      const begun = Number(startedAt) || at;
      const c = classifyRequest({ messages, role });
      const usd = Number(cost) || 0;

      if (c.delegated) {
        const host = openBurstOf(username, at);
        const s = host || ensure(username, auth, `delegate-${role}`, "");
        s.lastSeen = at;
        if (!s.burst) s.burst = newBurst(begun);
        addCall(s.burst, { role, group, model, usd, begun, at });
        s.burst.delegatedCalls += 1;
        persist();
        return;
      }

      const s = ensure(username, auth, piSessionId, c.firstPrompt);
      s.lastSeen = at;
      // Only the technician speaking can split a burst. The AI continuing (tool results coming
      // back) extends it, however long the tool ran.
      // pi re-sends the same last message when it retries a failed call: one turn, not two.
      const retry = c.human && c.userTimestamp && s.lastHumanTs === c.userTimestamp;
      if (c.human && !retry) {
        s.lastHumanTs = c.userTimestamp || null;
        // When the technician actually pressed enter, if the client says so and it is sane.
        const typed = c.userTimestamp && c.userTimestamp <= begun + 5_000 && begun - c.userTimestamp < idleCapMs
          ? c.userTimestamp : begun;
        // Split on the technician's own absence, not the AI's: a loop that kept calling all night
        // does not join the evening's work to the morning's.
        if (s.burst && typed - Math.min(s.burst.last, s.burst.attended ?? s.burst.last) > idleCapMs) flush(s, "idle gap");
        if (!s.burst) s.burst = newBurst(typed);
        s.burst.turns += 1;
        s.burst.lastHuman = typed;
        const p = squash(redact(c.prompt), PROMPT_CHARS);
        if (p && s.burst.prompts.length < MAX_PROMPTS) s.burst.prompts.push(p);
        const t = TICKET_RE.exec(c.prompt);
        if (t) s.burst.tickets.add(t[0].toUpperCase());
      } else if (!s.burst) {
        // The AI continuing a turn whose burst already closed (a long tool run after a restart,
        // or a request that started before the idle cut). Its cost still needs a home.
        s.burst = newBurst(begun);
      }
      if (c.toolResult) s.burst.toolResults += 1;
      const b = s.burst;
      if (b.turns) {
        // How far this call carries the technician's attended time: to its end, but never more
        // than one idle cap past their last turn.
        const reach = Math.min(at, (b.lastHuman ?? b.start) + idleCapMs);
        if (reach > (b.attended ?? b.start)) b.attended = reach;
        if (at > (b.lastHuman ?? b.start) + idleCapMs) b.unattendedCalls = (b.unattendedCalls || 0) + 1;
      }
      addCall(b, { role, group, model, usd, begun, at });
      persist();
    } catch (e) {
      // Bookkeeping must never cost the technician their answer.
      log("relay_work_error", String(e?.message || e).slice(0, 200));
    }
  }

  function ensure(username, auth, piSessionId, firstPrompt) {
    const k = sessionKey(username, auth?.key?.key_id, piSessionId, firstPrompt);
    let s = sessions.get(k);
    if (!s) {
      s = { username, keyId: String(auth?.key?.key_id || ""), keyLabel: String(auth?.key?.label || ""),
        sid: String(piSessionId || "").slice(0, 80) || k.split("\u0000")[2], seq: 0, burst: null };
      sessions.set(k, s);
    }
    return s;
  }

  function addCall(b, { role, group, model, usd, begun, at }) {
    b.calls += 1;
    b.last = Math.max(b.last, at);
    b.aiMs += Math.max(0, at - begun);
    b.cost += usd;
    const r = String(role || "orchestrator");
    b.costByRole[r] = (b.costByRole[r] || 0) + usd;
    if (model) b.models[model] = (b.models[model] || 0) + 1;
    if (group && !b.groups.includes(group)) b.groups.push(group);
  }

  /** Close every burst that has been quiet past the idle cap. */
  function sweep() {
    const at = now();
    let closed = 0;
    for (const [k, s] of sessions) {
      if (s.burst && at - s.burst.last > idleCapMs) { flush(s, "idle"); closed++; }
      if (!s.burst && at - (s.lastSeen || 0) > 24 * 3600_000) sessions.delete(k);
    }
    if (closed) persist();
    return closed;
  }

  /** Close everything now (tests; an operator who wants the ledger current). */
  function flushAll(reason = "flushed") {
    const out = [];
    for (const s of sessions.values()) { const e = flush(s, reason); if (e) out.push(e); }
    persist();
    return out;
  }

  const restored = restore();
  if (restored) log("relay_work_restored", `${restored} open burst(s)`);
  let timer = null;
  if (timers) {
    timer = setInterval(sweep, sweepMs);
    timer.unref?.();
  }

  return { observe, sweep, flushAll, stop: () => timer && clearInterval(timer), _sessions: sessions };
}

/** Where open bursts are kept across restarts: beside the spend outbox. */
export function defaultStateFile(sessionsRoot) {
  return process.env.PI_RELAY_WORK_STATE || path.join(path.dirname(sessionsRoot || "/tmp/x"), "relay-work.json");
}
