// Keep one model's private reasoning from being replayed to another model, or to itself out of context.
//
// THE TWO FAILURES THIS PREVENTS
//
// 1. "This request was blocked as it seems to violate Anthropic's Terms of Service restrictions on reverse
//    engineering or duplicating model outputs" (TICKET/65106 and 65105 in December, TICKET/65375 on 2026-12-15).
//    Every time, a chat that had been running on one model (DeepSeek V4.1 Flash) was moved to a Claude model. The
//    SDK does not drop a thinking block that came from a different model: it turns it into ordinary assistant TEXT.
//    So Claude received tens of thousands of characters of another model's raw reasoning, presented as its own
//    earlier replies, and the provider's classifier refused the request (and billed it: $0.59 a try on 65375).
//    Reproduced on 2026-12-15: the same 200k-token conversation is refused with the thinking blocks and answered
//    without them.
//
// 2. "400 ... Invalid `signature` in `thinking` block. The block is bound to a different conversation"
//    (TICKET/65375, 2026-12-14). A thinking block is signed for the conversation it was produced in. A summary
//    rewrites everything before the kept messages, the kept messages still carry their signed blocks, and the
//    provider refuses them.
//
// A thinking block is the model's scratch work; the reply and the tool calls that followed it stay in the
// message. Dropping it changes nothing the next model needs.
//
// WHERE: sanitizeThinking() runs on the messages of EVERY model call - session-guard.js (all bridge sessions) and
// the relay's /stream (local pi). It never touches the stored conversation: the transcript keeps everything.
//
// WHY NOT edit the live conversation once (the first version of this file did): the SDK rebuilds the live
// messages from the stored transcript before a new prompt, so the blocks were back by the time the request went
// out ("thinking_stripped 66 block(s)" was logged on 65375 and the request was refused all the same).

const isThinking = (p) => p && (p.type === "thinking" || p.type === "redacted_thinking");
const PLACEHOLDER = [{ type: "text", text: "(no text)" }];
// Per session: "drop every thinking block produced up to this moment" (set by stripThinking). In memory only.
const WATERMARK = new WeakMap();

/** Timestamp in ms from a number, Date, numeric string or ISO string. 0 when unknown. */
function tsMs(v) {
  if (v == null || v === "") return 0;
  if (typeof v === "number") return Number.isFinite(v) ? v : 0;
  if (v instanceof Date) { const n = v.getTime(); return Number.isFinite(n) ? n : 0; }
  const s = String(v).trim();
  if (/^\d+$/.test(s)) return Number(s);
  const parsed = Date.parse(s);
  return Number.isFinite(parsed) ? parsed : 0;
}

/** Was this assistant message produced by the model that is about to be called? (the SDK's own test) */
function sameModel(m, model) {
  if (!model) return true;   // unknown target: leave the SDK's behaviour alone
  return m.provider === model.provider && m.api === model.api && m.model === model.id;
}

/**
 * The messages for one model call, without the thinking blocks that must not be replayed:
 *   - any from an assistant message produced by a DIFFERENT model than `model` (failure 1);
 *   - any older than the newest compaction summary in the list, except in the turn being continued (failure 2);
 *   - any produced up to `before` (a session's watermark: after a rejected turn or a seat change).
 * Blocks of the same model in the current, unsummarised stretch are kept - the provider wants those back.
 * Returns the SAME array when there is nothing to drop. Never mutates a message.
 */
export function sanitizeThinking(messages, model = null, { before = 0 } = {}) {
  if (!Array.isArray(messages) || !messages.length) return messages;
  // A compaction summary rewrites the prefix before every kept message, so any thinking block produced before
  // it is bound to a different conversation - even inside the tool loop being continued (Anthropic 400,
  // "Invalid signature in thinking block ... bound to a different conversation", 2026-12-23). Drop every
  // pre-summary block; blocks produced after the summary are safe and stay.
  let cut = 0;
  let cutUnknown = false;
  for (const m of messages) {
    if (m?.role !== "compactionSummary") continue;
    const t = tsMs(m.timestamp);
    if (t > cut) cut = t;
    else if (!t) cutUnknown = true;
  }
  const mark = Number(before) || 0;
  let changed = false;
  const out = messages.map((m) => {
    if (m?.role !== "assistant" || !Array.isArray(m.content) || !m.content.some(isThinking)) return m;
    const ts = tsMs(m.timestamp);
    const old = (mark > 0 && ts <= mark) || cutUnknown || (cut > 0 && (ts === 0 || ts <= cut));
    if (!old && sameModel(m, model)) return m;
    const content = m.content.filter((p) => !isThinking(p));
    changed = true;
    // A message that was ONLY thinking keeps a neutral placeholder, so the turn order stays valid.
    return { ...m, content: content.length ? content : PLACEHOLDER };
  });
  return changed ? out : messages;
}

/** Assistant messages without ANY thinking parts. Returns { messages, removed }. Never mutates the input. */
export function withoutThinking(messages) {
  let removed = 0;
  const out = (Array.isArray(messages) ? messages : []).map((m) => {
    if (m?.role !== "assistant" || !Array.isArray(m.content) || !m.content.some(isThinking)) return m;
    const content = m.content.filter((p) => !isThinking(p));
    removed += m.content.length - content.length;
    return { ...m, content: content.length ? content : PLACEHOLDER };
  });
  return { messages: out, removed };
}

/** The session's watermark for sanitizeThinking (0 = none). */
export const thinkingWatermark = (session) => (session && WATERMARK.get(session)) || 0;

/**
 * From now on, drop every thinking block this session has produced so far (on each following model call - see
 * sanitizeThinking). Called after an auto-mode summary, after a seat change, and when the provider rejected a turn
 * over a thinking block. Returns how many blocks the live conversation holds now (for the log; 0 = nothing to do).
 */
export function stripThinking(session, { log = null, key = "", why = "" } = {}) {
  try {
    if (!session || typeof session !== "object") return 0;
    const cur = session?.agent?.state?.messages;
    const n = Array.isArray(cur) ? cur.reduce((a, m) => a + (m?.role === "assistant" && Array.isArray(m.content) ? m.content.filter(isThinking).length : 0), 0) : 0;
    WATERMARK.set(session, Date.now());
    if (n) log?.("thinking_dropped", key, `${n} block(s) will not be replayed${why ? ` - ${why}` : ""}`);
    return n;
  } catch (e) {
    log?.("thinking_strip_error", key, String(e?.message || e).slice(0, 160));
    return 0;
  }
}

/**
 * Install the sanitizer on a session: every model call gets its messages through sanitizeThinking, for the model
 * the session is on at that moment. Chained after whatever transformContext is already there. Idempotent.
 */
export function guardThinking(session) {
  const agent = session?.agent;
  if (!agent || agent.__thinkingGuarded) return session;
  const prev = agent.transformContext;
  agent.transformContext = async (messages, signal) => {
    const base = prev ? await prev(messages, signal) : messages;
    try { return sanitizeThinking(base, session.model || agent.state?.model || null, { before: thinkingWatermark(session) }); }
    catch { return base; }
  };
  agent.__thinkingGuarded = true;
  return session;
}

/** The provider rejected the request because of a replayed thinking block (signature / conversation binding). */
export function isThinkingBindingError(message) {
  if (!message || message.role !== "assistant" || message.stopReason !== "error") return false;
  const why = String(message.errorMessage || "");
  return /thinking/i.test(why) && /(signature|bound to a different conversation|block_binding)/i.test(why);
}
