// CODING-AUTO LOOP for the chat surfaces (device chat, ticket chat). See docs/AUTO.md.
//
// server.js calls `afterTurn()` inside the SAME inTurn as the technician's prompt, in place of
// continueIfStalled (so the two never both push the model). The loop: supervise the stop, act on
// the decision, prompt the orchestrator, repeat - until done, a human is needed, Stop is pressed,
// or a human message is waiting in the queue (it runs next and becomes an amendment).
//
// Everything surface-specific is injected, so the loop itself has no idea whether it runs in the
// device chat or the ticket chat, and the test drives it with fakes.
import { isAutoGroup, isPolishGroup, isProjectGroup, orchestratorRole } from "./agent-groups.js";
import { oneQuestion, isExplicitYes } from "./auto-guards.js";
import { SECRETS } from "./secret-store.js";
import {
  newState, normaliseState, applyContract, buildContract, supervise, judgeLadder, applyVerdict,
  digestFromMessages, contractText, statusText, openItems, markEmailed, approveItem, denyItem,
  amend, waitForHuman, parkedItems, COMPACT_INSTRUCTIONS, CAPS, HUMAN_STYLE, statusLine, costAsked, costLine, tidyWrapup, humanizeMarkers,
  polish, newPolish, polishEvidence, polishWrapLines, POLISH, briefParkMail, blockedItems,
  styleFor, standingText, projectReportLines, isYesReply, isNoReply, answerAllParked, park, MAX_LEVEL, cycleCap, PROJECT_CYCLES,
} from "./auto-supervisor.js";

const AUTO_ARG = /^\s*(status|stop|new|approve|deny|backups|revert|release|keep|cost|polish)?\b\s*(\S+)?\s*([\s\S]*)$/i;
// Project mode: provider-rejected turns in a row before the run stops and says so (it is never counted as failed work).
const PROVIDER_ERROR_MAX = 3;
// The provider's classifier declined the request (stop_reason "refusal"): its explanation text, as the SDK reports it.
const REFUSAL_TEXT = /Terms of Service restrictions|model refused to complete the request/i;
// Targets the bridge has no backup path for (ERP records: no generic Odoo read/write here), so the
// judges' code check does not demand a session backup of them.
const UNCOVERABLE = (t) => /^erp:/i.test(String(t || ""));
const STALE_MS = 30 * 86400_000;

// HIDDEN INSTRUCTIONS. Every supervisor instruction reaches the orchestrator as a user turn that starts
// with this header (`[auto · cycle N/40]`, or `[auto · polish R/MAX]` for a polish round of coding-auto-best);
// its first line carries the one-line status the human sees. The chat surfaces
// (server.js) never show the instruction itself: live frames of it are dropped, and a reloaded
// transcript shows only `autoDisplayLine()`. The full text stays in the model's context.
const AUTO_HEAD = /^\[auto \u00b7 (cycle|polish) (\d+)(?:\/(\d+))?\]\s*([^\n]*)/;
const msgText = (m) => (typeof m?.content === "string" ? m.content
  : (Array.isArray(m?.content) ? m.content : []).filter((p) => p?.type === "text").map((p) => p.text).join("\n"));
export const isAutoInstruction = (text) => AUTO_HEAD.test(String(text || ""));
/** "Auto (2/40): continuing - the list has no fix for 3 of the 8 issues yet." (polish: "Auto (polish 2/4): ...") */
export function autoDisplayLine(text) {
  const m = AUTO_HEAD.exec(String(text || ""));
  if (!m) return "";
  if (m[1] === "polish") return `Auto (polish ${m[2]}/${m[3] || POLISH.rounds.do}): ${m[4].trim() || "improving the result"}`;
  return `Auto (${m[2]}/${m[3] || CAPS.cycles}): ${m[4].trim() || "continuing"}`;
}
/** A session event about an auto instruction (user role): the surfaces do not display it. */
export const isAutoInstructionEvent = (event) =>
  /^message_(start|update|end)$/.test(String(event?.type || "")) && event?.message?.role === "user" && isAutoInstruction(msgText(event.message));
/** A session message that is an auto instruction (for transcripts). */
export const isAutoInstructionMessage = (m) => m?.role === "user" && isAutoInstruction(msgText(m));
export const autoMessageLine = (m) => autoDisplayLine(msgText(m));

export function makeAutoRunner({
  surface, ownerEmail = () => "", ticket = () => null,
  group, session, techSaid, ask,
  prompt, stopped, pendingHuman, resetBudget = () => {},
  compact = async () => ({ ok: false }), escalate = async () => null,
  persist = () => {}, restore = () => null,
  note = () => {}, email = null, logTime = null, kick = () => false,
  contextPct = () => null, log = () => {},
  // Mid-phase compaction threshold in % of the context window (the group's summarize threshold).
  compactPct = () => null,
  // The conversation's cost meter total (orchestrator + specialists + supervisor/judges). When
  // given, the $ cap is enforced on ITS delta, not only on what the loop itself saw.
  sessionCost = null,
  // The cost meter's total for helpers (delegated specialists: coder, researcher, summarizer...), for
  // /auto cost. Supervisor/judge calls are counted by the loop itself (what `ask` returns).
  helperCost = null,
  // Every human word that enters the state, a note or a mail goes through this first.
  redact = (t) => SECRETS.redact(String(t ?? "")),
  // SESSION BACKUPS (auto-backup.js makeBackupManager), or null when the surface has none.
  backups = null,
  // PROJECT MODE hooks. repair(): make the live conversation acceptable to the provider again (strip replayed
  // thinking blocks) after a provider-rejected turn. helpers(): "coder x5 (2 sent back)" for the final report.
  repair = async () => 0, helpers = () => "",
}) {
  let st = null;
  let restored = false;
  let msgIdx = 0;
  let humanIdx = 0;
  let running = false;
  // Per-turn hooks: the surface passes its turn's Stop test and follow-up prompt to afterTurn().
  let stoppedFn = stopped;
  let promptFn = prompt;
  // /auto stop while the loop runs: honoured after every await, and aborts the model call in flight.
  let stopRequested = false;
  let ctl = null;
  let signal = null;
  let escalated = false;
  // Spend accounting against the cost meter: spend = spendBase + (meter now - meterBase).
  let meterBase = 0;
  let spendBase = 0;
  let helperMeterBase = 0;
  let helperBase = 0;
  // Code denials for a missing backup, per item+target: twice, then the item parks as usual.
  const uncoveredSeen = new Map();
  // Consecutive cycles in which the orchestrator ran no tool and no human spoke (loop-fix 2026-12-08).
  let idleCycles = 0;
  // Project mode: provider-rejected turns in a row, and the last instruction sent (re-sent after such a turn).
  let providerErrors = 0;
  let lastInstruction = "";
  const project = () => isProjectGroup(group());

  const red = (t) => { try { return redact(String(t ?? "")); } catch { return String(t ?? ""); } };
  const meterNow = () => { try { return Number(sessionCost?.() || 0); } catch { return 0; } };
  const helperNow = () => { try { return Number(helperCost?.() || 0); } catch { return 0; } };
  const syncSpend = () => {
    if (st && sessionCost) st.spend_usd = spendBase + Math.max(0, meterNow() - meterBase);
    if (st && helperCost) st.helper_usd = helperBase + Math.max(0, helperNow() - helperMeterBase);
  };
  const costNow = () => `Cost so far for this run: ${costLine(st)}.`;
  const save = () => { if (st) { try { if (backups) st.backups = backups.entries(); persist(st); } catch (e) { log("auto_persist_error", String(e?.message || e).slice(0, 200)); } } };
  const load = () => {
    if (restored) return st;
    restored = true;
    try { const s = restore(); if (s) st = normaliseState(s); } catch { st = null; }
    return st;
  };
  const lastUserIndex = () => {
    const msgs = session()?.messages || [];
    for (let i = msgs.length - 1; i >= 0; i--) if (msgs[i]?.role === "user") return i;
    return 0;
  };
  const say = (t) => { try { note(red(t)); } catch { /* window gone */ } };
  // The instruction for the model: header + status line (displayed), then the full text + style rule (hidden).
  // A request that asks about cost gets this run's exact figures in every instruction (no log digging).
  // pol = { round, max } for a polish round (coding-auto-best): "[auto · polish 2/4]" / "Auto (polish 2/4): ...".
  const head = (pol) => (pol ? `polish ${pol.round}/${pol.max}` : `cycle ${st.cycle}/${cycleCap(st)}`);
  const orchestratorMsg = (t, line, pol = null) => {
    syncSpend();
    // Project mode: every instruction carries what the human said and what already failed, then the worker reminder.
    const standing = project() ? standingText(st) : "";
    return `[auto \u00b7 ${head(pol)}] ${String(line || "continuing").replace(/\s+/g, " ").slice(0, 160)}\n\n${t}${costAsked(st) ? `\n\n${costNow()}` : ""}${standing ? `\n\n${standing}` : ""}\n\n${styleFor(group())}`;
  };
  const showLine = (line, pol = null) => say(`Auto (${pol ? `polish ${pol.round}/${pol.max}` : `${st.cycle}/${cycleCap(st)}`}): ${String(line || "continuing").replace(/\s+/g, " ").slice(0, 160)}`);
  const restList = () => openItems(st).map((i) => `- ${i.id} ${i.text}`).join("\n");
  const halted = () => !!(stopRequested || stoppedFn());
  // Supervisor / judge calls carry the turn's abort signal; an aborted call is never retried.
  const askS = async (c) => {
    const sig = signal;
    if (sig?.aborted) throw Object.assign(new Error("stopped"), { fatal: true });
    try { return await ask({ ...c, signal: sig }); }
    catch (e) {
      if (sig?.aborted) throw Object.assign(e instanceof Error ? e : new Error(String(e)), { fatal: true });
      throw e;
    }
  };

  async function notifyPark(item, question, { quiet = false, parked = null, key = "" } = {}) {
    if (!quiet) say(`\u23F8\uFE0F Auto mode needs your decision: ${question}\nReply in words, or /auto approve \u00b7 /auto deny [reason].`);
    const to = String(st.owner_email || "");
    if (!email || !to || !markEmailed(st, key || `park:${item || question.slice(0, 60)}`)) return false;
    try {
      // The owner's mail is the briefest summary (briefParkMail); the chat message above is unchanged.
      const m = briefParkMail({
        question, item, request: st.request, ticketName: st.ticket?.name || "", redact,
        parkedCount: parked ? parked.length : 1, parked: parked || [], blockedCount: parked ? blockedItems(st).length : 0,
      });
      await email({ to, subject: red(m.subject), body: red(m.body) });
      return true;
    } catch (e) {
      log("auto_mail_error", String(e?.message || e).slice(0, 200));
      return false;
    }
  }

  /**
   * Everything left is parked or blocked (status waiting_human): ONE plain message - what needs the human and what
   * waits on it. The owner gets the parked item's mail once (markEmailed); nothing goes to the orchestrator.
   */
  async function waitHuman(d) {
    // Project mode: this is the ONE message of the run - what needs the human, then what was decided along the way.
    let report = [];
    if (project()) { try { report = projectReportLines(st, { helpers: helpers() }); } catch { report = []; } }
    say(`\u23F8\uFE0F Auto mode is waiting for you.\n${humanizeMarkers(d.message)}${report.length ? `\n${report.join("\n")}` : ""}`);
    const parked = parkedItems(st);
    const what = (it) => `${it.text}${it.parked_reason ? ` (${it.parked_reason})` : ""}`;
    if (parked.length > 1) await notifyPark(null, what(parked[0]), { quiet: true, parked: parked.map(what), key: `park:${parked.map((i) => i.id).join(",")}` });
    else for (const it of parked) await notifyPark(it.id, what(it), { quiet: true, parked: [what(it)] });
  }

  /** Done: a short human wrap-up (the supervisor's, at most 4 lines after a full answer), never the contract table. */
  async function finish(d, last = "") {
    syncSpend();
    const cost = costAsked(st);
    const t = tidyWrapup(d.message, { last, line: d.status_line || statusLine(d, st), fallback: statusLine({ action: "done" }, st), costAsked: cost });
    // After a polish run (coding-auto-best): the wrap-up plus both lists, at most 8 lines.
    const pl = polishWrapLines(st.polish);
    if (pl.length) t.wrap = [...t.wrap.split("\n").filter(Boolean).slice(0, cost ? 4 : 5), ...pl].join("\n");
    const dropped = st.items.filter((i) => i.status === "skipped" && /^not needed:/.test(i.parked_reason || "")).length;
    const parked = st.items.filter((i) => i.status === "skipped").length - dropped;
    // Project mode: the one report - decisions made, steps closed as not needed, what is left for a person, helpers.
    let report = [];
    if (project()) { try { report = projectReportLines(st, { helpers: helpers() }); } catch { report = []; } }
    say(`\u2705 Auto mode: the request is finished${t.line ? ` - ${t.line}` : ""}.` +
      (t.wrap ? `\n${t.wrap}` : "") + (parked ? `\n${parked} step(s) were skipped on your word.` : "") +
      (report.length ? `\n${report.join("\n")}` : "") + (cost ? `\nCost - ${costLine(st)}.` : ""));
    if (logTime && st.ticket?.name) {
      try { const r = await logTime(st); if (r) say(r); } catch (e) { log("auto_logtime_error", String(e?.message || e).slice(0, 200)); }
    }
  }

  /** Mid-phase compaction once the context passes the group's threshold. Returns a message prefix. */
  async function compactIfFull() {
    let pct = null, thr = null;
    try { pct = contextPct(); thr = compactPct(); } catch { return ""; }
    if (pct == null || !thr || Number(pct) < Number(thr)) return "";
    say(`\u{1F4CC} Auto mode: context at ${Math.round(pct)}% (threshold ${Math.round(thr)}%), summarising mid-phase.`);
    const r = await compact(COMPACT_INSTRUCTIONS);
    if (!r?.ok) return "";
    msgIdx = (session()?.messages || []).length;
    return `The conversation was compacted. The contract and progress:\n${contractText(st)}\n\nNext: `;
  }

  /** Prompt the orchestrator (compacting first when the context is full). False when halted. */
  async function work(text, line, pol = null) {
    const pre = await compactIfFull();
    if (halted()) return false;
    showLine(line, pol);
    lastInstruction = String(text || "");
    await promptFn(orchestratorMsg(pre + text, line, pol));
    return true;
  }

  /** Project mode: put the session on another orchestrator seat (state + live model). */
  async function seat(level, why) {
    const from = orchestratorRole(st.orchestrator_level);
    st.orchestrator_level = Math.max(0, Math.min(MAX_LEVEL, level));
    if (!Array.isArray(st.tier_log)) st.tier_log = [];
    st.tier_log = [...st.tier_log, { cycle: st.cycle, kind: st.orchestrator_level ? "escalate" : "step_down", from, to: orchestratorRole(st.orchestrator_level), why: String(why || "").slice(0, 200), at: new Date().toISOString() }].slice(-20);
    await escalate(st.orchestrator_level);
    escalated = st.orchestrator_level > 0;
  }

  /** One supervisor cycle. Returns "next" (go round again) or "exit". Saves nothing itself. */
  async function cycle() {
    if (halted()) {
      st.status = "stopped"; st.stop_reason = "user";
      if (!stopRequested) say("\u23F9\uFE0F Auto mode stopped (Stop pressed). Send a message to continue.");
      return "exit";
    }
    if (pendingHuman()) return "exit";           // it runs next and becomes an amendment
    if (st.status !== "running") return "exit";   // waiting, done
    resetBudget();
    const human = (techSaid || []).slice(humanIdx).map((t) => red(t?.text ?? t));
    humanIdx = (techSaid || []).length;
    const dg = digestFromMessages(session()?.messages || [], msgIdx, { human_since_last: human, context_pct: contextPct(), refusals: project() });
    msgIdx = dg.next;
    if (sessionCost) syncSpend(); else st.spend_usd += dg.cost;
    // PROJECT MODE: A PROVIDER-REJECTED TURN IS NOT WORK. The model never ran, so the Diety is not asked to judge it
    // (TICKET/65375: three rejected turns were read as failed work and the run stopped). Repair the conversation and
    // send the same instruction again; the second time on another seat; after PROVIDER_ERROR_MAX in a row, say so.
    if (project() && dg.provider_error && !human.length) {
      providerErrors++;
      log("auto_provider_error", `n=${providerErrors}`, String(dg.provider_error).slice(0, 160));
      // A CLASSIFIER REFUSAL is billed in full every time and another Claude seat gets the same answer (TICKET/65375:
      // three refusals, $0.59 each). One repaired retry, then stop and say so - never a third try, never a seat hop.
      const refused = REFUSAL_TEXT.test(String(dg.provider_error));
      if (providerErrors >= (refused ? 2 : PROVIDER_ERROR_MAX)) {
        const n = providerErrors;
        providerErrors = 0;
        st.status = "waiting";
        st.stop_reason = "provider";
        say(refused
          ? `\u270B Auto mode paused: the AI provider's safety filter declined this conversation ${n} times, and each refusal is billed. The work so far is intact. Tell the bridge owner; "/auto new" starts a clean run.`
          : `\u270B Auto mode paused: the AI provider rejected ${n} turns in a row (${String(dg.provider_error).slice(0, 200)}). The work so far is intact. Send any message to try again.`);
        return "exit";
      }
      try { await repair(); } catch (e) { log("auto_repair_error", String(e?.message || e).slice(0, 160)); }
      if (providerErrors === 2 && !refused) await seat(st.orchestrator_level < MAX_LEVEL ? st.orchestrator_level + 1 : 0, "provider rejected two turns in a row");
      if (halted()) return "next";
      const again = lastInstruction || `The contract and progress:\n${contractText(st)}`;
      await work(`Your last turn was cut off by a provider error (nothing you did). Pick up exactly where you stopped.\n${again}`, "retrying after a provider error");
      lastInstruction = again;   // not the retry wrapper: a second retry must not nest it
      return "next";
    }
    providerErrors = 0;
    let { decision: d } = await supervise({ ask: askS, group: group(), state: st, digest: dg.digest, backups: backups ? backups.summary() : null, ledger: backups ? backups.entries() : null });
    log("auto_decision", `cycle=${st.cycle}`, d.action, d.risk, d.item || "-", String(d.why || "").slice(0, 160));
    if (halted() || pendingHuman()) return "next";  // the checks at the top decide
    // NO-PROGRESS NET: three "continue"/"verify" cycles in a row with no tool call and no human word (the
    // orchestrator errors or only talks) - stop and ask instead of spinning (TICKET/65108 ran 10 such cycles).
    if (["continue", "verify"].includes(d.action) && !(dg.digest.tool_calls || []).length && !human.length) idleCycles++; else idleCycles = 0;
    if (idleCycles >= 3 && project() && st.kind === "do" && openItems(st).length) {
      // PROJECT MODE: three talk-only cycles are a stuck worker, not a question for the human. A stronger seat takes
      // over; at the top seat the step is set aside and the rest goes on.
      idleCycles = 0;
      if (st.orchestrator_level < MAX_LEVEL) {
        await seat(st.orchestrator_level + 1, "3 cycles without a tool call");
        if (halted()) return "next";
        await work(`The last 3 turns ran no tool. Do the work now, do not describe it: ${d.message || `continue with the next open item:\n${restList()}`}`, "handing over to a stronger model - no work was being done");
        return "next";
      }
      const stuck = openItems(st, st.phase)[0] || openItems(st)[0];
      park(st, stuck.id, "stuck: three turns in a row did no work on it, on the strongest model");
      await seat(0, "a stuck step was set aside");
      if (!openItems(st).length) { await waitHuman(waitForHuman(st, "the last open step is stuck", { project: true })); return "exit"; }
      if (halted()) return "next";
      await work(`One step is set aside. Do NOT work on it. Continue with the other open items:\n${restList()}`, "one step is stuck; it is set aside and the rest goes on");
      return "next";
    }
    if (idleCycles >= 3) {
      idleCycles = 0;
      st.status = "waiting";
      say("\u270B Auto mode stopped: the last 3 cycles made no progress (the working agent ran no tool). Tell me what to do, then say yes to carry on.");
      return "exit";
    }
    // STEP-DOWN (supervise() moved st.orchestrator_level one tier down): switch the session model to that seat.
    if (d.step_down) {
      log("auto_step_down", `cycle=${st.cycle}`, `${d.step_down.from} -> ${d.step_down.to}`, `step_downs=${st.step_downs}`);
      await escalate(st.orchestrator_level);
      escalated = st.orchestrator_level > 0;
      if (halted()) return "next";
    }
    // POLISH (coding-auto-best only): a done that passed every gate goes to the critic first.
    if (d.action === "done" && isPolishGroup(group()) && !(project() && st.kind !== "do")) {
      if (!st.polish) st.polish = newPolish(st.kind);
      d = (await polish({ ask: askS, group: group(), state: st, decision: d, reply: dg.digest.last_assistant, evidence: polishEvidence(st, dg.digest),
        backups: backups ? backups.entries() : null, human })).decision;
      log("auto_polish", `round=${st.polish.round}/${st.polish.max_rounds}`, d.action, d.risk, `overall=${st.polish.overall ?? "-"}`, String(st.polish.stopped || "").slice(0, 120));
      if (halted() || pendingHuman()) return "next";   // human first; an unsent round is taken back at the next done
    }

    let msg = d.message || (openItems(st).length ? `Continue with the next open item:\n${restList()}` : "Continue.");
    if (d.risk === "yellow" && ["continue", "verify", "phase_done", "escalate"].includes(d.action)) {
      const v = await judgeLadder({ ask: askS, group: group(), state: st, item: d.item, proposed_action: d.proposed_action || d.message, why: d.why,
        target: d.target, backups: backups ? backups.entries() : null, uncoverable: UNCOVERABLE });
      if (halted()) return "next";
      // No backup of the target yet: the code check denied it. Have the orchestrator take one and
      // come back to the same step (twice per item+target; after that it parks like any denial).
      if (v.verdict !== "approve" && v.uncovered !== undefined) {
        const k = `${d.item || "-"} ${v.uncovered}`;
        const n = (uncoveredSeen.get(k) || 0) + 1;
        uncoveredSeen.set(k, n);
        if (n <= 2) {
          say(`\u{1F4BE} Auto mode: ${v.reasons.join(" ")}`);
          await work(v.uncovered
            ? `Before this step (${d.proposed_action || d.message}) take a SESSION BACKUP of ${v.uncovered}: call session_backup with action "take" on that device (a preset, or kind "path" with every file the change touches). Do NOT make the change yet; report the backup id and stop.`
            : `Name the system this step changes (trmm:<hostname>) and take a SESSION BACKUP of it with session_backup before changing anything. Do NOT make the change yet; report the backup id and stop.`,
            "taking a backup first, so the next change can be undone");
          return "next";
        }
      }
      // A polish improvement the judges turn down: polishing ends, the request was already done.
      if (v.verdict !== "approve" && d.polish && st.polish) {
        say(`\u2696\uFE0F Auto mode judges (${d.proposed_action || "improvement"}): ${v.reasons.join(" | ")}`);
        st.polish.stopped = "a reviewer turned the improvement down";
        st.polish.pending = [];
        st.polish.suggestions = [...st.polish.suggestions, `${String(d.proposed_action || "").slice(0, 200)} - needs your yes`].slice(-8);
        st.status = "done";
        st.ended_at = st.ended_at || new Date().toISOString();
        await finish({ action: "done", message: st.polish.wrap, status_line: "" }, dg.digest.last_assistant);
        return "exit";
      }
      const out = applyVerdict(st, d.item, v, d.proposed_action || d.message);
      say(`\u2696\uFE0F Auto mode judges (${d.proposed_action || "proposed step"}): ${v.reasons.join(" | ")}`);
      if (v.verdict !== "approve") {
        if (out.parked && !openItems(st).length) {
          // Nothing the orchestrator can do without the human: one message, then wait.
          await waitHuman(waitForHuman(st, "judges denied; everything left waits on a human decision", { project: project() }));
          return "exit";
        }
        // Project mode: no message and no mail per step - the human hears once, at the end (waitHuman).
        if (!(project() && out.parked && openItems(st).length)) await notifyPark(d.item, `${d.proposed_action || d.message} (judges denied: ${v.reasons.join("; ").slice(0, 300)})`);
        if (!out.parked || !openItems(st).length) { st.status = "waiting"; return "exit"; }
        if (halted()) return "next";
        await work(`The proposed action was denied by the judges and is parked: ${d.proposed_action || d.message}. Do NOT do it. Continue with the other open items:\n${restList()}`,
          "a reviewer turned down one change; it waits for you, the rest goes on");
        return "next";
      }
      msg = `Judge approved (level ${v.level}${d.item ? `, for ${d.item} only` : ""}). Write the rollback note first, then: ${msg}`;
    }

    switch (d.action) {
      case "done":
        await finish(d, dg.digest.last_assistant);
        return "exit";
      case "release": {
        // A human signed off (supervise() refuses release without a human message).
        const said = human.filter(Boolean).slice(-1)[0] || "";
        say(backups ? backups.scheduleRelease(`sign-off: ${String(said).slice(0, 160)}`) : "Signed off. This chat keeps no session backups.");
        if (st.status === "done") await finish(d, dg.digest.last_assistant);
        return "exit";
      }
      case "ask_human":
        if (d.waiting_human) { await waitHuman(d); return "exit"; }
        // ONE question reaches the human, whatever the model wrote (loop-fix 2026-12-08).
        say(`\u270B Auto mode needs you: ${oneQuestion(humanizeMarkers(d.message || d.why))}`);
        return "exit";
      case "park": {
        // Project mode: a step set aside mid-run is not announced or mailed; the end message lists them all once.
        if (!(project() && openItems(st).length)) await notifyPark(d.item, d.message || d.proposed_action || d.why);
        if (!openItems(st).length) return "exit";
        if (halted()) return "next";
        await work(`${d.item || "That step"} is parked for a human decision. Do NOT do it. Continue with the other open items:\n${restList()}`,
          project() ? (/stuck/.test(String(d.status_line || "")) ? d.status_line : "one step is set aside for a person; carrying on with the rest") : d.status_line);
        return "next";
      }
      case "escalate":
        await escalate(st.orchestrator_level);
        escalated = st.orchestrator_level > 0;
        if (halted()) return "next";
        await work(msg, d.status_line);
        return "next";
      case "phase_done": {
        say(`\u{1F4CC} Auto mode: ${d.status_line || "that part is finished"} - summarising the conversation before the next part.`);
        await escalate(0);
        escalated = false;
        if (halted()) return "next";
        const r = await compact(COMPACT_INSTRUCTIONS);
        if (r?.ok) msgIdx = (session()?.messages || []).length;
        if (halted() || pendingHuman()) return "next";
        showLine(d.status_line);
        await promptFn(orchestratorMsg(`${r?.ok ? "The conversation was compacted. " : ""}The contract and progress:\n${contractText(st)}\n\nNext: ${msg}`, d.status_line));
        return "next";
      }
      default:   // continue, verify (a polish round carries d.polish: its own header and status line)
        if ((await work(msg, d.status_line, d.polish || null)) && d.polish && st.polish) st.polish.sent = true;
        return "next";
    }
  }

  /** The loop proper. Returns when the request is done, a human is needed, or it must yield. Saves once per cycle. */
  async function loop() {
    const started = Date.now();
    try {
      for (;;) {
        if ((await cycle()) === "exit") return;
        syncSpend();
        save();
      }
    } finally {
      st.busy_ms += Date.now() - started;
      // ASK GATE: after an ask_human / waiting_human the loop does not run again until the human gives an explicit yes
      // to the one stated question (afterTurn). Set when the loop leaves waiting; cleared when it resumes.
      if ((st.status === "waiting" || st.status === "waiting_human") && !project()) {
        st.ask_gate = { at: new Date().toISOString(), single: st.status === "waiting" || parkedItems(st).length <= 1 };
      }
      // Leaving the loop for good (stop, ask_human, done, waiting): back to the base orchestrator.
      if (st.status !== "running" && (escalated || st.orchestrator_level > 0)) {
        try { await escalate(0); } catch (e) { log("auto_escalate_error", String(e?.message || e).slice(0, 200)); }
        escalated = false;
        st.orchestrator_level = 0;
      }
      syncSpend();
      save();
    }
  }

  function backupStatus() {
    if (!backups) return "";
    const es = backups.entries();
    if (!es.length) return "";
    const n = (s) => es.filter((e) => e.status === s).length;
    const old = es.filter((e) => e.status === "kept" && Date.now() - Date.parse(e.created_at) > STALE_MS).length;
    return `\nSession backups: ${n("kept")} kept, ${n("restored")} restored, ${n("purged")} purged${old ? ` (${old} kept for more than 30 days)` : ""}${backups.releasePending ? " - release pending, /auto keep cancels" : ""}. /auto backups lists them.`;
  }

  return {
    get state() { return load(); },
    get active() { return isAutoGroup(group()); },
    /** True while the loop is inside afterTurn (the watchdog measures each model call, not the whole run). */
    get running() { return running; },

    /**
     * Call after the technician's prompt has settled, inside the same inTurn. `request` builds the
     * original request on the first turn (the surface decides: chat text, or ticket + tech words).
     * Returns false when this chat's group is not an auto group (the caller does its normal thing).
     */
    async afterTurn({ userText = "", request = (t) => t, context = "", stopped: s = null, prompt: p = null, signal: sig = null } = {}) {
      if (!isAutoGroup(group())) return false;
      if (running) return true;
      running = true;
      stoppedFn = s || stopped;
      promptFn = p || prompt;
      stopRequested = false;
      ctl = new AbortController();
      signal = sig ? AbortSignal.any([ctl.signal, sig]) : ctl.signal;
      const said = red(userText);
      let hold = false;
      idleCycles = 0;
      try {
        load();
        msgIdx = lastUserIndex();
        // The cost meter's view of this stretch: the human's own turn counts too.
        const turnCost = digestFromMessages(session()?.messages || [], msgIdx).cost;
        meterBase = meterNow() - turnCost;
        helperMeterBase = helperNow();
        // A finished request is history: the next human request gets a fresh contract. It is kept as
        // the PREVIOUS request, so a "try again" inherits its kind and its "do nothing".
        let previous = null;
        if (st && st.status === "done") { previous = { kind: st.kind, request: st.request, no_changes: st.no_changes }; st = null; }
        if (!st) {
          // PROJECT MODE: one chat is one project. What the technician said earlier in this chat is part of the
          // brief, so a short follow-up ("Bluecloud owns it") does not become a job of its own.
          const earlier = project() ? (techSaid || []).slice(0, -1).map((t) => red(t?.text ?? t)).map((t) => String(t || "").trim())
            .filter((t) => t && !/^\//.test(t)).slice(-10).map((t) => `- ${t.slice(0, 500)}`) : [];
          const brief = red(request(said)) + (earlier.length ? `\nEARLIER IN THIS CHAT THE TECHNICIAN SAID:\n${earlier.join("\n")}` : "");
          st = newState({ surface, owner_email: ownerEmail(), request: brief, ticket: ticket() });
          if (project()) st.cap_cycles = PROJECT_CYCLES;
          spendBase = 0;
          helperBase = 0;
          try {
            const c = await buildContract({ ask: askS, group: group(), request: st.request, context, previous });
            applyContract(st, c, { previous });
            if (isPolishGroup(group())) st.polish = newPolish(st.kind, c.quality_bar);
            // Project mode: the job comes first - at most 2 polish rounds, and none for a plan or an answer.
            if (st.polish && project()) st.polish.max_rounds = st.kind === "do" ? Math.min(st.polish.max_rounds, 2) : 0;
            st.supervisor_usd += c.cost || 0;
            if (!sessionCost) st.spend_usd += c.cost || 0;
          } catch (e) {
            st.supervisor_usd += Number(e?.cost || 0);
            if (!sessionCost) st.spend_usd += Number(e?.cost || 0);
            say(`Auto mode could not draft a contract (${String(e?.message || e).slice(0, 200)}). The Diety will work from the request alone.`);
          }
          humanIdx = (techSaid || []).length;
          syncSpend();
          const open = st.items.length;
          say(`\u{1F916} Auto mode is on. ${st.kind === "plan" ? "I read this as a request for a plan: you get a plain list of what I would do, and nothing is changed."
            : st.kind === "answer" ? "I read this as a question: you get a plain answer."
            : project() ? `Project mode: I will work this through to the end (${open} step${open === 1 ? "" : "s"}) without asking, and come back once - when it is finished or only a person can go on.`
            : `I will work this through to the end (${open} step${open === 1 ? "" : "s"}), checking each change.`} /auto status shows the details · /auto stop`);
        } else {
          spendBase = st.spend_usd;
          helperBase = st.helper_usd || 0;
          st.owner_email = ownerEmail() || st.owner_email;
          if (st.status === "running") delete st.ask_gate;
          if (project() && (st.status === "stopped" || st.status === "waiting" || st.status === "waiting_human")) {
            // PROJECT MODE: ANY reply restarts the run (v1.8 restarted only on a bare "yes" of 40 characters or fewer -
            // Resume and "...Yes, go" were ignored). A yes approves every waiting step, a no leaves them undone,
            // anything else is the human's answer and the Diety reads it.
            const waiting = parkedItems(st).length;
            if (waiting && isYesReply(said)) { answerAllParked(st); say(`\u25B6\uFE0F Auto mode: approved (${waiting} step${waiting === 1 ? "" : "s"}) - carrying on.`); }
            else if (waiting && isNoReply(said)) { answerAllParked(st, { deny: true, words: said }); say(`\u25B6\uFE0F Auto mode: left undone on your word (${waiting} step${waiting === 1 ? "" : "s"}) - finishing up.`); }
            amend(st, said);
            st.status = "running"; st.stop_reason = "";
            delete st.ask_gate;
          } else if (st.status === "stopped" || st.status === "waiting" || st.status === "waiting_human") {
            if (st.ask_gate && st.status !== "stopped" && !(st.ask_gate.single && isExplicitYes(said))) {
              // Not a plain yes to the one question: keep the words as an amendment, stay waiting, run no cycle.
              const keep = st.status;
              amend(st, said);
              st.status = keep; st.stop_reason = "";
              hold = true;
            } else { amend(st, said); delete st.ask_gate; }
          }
        }
        if (hold) {
          say("\u23F8\uFE0F Auto mode is waiting for your answer to the question above, so it has not started another cycle. Say a plain \"yes\" to approve it, or use /auto approve \u00b7 /auto deny [reason]. /auto status shows where things stand.");
          save();
          return true;
        }
        if (halted()) {
          if (stoppedFn()) { st.status = "stopped"; st.stop_reason = "user"; }
          save();
          return true;
        }
        await loop();
        return true;
      } finally {
        running = false;
        stopRequested = false;
        ctl = null;
        signal = null;
      }
    },

    /** /auto status|stop|approve <item>|deny <item> [reason]. Synchronous; returns the reply. */
    command(arg = "") {
      const m = AUTO_ARG.exec(String(arg || "")) || [];
      const sub = String(m[1] || "status").toLowerCase();
      const id = m[2] || "";
      const rest = String(m[3] || "").trim();
      if (!isAutoGroup(group())) return "Auto mode needs an agent group with a Diety (coding-auto). This chat's group has none.";
      load();
      if (sub === "new") {
        // /auto new: forget the current run; the next message starts a fresh one (nothing on any system is undone).
        if (running) return "Auto mode is working: /auto stop first, then /auto new.";
        const had = !!st;
        st = null;
        try { persist({ cleared: true, at: new Date().toISOString() }); } catch (e) { log("auto_persist_error", String(e?.message || e).slice(0, 200)); }
        return had ? "Auto mode: the previous run is closed. Your next message starts a new one." : "Auto mode: no run to close. Your next message starts one.";
      }
      if (sub === "status") return statusText(st) + backupStatus();
      if (sub === "cost") { if (!st) return "Auto mode: no run yet, nothing spent."; syncSpend(); return `Auto mode cost - ${costLine(st)}.`; }
      if (sub === "polish") {
        // /auto polish off|on|<max rounds> - for the current run (coding-auto-best only).
        if (!isPolishGroup(group())) return "Polish needs an auto group with a critic (for example coding-auto-v1.0). This chat's group has none.";
        if (!st) return "Auto mode: no run yet - send the request first, then /auto polish.";
        if (!st.polish) st.polish = newPolish(st.kind);
        const p = st.polish;
        const a = String(id || "").toLowerCase();
        if (a === "off") { p.on = false; save(); return "Polish is off for this run: at done the request finishes without the critic."; }
        if (a === "on" || /^\d+$/.test(a)) {
          if (/^\d+$/.test(a)) p.max_rounds = Math.max(0, Math.min(POLISH.maxRounds, Number(a)));
          p.on = true;
          if (p.stopped && !String(p.stopped).startsWith("regression")) p.stopped = "";
          save();
          return `Polish is on for this run: up to ${p.max_rounds} round${p.max_rounds === 1 ? "" : "s"} (${p.round} done).`;
        }
        return "Usage: /auto polish off | on | <max rounds>";
      }
      if (["backups", "revert", "release", "keep"].includes(sub)) {
        if (!backups) return "This chat keeps no session backups.";
        if (sub === "backups") return backups.listText();
        if (sub === "release") return backups.scheduleRelease("/auto release");
        if (sub === "keep") return backups.keep();
        // revert: a human command; never while the loop is changing things.
        if (running) return "Auto mode is working: /auto stop first, then /auto revert.";
        const arg = `${id} ${rest}`.trim();
        backups.revert(arg).then((r) => say(`\u21A9\uFE0F Auto mode revert${arg ? ` (${arg})` : ""}:\n${r}`))
          .catch((e) => say(`Auto mode revert failed: ${String(e?.message || e).slice(0, 300)}`));
        return `Reverting ${arg || "every target to its baseline"} (a checkpoint is taken first); the result follows as a note.`;
      }
      if (!st) return "Auto mode has no contract yet - send the request as a message to start.";
      if (sub === "stop") {
        st.status = "stopped"; st.stop_reason = "user";
        // Mid-cycle: the loop checks this after every await, and the model call in flight is aborted.
        if (running) { stopRequested = true; try { ctl?.abort(); } catch { /* already */ } }
        save();
        return "Auto mode stopped after the current step. Send a message to continue.";
      }
      const parked = st.items.filter((i) => i.status === "parked");
      let target = id;
      let reason = rest;   // redacted before it is stored (denyItem)
      // "/auto deny too risky" with one parked item: the words are the reason, not an item id.
      if (id && !st.items.some((i) => i.id === id) && parked.length === 1) { target = parked[0].id; reason = `${id} ${rest}`.trim(); }
      if (!id) target = parked.length === 1 ? parked[0].id : "";
      if (!target) return parked.length ? `Name the item: ${parked.map((i) => i.id).join(", ")}` : "Nothing is parked.";
      const r = sub === "approve" ? approveItem(st, target) : denyItem(st, target, red(reason) || "denied by the human");
      if (!r.ok) return `Auto mode: ${r.error}.`;
      save();
      const it = r.item;
      kick(sub === "approve"
        ? `(I approve ${it.id} via /auto approve.) Do it now: write the rollback note first, then perform it, then run its verify step (${it.verify || "state how"}) and quote the output.`
        : `(I deny ${it.id} via /auto deny${reason ? `: ${reason}` : ""}.) Do NOT do it. Continue with the other open items.`);
      return sub === "approve" ? `Approved ${it.id}; auto mode continues with it.` : `Denied ${it.id}; it is skipped and auto mode continues with the rest.`;
    },
  };
}
