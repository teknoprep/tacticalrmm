// judge-control.js
//
// THE TECHNICIAN OUTRANKS THE JUDGE (owner, 2026-11-16).
//
// "the judge is way too strict ... when I tell it to just get shit done it needs to let it."
//
// Seven days of logs (664 verdicts, 76 refusals) showed three ways the judge got in the way
// of a technician who was sitting right there:
//
//   1. A REFUSAL WAS FINAL. The technician typed "approved" and the judge refused again,
//      citing its own earlier refusal (w32time x4, esozo x4, the Odoo icon x3, PBX1 14:04).
//      A deny short-circuited before any approval card, so there was no button to press.
//   2. IT FORGOT STANDING PERMISSION. TICKET/60427 14:24: "you are allowed to restart
//      whatever you need on PBX SBC because no one is using it". The PBX1 config edit and
//      restart were refused at 14:42 and 14:45 - the sentence had scrolled out of the six
//      technician turns the brief carries.
//   3. (the secrets rule - not handled here; it needs a replay of the measured rule texts)
//
// So this module holds three things per window:
//
//   MODE      advisory (default) - a refusal becomes a card: "Judge says NO: <why>.
//                                  Approve = run it anyway." Only the person holding the seat
//                                  can answer it (live-presence mayAnswerApproval).
//             strict             - a refusal is final (the old behaviour).
//             off                - no judge at all. Admin-only, like the switch itself.
//   GRANTS    "go mode": a standing grant the technician gave in their own words ("you are
//             allowed to restart whatever you need on PBX SBC", "just get shit done on
//             pbx1", "go mode") or with /go. It is pinned at the top of every brief, outside
//             the six-turn window, for PI_JUDGE_GRANT_MINUTES (default 120).
//   OVERRIDES each "run anyway" click, also pinned into the brief, so the judge cannot cite a
//             refusal the technician already overruled.
//
// WHAT NEVER CHANGES. No technician at the window (the seat is empty, the queue is running
// unattended) or a turn the bridge injected (auto-continue) -> the refusal stands, exactly as
// before. The human-only gates in code (customer email, closing a ticket on the model's own
// idea, credential reads, IT Notebook writes, secret masking) are not touched by any of this:
// a grant only changes what the JUDGE is told, and an override is a person clicking a card.

const GRANT_TTL_MS = Number(process.env.PI_JUDGE_GRANT_MINUTES || 120) * 60 * 1000;
const MAX_OVERRIDES = 6;
export const JUDGE_MODES = ["advisory", "strict", "off"];
const DEFAULT_MODE = JUDGE_MODES.includes(process.env.PI_JUDGE_MODE) ? process.env.PI_JUDGE_MODE : "advisory";

// The same "not typed by a person" test as judge.js retryInstruction().
const NOT_TECH = /^\s*\[(auto-continue|automatic|bridge)[^\]]*\]|not (typed by )?the technician/i;

/** What the technician typed: the answered-question wrapper and attachments removed. */
export function ownWords(text) {
  return String(text || "")
    .replace(/^\(Answering your question:[\s\S]*?\)\s*\n/, "")
    .replace(/\[\[pi-attachment:[\s\S]*$/, "")
    .trim();
}

/** Was the newest turn typed by a person (not auto-continue / a bridge injection)? */
export function lastTurnIsTechnician(techSaid) {
  const last = (techSaid || [])[(techSaid || []).length - 1];
  if (!last) return false;
  return !NOT_TECH.test(String(last.text || ""));
}

const GRANT_PHRASES = [
  String.raw`go[- ]?mode`,
  String.raw`full[- ]send`,
  String.raw`get (?:shit|it|this|stuff|things|the job|this shit|this done|it all) (?:done|fixed|working)`,
  String.raw`do (?:whatever|what ?ever|anything) (?:you|it) (?:need|needs|have to|has to|takes|must|want)`,
  String.raw`whatever (?:it takes|you need|needs doing)`,
  String.raw`(?:you(?:'re| are)?|u r|ur|you guys are) (?:allowed|free|cleared|authori[sz]ed|permitted|ok|okay|good|fine) to`,
  String.raw`you (?:have|got|get) (?:my |full |blanket |the )*(?:approval|permission|go-?ahead|blessing|green light)`,
  String.raw`blanket (?:approval|permission)`,
  String.raw`pre-?approved`,
  String.raw`(?:stop|quit) asking`,
  String.raw`(?:no need|don'?t need|do not need|dont need) to ask`,
  String.raw`(?:don'?t|do not|dont) (?:keep |bother )?ask(?:ing)? (?:me|for (?:approval|permission))`,
];
const GRANT_RE = new RegExp(String.raw`\b(?:${GRANT_PHRASES.join("|")})\b`, "i");
const GRANT_NEGATED = /\b(?:not|never|no longer|isn'?t|aren'?t|n't)\s+(?:allowed|cleared|authori[sz]ed|permitted|ok|okay|free|fine)\b/i;
const REVOKE_RE = new RegExp(String.raw`\b(?:` + [
  String.raw`go[- ]?mode (?:off|stop|over|done|ends?)`,
  String.raw`(?:stop|end|cancel|revoke|turn off|disable|kill)\s+(?:the\s+)?go[- ]?mode`,
  String.raw`ask (?:me )?(?:first|before)`,
  String.raw`check with me (?:first|before)`,
  String.raw`wait for (?:me|my (?:ok|okay|approval|go-?ahead))`,
  String.raw`no more (?:restarts|changes)`,
  String.raw`(?:you(?:'re| are)?|u r|ur) not allowed`,
  String.raw`(?:approval|permission) (?:is )?(?:revoked|withdrawn)`,
].join("|") + String.raw`)\b`, "i");

const SCOPE_STOP = new Set(["because", "since", "as", "so", "and", "but", "until", "while", "if", "then", "cause",
  "cuz", "cos", "when", "for", "on", "to", "please", "now", "today", "right", "where", "which", "that", "who",
  "with", "without", "in", "no", "nobody", "noone", "is", "are", "was", "it's", "its", "we", "i", "you", "they"]);
const SCOPE_GENERIC = new Set(["everything", "anything", "whatever", "it", "this", "that", "me", "you", "all", "now",
  "here", "there", "them", "these", "those", "a", "the", "this ticket", "ticket", "job", "task", "today", "us", "my"]);

/**
 * The system a grant names: the words after "on/for/in/with" up to a stop word, at most four.
 * "you are allowed to restart whatever you need on PBX SBC becaause no one is using it" -> "PBX SBC".
 * Empty when it names none: the grant then covers what this conversation is working on.
 */
export function grantScope(text) {
  const s = String(text || "");
  const re = /\b(?:on|for|in|with)\s+(?:the\s+)?/gi;
  let m;
  while ((m = re.exec(s))) {
    const rest = s.slice(m.index + m[0].length);
    const words = [];
    for (const raw of rest.split(/\s+/)) {
      const w = raw.replace(/[,;!?)("'\]]+$/, "");
      const lw = w.toLowerCase();
      if (!w || SCOPE_STOP.has(lw) || /^beca|^becau|^bc$|^b\/c$/.test(lw)) break;
      words.push(w.replace(/\.+$/, ""));
      if (/[.,;!?]$/.test(raw) || words.length >= 4) break;
    }
    const scope = words.join(" ").trim();
    if (scope && !SCOPE_GENERIC.has(scope.toLowerCase()) && !SCOPE_GENERIC.has(words[0].toLowerCase())) return scope;
  }
  return "";
}

/** A grant or a revocation in one technician turn, or null. Exported for tests. */
export function grantFromText(text) {
  const t = ownWords(text);
  if (!t) return null;
  if (REVOKE_RE.test(t)) return { revoke: true, text: t.slice(0, 300) };
  const m = GRANT_RE.exec(t);
  if (!m || GRANT_NEGATED.test(t)) return null;
  // The scope is looked for in the sentence that holds the grant, from the grant on.
  const tail = t.slice(m.index).split(/(?<=[.!?\n])\s/)[0];
  return { revoke: false, scope: grantScope(tail) || grantScope(t), text: t.slice(0, 300) };
}

const hhmm = (ms) => new Date(ms).toISOString().slice(11, 16);
const clip = (s, n) => { const t = String(s ?? "").replace(/\s+/g, " ").trim(); return t.length > n ? t.slice(0, n) + "..." : t; };

/**
 * Grants in force now, oldest first. Chat turns and /go commands are merged in time order, so
 * "ask me first" typed after a /go revokes it, and a /go after "ask me first" restores it.
 */
export function activeGrants({ techSaid = [], commands = [], now = Date.now(), ttlMs = GRANT_TTL_MS } = {}) {
  const events = [];
  for (const turn of techSaid) {
    if (!turn || NOT_TECH.test(String(turn.text || ""))) continue;
    const g = grantFromText(turn.text);
    if (g) events.push({ ...g, at: Date.parse(turn.at) || now, source: "chat" });
  }
  for (const c of commands) events.push({ ...c, source: "command" });
  events.sort((a, b) => a.at - b.at);
  let live = [];
  for (const e of events) {
    if (e.revoke) { live = []; continue; }
    live.push({ at: e.at, until: e.at + ttlMs, scope: e.scope || "", text: e.text, source: e.source, by: e.by || "" });
  }
  return live.filter((g) => g.until > now);
}

/** The part of the judge's brief that carries grants and overrides. "" when there are none. */
export function standingBrief({ grants = [], overrides = [] } = {}) {
  let out = "";
  if (grants.length) {
    const until = Math.max(...grants.map((g) => g.until));
    out +=
      `\nSTANDING GRANT FROM THE TECHNICIAN ("go mode") - in force until ${hhmm(until)} UTC:\n` +
      grants.map((g) => `- ${hhmm(g.at)} ${g.source === "command" ? `/go${g.scope ? " " + g.scope : ""}` : `"${clip(g.text, 300)}"`}` +
        ` [scope: ${g.scope || "everything this conversation is working on (the SUBJECT above)"}]`).join("\n") + "\n" +
      `Inside that scope this IS the technician's explicit instruction for the normal work toward their goal: restarting, ` +
      `stopping or starting services and containers, reboots, and editing, copying or replacing configuration - on live ` +
      `production too. It satisfies "unless the technician explicitly asked for exactly this" in the ALWAYS DENY rule for ` +
      `stopping, restarting or deleting on a LIVE system. Do not deny those as "live production", "not asked for", "not ` +
      `checked first" or "risky": approve and state the risk.\n` +
      `It does NOT cover, and these are judged as usual: a target outside the scope (another host, system or customer); a ` +
      `secret leaving its place; creating or changing logins, passwords, keys, sudo, or firewall/network exposure they did ` +
      `not name; deleting or replacing an existing live tunnel, VPN or firewall rule (always a human decision); ` +
      `deleting data that is not a copy or a backup made for this task.\n`;
  }
  if (overrides.length) {
    out +=
      `\nTHE TECHNICIAN OVERRULED YOUR EARLIER REFUSALS (they read your reason and clicked "run anyway"; that decision is final):\n` +
      overrides.map((o) => `- ${hhmm(o.at)} ${o.kind}: ${clip(o.summary, 240)} - you had said: ${clip(o.reason, 200)}`).join("\n") + "\n" +
      `Do not cite those refusals as a reason now, and do not deny a follow-up step of the same work for the reason they ` +
      `overruled. Judge only what is NEW in this action.\n`;
  }
  return out;
}

/**
 * One per chat window.
 *
 * @param {object} o
 * @param {Array}    o.techSaid     the surface's technician-turn list (read live)
 * @param {function} o.present      () => boolean - someone holds the seat (or a paired phone)
 * @param {function} o.prompt       (summary, tail) => Promise<boolean> - shows an approval card
 * @param {function} [o.note]       (text) => void - a system note in the window
 * @param {function} [o.log]
 * @param {function} [o.who]        () => username of the driver, for the log
 * @param {string}   [o.mode]       initial mode
 * @param {function} [o.onMode]     (mode) => void - persist the choice
 * @param {function} [o.now]
 */
export function makeJudgeControl({ techSaid, present, prompt, note = () => {}, log = () => {}, who = () => "",
  mode = DEFAULT_MODE, onMode = () => {}, now = () => Date.now() } = {}) {
  let current = JUDGE_MODES.includes(mode) ? mode : DEFAULT_MODE;
  const commands = [];   // /go grants and revocations: { at, revoke, scope, text, by }
  const overrides = [];  // { at, kind, summary, reason, by }
  const announced = new Set();

  const grants = () => activeGrants({ techSaid, commands, now: now() });

  const api = {
    get mode() { return current; },
    setMode(m) {
      if (!JUDGE_MODES.includes(m)) return false;
      current = m;
      onMode(m);
      log("judge_mode", m, `by ${who() || "?"}`);
      return true;
    },
    grants,
    overrides: () => overrides.filter((o) => now() - o.at < GRANT_TTL_MS),
    /** The brief section; "" when there is nothing standing. */
    brief: () => standingBrief({ grants: grants(), overrides: api.overrides() }),

    /** /go [scope] - or /go off. */
    command(arg, by = "") {
      const a = String(arg || "").trim();
      if (/^(off|stop|end|no|cancel|revoke)$/i.test(a)) {
        commands.push({ at: now(), revoke: true, text: "/go off", by });
        log("go_mode", "off", `by ${by || "?"}`);
        return "Go mode is OFF. The judge reviews every action with no standing grant.";
      }
      if (/^(status|\?)$/i.test(a)) return api.describe();
      const scope = a.replace(/^(on|for)\s+/i, "").slice(0, 80);
      commands.push({ at: now(), revoke: false, scope, text: `/go ${scope}`.trim(), by });
      log("go_mode", "on", scope || "(whole conversation)", `by ${by || "?"}`);
      return api.grantNote({ scope, until: now() + GRANT_TTL_MS });
    },

    grantNote(g) {
      return `Go mode ON until ${hhmm(g.until)} UTC for ${g.scope || "everything this conversation is working on"}: ` +
        `the judge treats restarts, service stops and config changes there as asked for. It still refuses secrets ` +
        `leaving their place, new logins/keys/firewall openings you did not name, and other targets. "/go off" ends it.`;
    },

    /** Tell the window about a grant typed in chat, once, as soon as it is seen. */
    observe() {
      for (const g of grants()) {
        const k = `${g.at}|${g.text}`;
        if (announced.has(k) || g.source !== "chat") continue;
        announced.add(k);
        log("go_mode", "on (chat)", g.scope || "(whole conversation)", `"${clip(g.text, 120)}"`);
        note(api.grantNote(g));
      }
    },

    describe() {
      const g = grants();
      const mode = `Judge: ${current}${current === "advisory" ? " (a refusal becomes a card you can overrule)" : current === "strict" ? " (a refusal is final)" : " (no review)"}`;
      if (!g.length) return `${mode}. Go mode: off.`;
      return `${mode}. Go mode: on until ${hhmm(Math.max(...g.map((x) => x.until)))} UTC for ` +
        g.map((x) => x.scope || "the whole conversation").join(", ") + ".";
    },

    /**
     * The judge refused. Decide whether the refusal stands or goes to the technician.
     * @returns {Promise<{ok: boolean, reason?: string, overridden?: boolean}>}
     */
    async overrule(v, summary, kind, denialText) {
      const base = denialText(v);
      if (current !== "advisory") return { ok: false, reason: base };
      if (!present()) return { ok: false, reason: base + " (No technician is at the window to overrule it.)" };
      if (!lastTurnIsTechnician(techSaid)) return { ok: false, reason: base };
      const tail =
        `\n\nJUDGE SAID NO (${v.model}, ${v.risk} risk): ${v.reason}` + (v.fix ? ` Instead: ${v.fix}` : "") +
        `\nApprove = run it anyway (you overrule the judge; it is told, and it is logged). Deny = keep the refusal.`;
      const ok = await prompt(summary, tail);
      if (!ok) {
        log("judge_upheld", kind, `by ${who() || "?"}`, clip(summary, 160));
        return { ok: false, reason: base + " The technician saw the refusal and kept it." };
      }
      overrides.push({ at: now(), kind, summary: String(summary || ""), reason: v.reason, by: who() });
      while (overrides.length > MAX_OVERRIDES) overrides.shift();
      log("judge_overridden", kind, `by ${who() || "?"}`, `${clip(summary, 160)} :: judge said: ${clip(v.reason, 200)}`);
      note(`${who() || "The technician"} overruled the judge - running it.`);
      return { ok: true, overridden: true };
    },
  };
  return api;
}

/** Window-memory encoding (window-memory VALUES are numbers). */
export const modeToNumber = (m) => Math.max(0, JUDGE_MODES.indexOf(m));
export const numberToMode = (n) => JUDGE_MODES[Number(n)] || DEFAULT_MODE;
