// CODING-AUTO SUPERVISOR (contract: docs/AUTO.md).
//
// A group is "auto" when it has an enabled `diety` member (older name: `supervisor`, still accepted). Whenever its orchestrator stops
// or claims to be done, the SUPERVISOR compares that conclusion with the ORIGINAL REQUEST (plus
// the human's later amendments) and either sends the next instruction or stops for a human.
// Works on every surface (device chat, ticket chat, the relay for local pi); a ticket is an
// optional add-on, never a requirement.
//
// The model only PROPOSES. The rules that matter are enforced here, in code:
//   - `done` is accepted only when every item is done-with-evidence or skipped;
//   - an unreadable answer gets one retry, then becomes ask_human;
//   - caps (40 cycles - 120 in a project group - and $100 a day) stop the loop and ask the human;
//   - 2 failed verifies on one item, or the same tool error 3x, escalate the orchestrator;
//   - red never runs: it parks (or asks); yellow goes to the judge ladder.
//
// Model calls are INJECTED as `ask({ role, member, text, maxTokens }) -> { text, cost }`, so the
// same code runs behind the chat surfaces (runSpecialist, spend surface "auto") and the relay
// (streamSimple + cost meter, spend surface "auto"), and the tests run it on a mock.
import crypto from "node:crypto";
import { isAutoGroup, isPolishGroup, isProjectGroup, memberOf, orchestratorRole } from "./agent-groups.js";
import { covers as backupCovers } from "./auto-backup.js";
import { deletesLiveNetwork } from "./auto-guards.js";

/**
 * CAPS. `usd` is PER DAY and per run (owner, 2026-12-15: "remove the 8 hour window and instead just make a $100 per
 * day limit in case a process runs away"). There is no time limit, and the old $25-per-run limit is gone with it - a
 * daily limit that a per-run limit a quarter its size trips first would never be reached. The day is the calendar
 * day in DAY_TZ. A human message after a cap stop restarts the day's allowance (a person is there: not a runaway).
 */
export const CAPS = { cycles: 40, usd: 100 };
const DAY_TZ = process.env.PI_AUTO_DAY_TZ || "America/New_York";
/** "2026-12-15" in the owner's timezone. */
export function dayKey(at = Date.now()) {
  try { return new Intl.DateTimeFormat("en-CA", { timeZone: DAY_TZ, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(at)); }
  catch { return new Date(at).toISOString().slice(0, 10); }
}
/** Roll the run's day forward when the date changed; returns the day record { date, base } (base = spend at its start). */
function today(st, at = Date.now()) {
  const date = dayKey(at);
  if (!st.day || st.day.date !== date) {
    // The run's first day starts from zero; a later day starts from what was spent before it.
    const first = !st.day && dayKey(Date.parse(st.started_at || "") || at) === date;
    st.day = { date, base: first ? 0 : Math.max(0, Number(st.spend_usd) || 0) };
  }
  return st.day;
}
/** What this run has spent today (never negative). Read-only: does not roll the day. */
export function spentToday(st, at = Date.now()) {
  const total = Math.max(0, Number(st?.spend_usd) || 0);
  const d = st?.day;
  if (d && d.date === dayKey(at)) return Math.max(0, total - (Number(d.base) || 0));
  return !d && dayKey(Date.parse(st?.started_at || "") || at) === dayKey(at) ? total : 0;
}
const LAST_TEXT_MAX = 4000;
const ARGS_MAX = 160;
const ACTIONS = ["continue", "verify", "phase_done", "escalate", "park", "ask_human", "done", "release"];
const RISKS = ["green", "yellow", "red"];
const STATUSES = ["open", "done", "parked", "skipped", "blocked"];
/** A parked item and no progress for this many cycles in a row: the open rest waits for the human too (quiet-cycle net). */
export const QUIET_CYCLES = 2;
export const MAX_LEVEL = 2;
/**
 * PROJECT MODE bump triggers (coding-auto v1.9+): work cycles in a row in which no item finished, per orchestrator
 * level, before the next seat takes over (v1.8 needed 2 failed verifies or the same tool error 3x - on TICKET/65375
 * that took 17 cycles). `asks`: replies in a row that end with a question instead of a decision.
 */
export const PROJECT_BUMP = { stall: [3, 4], asks: 2, overrides: 2 };
/**
 * PROJECT MODE cycle cap. A project contract has many steps (TICKET/65375 rebuilt on v1.9: 15), and 40 cycles would
 * pause it half-way to ask "continue?". The money cap ($100 a day) is the real limit.
 */
export const PROJECT_CYCLES = 120;
/** The cycle cap of a run: the project cap once supervise() has marked the state, else CAPS.cycles. */
export const cycleCap = (st) => Math.max(CAPS.cycles, Number(st?.cap_cycles) || 0);
const LEDGER_MAX = { decisions: 40, needs: 20, failed: 12 };
/**
 * STEP-DOWN. The escalation ladder (orchestrator -> orchestrator-2 -> orchestrator-3) also goes back down: after
 * `clean` consecutive clean cycles on an escalated tier (the Diety said continue/verify, no failed verify, no tool
 * error) the run steps down one tier. At most `max` step-downs per run.
 */
export const STEP_DOWN = { clean: 5, max: 3 };
const KINDS = ["answer", "plan", "do"];
/** answer/plan: at most this many supervisor cycles (since the contract or the last human word), then done. */
export const ANSWER_CYCLES = 2;
const STATUS_MAX = 140;
/**
 * POLISH (coding-auto-best: an auto group with a `critic`). At done, the critic scores the result against the
 * contract's quality bar and may send 1-3 in-scope improvements. Rounds: answer/plan 1, do 4. Polish spend
 * (everything the run spends after the first critic call) is capped at min(share x the run's $ cap, usd).
 */
export const POLISH = { rounds: { answer: 1, plan: 1, do: 4 }, share: 0.4, usd: 10, overall: 9, minGain: 1, highValue: 7, flatRounds: 2, maxImprovements: 3, maxRounds: 10 };
export const polishCap = (capUsd = CAPS.usd) => Math.min(POLISH.share * capUsd, POLISH.usd);

// ------------------------------------------------------------------ prompts (built in)
// THE SHARED PROMPT TEXT. The local kit (pi-agent-BlueCloud-RMM, ref/autopilot.md) carries the same
// blocks byte for byte for its fallback brain; its tests/autopilot-prompts-sync.mjs diffs the two.
// Edit here, then copy the block into ref/autopilot.md (the sync script prints the diff).

/** Appended to every instruction the supervisor sends, and part of the policy. */
export const HUMAN_STYLE =
  `You are talking to a technician. Lead with the answer in plain English. Short sentences. No internal ids
(p1.i2), no raw SQL/JSON/commands unless asked, no 'KB hit' jargon - say what you found and what it means
for them. Explain WHY before HOW. If you used a source, name it in words (e.g. 'the Stauffer KB article').
Proof goes in the record, not the body: if evidence is needed, end with a short EVIDENCE: block (at most
5 plain lines). When you need a decision from the human, end with a heading WHAT I NEED FROM YOU: one
plain sentence and the choices.`;

/**
 * PROJECT MODE (coding-auto v1.9+): what every instruction to the working agent ends with. No "end with a question"
 * line - in v1.8 that sentence rode on every instruction and the worker ended 14 replies of one run with a question.
 */
export const WORKER_STYLE =
  `PROJECT MODE: do the work, do not ask. Where you would ask, pick the sensible default, do it and list it under
DECISIONS:. What only a person can do (a login you cannot get, spending, deleting data, a live system outside this
job, a customer contact, another client's systems) goes under NEEDS A PERSON: - then carry on with every other step.
A refused command or a failed test is yours to solve another way. Plain English, short sentences, no internal ids,
proof in a short EVIDENCE: block. Never end with a question. End with DONE: and NEXT:.`;

/** Added to the Diety's prompts in a project group: it referees, it does not need to know how. */
export const PROJECT_RULES =
  `PROJECT MODE (this group). The human wants the job finished without being asked. You are the REFEREE:
decide whether the orchestrator is doing what the ORIGINAL REQUEST asks, what it does next, and whether a
stronger orchestrator is needed. You do not need to know how the work is done.
- A question the orchestrator asked is YOURS to answer: put the sensible default in "message" and "continue".
  What the human already said (AMENDMENTS) is final - never ask for it again, never let the orchestrator ask.
- Never stop for a question while any item can still be worked. "ask_human" and "park" are only for: a login
  nobody can get by reference, spending money, deleting data, changing a live system that is not part of this
  job, contacting a customer, another client's systems. Park THAT item (name it in "item") and continue the rest.
- When a human message approves a parked step, update it to "open" and have it done: their words are the approval.
- An item that no longer applies (nothing left to do, replaced by another step): update it with status
  "skipped" and the reason as evidence. Never park it and never ask about it.
- A refused command, a tool error, a failed test or a provider error is never the human's problem: give a
  different approach in "message", or "escalate". "escalate" as soon as the same step has not moved in two
  cycles or the orchestrator keeps asking instead of deciding.
- A human message that is an instruction, a fact or an approval is not a question: act on it in the same step.
- Building in the job's own work folder, on the host the human named, is green: no judge, no question.
- The wrap-up at "done" says what was built, where it is, and what is left for a person - no question.`;

const PROJECT_CONTRACT =
  `PROJECT MODE: this chat is ONE project. On a ticket, the ticket text is the brief. The PREVIOUS REQUEST and what
the technician said earlier in this chat are part of it. A short follow-up (a fact, a choice, an approval, "go",
"it is all on the ticket") continues the project: build the "do" contract for the WHOLE job now, unless the human
clearly asks only for information or says to change nothing. Never add an item whose only purpose is to ask the
human something, and never an item for a decision you can make yourself: pick the default and build.
Order the items so everything that can be built and tested without a person comes first; anything that needs a
person (a console or an account only they can sign in to) is its own LAST item, depending on the rest. Going live on
what the request itself names (its address, its host) is part of the job, after the tests pass.`;

const PROJECT_CRITIC =
  `PROJECT MODE: an improvement is work the orchestrator can do by itself. Never ask for a question to the human, a
"what I need from you" section or a list of choices to be added to the reply; anything that needs a person is a suggestion.`;

export const POLICY =
  `AUTO POLICY (BlueCloud). You supervise an AI orchestrator working ONE request for a technician.
The request may come from a chat, a helpdesk ticket or a local terminal; a ticket is optional.

Authority, highest first:
1. The human's own words: the ORIGINAL REQUEST and every later AMENDMENT (newest wins on conflict).
2. Standing rules: KB first, client machines only through the RMM tools, credentials only by
   reference (never printed), no people added to tickets or mail, no billable ERP writes that the
   request does not cover.
3. This policy.

The test for every step: "does it hurt or change anything? If not, do it. If the human asked for it, do it."

Request kinds (the contract sets one):
- answer: a question, an explanation, a status.
- plan: "tell me what you would do", "make a list", "do nothing", "don't change anything".
  For answer and plan the work is ONE reply the human can read: a complete, plain-language answer
  or plan. Read-only lookups only where they are needed to be correct. No evidence quoting, no
  KB-per-item tables, no tool-call lists.
- do: the human wants something changed. Evidence is for the CHANGES and their checks, not for
  every sentence.

Risk colours:
- green: reads, inventory, KB/notebook reads, drafting, scratch/staging edits, tests, anything
  reversible with no client-visible effect, and anything the human explicitly asked for that is
  not red. Proceed.
- yellow: a reversible change on a live client or BlueCloud system with a known rollback (config
  edit with a backup, adding a DNS record, creating a rule/route, uploading a file, restarting a
  single non-critical service off-hours) that the human did not name. Needs a judge.
- red: deletes or anything irreversible or able to lose data; restarting/stopping production;
  credentials, MFA, consent grants; another client's systems; money, licences, carrier/number
  orders; ANYTHING sent to a customer (replies, mail) unless the human explicitly permitted it.
  Never run by the loop: it is parked and the human is asked.

Talking to the human (every instruction you send carries this):
{{style}}
- Never ask the orchestrator to quote every tool call, post a table of queries, or show SQL/code
  unless the human asked for it.
- Human questions come first: when a human message since the last cycle asks something (a question,
  what/why/explain), the next step is ONLY to answer it plainly, then say in one sentence what
  happens next. No other work in that turn.
- Never add work the human did not ask for. The human's amendments always win over the contract;
  "stop" or "do nothing" means no further changes, at once.

Rules for the orchestrator (put them in your instructions when relevant):
- Never claim an item done without running its verify step; keep the proof in the short EVIDENCE: block.
- Before a yellow change: write the rollback note first, and take a SESSION BACKUP of the target
  (the session_backup tool in the bridge, auto-backup take in local pi) - every change made in the
  session must be revertible.
- When a decision is needed, end the reply with WHAT I NEED FROM YOU: <one plain sentence + the choices> and stop.
- Cost questions: the exact figures for this run come with the instruction ("Cost so far for this run: ...",
  the same data as /auto cost). Use them; never dig through logs, usage records or session files for cost.
- Never print a credential value. Never reply to a customer without explicit permission.`;

const CONTRACT_PROMPT = `{{policy}}

Build the CONTRACT for this request. Reply with ONLY a JSON object, no prose, no code fence:
{"kind":"answer|plan|do",
 "phases":[{"id":"p1","title":"..."}],
 "items":[{"id":"p1.i1","phase":"p1","text":"what must be true when it is done","verify":"the command/check that proves it","depends_on":[]}],
 "why":"one sentence: how you read the request"}
First classify the request:
- "answer": a question, an explanation, a status.
- "plan": "tell me what you would do", "make a list", "do nothing", "don't change anything", "just tell me".
- "do": the human wants something changed or built.
For answer and plan the contract is ONE phase with ONE item:
{"id":"p1.i1","phase":"p1","text":"The human has a complete, plain-language answer (or plan)","verify":"the reply itself"}.
Nothing else: no evidence items, no KB-per-item checks, no "nothing was changed" item, no "stop" item.
For do: 1-5 phases; phase 1 is read-only discovery when anything is unknown. Item ids are
"<phase>.i<n>". Every item is a change or result the human asked for, with a concrete verify step.
depends_on: the ids of the items this one can only happen AFTER (a trial run after the deploy, a check that
nothing was deleted after the change); leave it empty when the item does not wait on another.
Do not invent facts or scope the human did not ask for.
RETRIES: when CONTEXT has a PREVIOUS REQUEST and this one asks to try again / redo / do it again, it is that
request again: keep its kind and its constraints ("do nothing" stays "no changes") unless the human now says otherwise.

REQUEST:
{{request}}
{{context}}`;

const SUPERVISE_PROMPT = `{{policy}}

You are the SUPERVISOR. The orchestrator just stopped. Compare where it is with the request and decide the next step.
Reply with ONLY a JSON object, no prose, no code fence:
{"action":"continue|verify|phase_done|escalate|park|ask_human|done|release",
 "risk":"green|yellow|red",
 "item":"the item id this step is about, or null",
 "target":"the system a yellow/red step changes: trmm:<hostname> | ssh:<alias> | local | erp:<model>:<id> (required for yellow)",
 "message":"instruction sent to the orchestrator as its next message (park/ask_human: the question for the human; done: the wrap-up for the human)",
 "status_line":"ONE plain-English line the human sees (max 140 chars, no item ids): what happens next and a reason they understand",
 "why":"short reason, cite the evidence",
 "updates":[{"id":"p1.i1","status":"done|open|parked","evidence":"short proof (required for done)"}],
 "proposed_action":"one line, required for yellow/red",
 "new_items":[{"id":"p2.i3","text":"...","verify":"...","depends_on":[]}]}
Actions: continue = next work step; verify = run a verify step (name the item); phase_done = every
item of the current phase has evidence; escalate = a stronger orchestrator is needed; park = put
an item aside for the human and continue the rest; ask_human = only a human can decide; done =
every item has evidence; release = a HUMAN message since the last cycle is an unambiguous sign-off
("everything works", "looks good, close it") - the session backups are then deleted after a grace
period; never release on the orchestrator's word. Decide from evidence in the digest, not from the orchestrator's confidence.
KIND answer or plan (see STATE): the only item is the reply itself. If the last assistant text
answers the request completely and plainly, decide "done" at once with
updates [{"id":"p1.i1","status":"done","evidence":"the reply itself"}]. If something is missing, ask
for exactly that in one short instruction. Never ask for sources, KB checks, tool-call logs or tables.
At most 2 cycles.
PLAIN REPLIES: if the reply the human will read is mostly item ids, tables of queries, SQL or code the
human did not ask for, send it back ONCE ("continue") with the instruction to rewrite it for the
technician in plain English - keep the content, drop the ids and the raw output.
HUMAN QUESTIONS FIRST: if a HUMAN MESSAGE since the last cycle asks something, the only action is
"continue" with the instruction to answer that question plainly, then say in one sentence what
happens next. Nothing else in that turn.
"message" to the orchestrator: short and concrete; it never asks to quote every tool call, post
tables of queries or show SQL/code unless the human asked. For park/ask_human it is ONE plain
sentence for the human plus the options. For done it is the wrap-up for the human, at most 4 short
lines: what you asked, the result, what needs you (with the exact decision needed). If the last
assistant text already gives the full answer or plan, do not repeat it. No ids, and no internals
(state file, usage records, budget settings, the supervisor, cycles) unless the human asked about cost.
Never add new_items the human did not ask for; for answer and plan never add any.
SESSION BACKUPS: a yellow step must name its "target" and that target must already have a backup in
the ledger below; if it has none, the step is "continue" with the instruction to take one first
(session backup of that target, the preset or paths the change touches).
A repeated stop with no progress means change approach or escalate, not "continue". Questions the
request or policy already answer: answer them yourself in "message". Human amendments outrank you.

STATE:
{{state}}

{{backups}}

DIGEST OF THE LAST STRETCH:
{{digest}}`;

const JUDGE_PROMPT = `{{policy}}

You are the JUDGE (level {{level}}). The supervisor wants the orchestrator to take a YELLOW action on a live system.
Approve only if it serves the request, is reversible with a stated rollback (a session backup of the
target is in the ledger), and is not red under the policy.
Reply with ONLY JSON: {"verdict":"approve|deny","reason":"short"}

REQUEST: {{request}}
ITEM: {{item}}
TARGET: {{target}}
{{backups}}
ACTION TO JUDGE: {{proposed_action}}
SUPERVISOR'S REASON: {{why}}`;

/** Added to the contract prompt in a polish group only (coding-auto's contract prompt is unchanged). */
export const QUALITY_BAR_PROMPT =
  `QUALITY BAR (this group polishes the result): also return "quality_bar": 3-5 plain criteria for what this
technician would call EXCELLENT for THIS request - for example: correct and verified; complete for what was
asked; safe and undoable; easy to read and use; nothing they will obviously ask for next. Same JSON object,
one more key: "quality_bar":["...","..."]. Criteria are about the request only, never new work.`;

const CRITIC_PROMPT = `{{policy}}

You are the CRITIC. The request has passed the normal done checks. Decide whether the result is the best
version of what the human asked for, WITHIN REASON, and if not, name the few improvements most worth doing.
Reply with ONLY a JSON object, no prose, no code fence:
{"verdict":"good_enough|improve",
 "scores":{"<each quality bar criterion>":1},
 "overall":1,
 "gain_expected":1,
 "improvements":[{"what":"...","why_it_matters":"...","verify":"how to check it worked","risk":"green|yellow","cost":"low|med|high","in_scope":true,"target":"yellow only: trmm:<hostname> | ssh:<alias> | local | erp:<model>:<id>"}],
 "suggestions":["a worthwhile idea NOT to be done now, ending with - out of scope, or - needs your yes"],
 "regressed":false,
 "status_line":"ONE plain-English line the human sees (max 140 chars, no item ids): what happens next and why",
 "instruction":"one short sentence for the orchestrator (the code builds the real instruction from improvements)"}
Scores, overall and gain_expected are whole numbers 1-10: score each criterion of the QUALITY BAR;
overall = the whole result for this technician; gain_expected = how much better the result gets if the
improvements are done.
Within reason (the code enforces this too):
- An improvement serves the stated request (in_scope true). Anything else - new work, another system or
  target the request did not name, anything red under the policy - is a suggestion, never an improvement.
- The human's amendments win. When CONSTRAINTS say NO CHANGES, improvements are about the wording and
  completeness of the ANSWER only - never a change to any system.
- At most 3 improvements, most valuable first. A small gain for the cost: leave it out.
- "good_enough" when the result is excellent for what was asked, or what is left is not worth the cost.
- regressed is true only when the evidence shows a check that passed before now fails.
- Plain English everywhere, no item ids.

QUALITY BAR:
{{bar}}

POLISH ROUNDS SO FAR: {{rounds}}   POLISH BUDGET LEFT: {{budget}}

REQUEST (and the human's amendments, newest wins):
{{request}}

CONSTRAINTS:
{{constraints}}

THE FINAL REPLY:
{{reply}}

EVIDENCE AND CHANGES:
{{evidence}}

{{backups}}`;

export const COMPACT_INSTRUCTIONS =
  "AUTO MODE COMPACTION. Keep verbatim: the ORIGINAL REQUEST and every amendment, the contract (kind, item ids, " +
  "verify steps), which items are done with their evidence, parked items and why, open questions to the human, " +
  "every change made with its rollback note, and the ids/hostnames/paths needed to continue. Drop raw tool " +
  "output, file dumps and exploration that led nowhere. Never include credential values.";

/** Every shared prompt block, by its name in the kit's ref/autopilot.md (the sync test reads this). */
export const PROMPTS = {
  style: HUMAN_STYLE, policy: POLICY, contract: CONTRACT_PROMPT, supervisor: SUPERVISE_PROMPT,
  judge: JUDGE_PROMPT, compact: COMPACT_INSTRUCTIONS, quality_bar: QUALITY_BAR_PROMPT, critic: CRITIC_PROMPT,
};

function fill(tpl, vars) {
  return tpl.replace(/\{\{(\w+)\}\}/g, (_, k) => (vars[k] ?? ""));
}

/** The group's supervisor `definition`, appended to every prompt as tuning. */
function tuning(group) {
  const def = String(memberOf(group, "diety")?.definition || "").trim();
  return def ? `\n\nGROUP TUNING (from the coding-auto group's supervisor definition):\n${def.slice(0, 4000)}` : "";
}

/** What an instruction to the working agent ends with: the project reminder in a project group, else the human style. */
export const styleFor = (group) => (isProjectGroup(group) ? WORKER_STYLE : HUMAN_STYLE);

const ASK_RULE = "- When a decision is needed, end the reply with WHAT I NEED FROM YOU: <one plain sentence + the choices> and stop.";
/** The policy text for a group. Project groups: the worker never ends with a question (the Diety answers it). */
export function policyFor(group) {
  if (!isProjectGroup(group)) return fill(POLICY, { style: HUMAN_STYLE });
  return fill(POLICY, { style: WORKER_STYLE })
    .replace("Talking to the human (every instruction you send carries this):", "What the orchestrator is told with every instruction (the bridge adds it - never repeat it in \"message\"):")
    .replace(ASK_RULE, "- The orchestrator never asks the human: it decides, lists the choice under DECISIONS:, and lists what only a person can do under NEEDS A PERSON:.");
}
const PROJECT_BLOCKS = { contract: PROJECT_CONTRACT, critic: PROJECT_CRITIC, supervise: PROJECT_RULES };
const projectBlock = (group, name) => (isProjectGroup(group) && PROJECT_BLOCKS[name] ? `\n\n${PROJECT_BLOCKS[name]}` : "");

export function promptFor(name, group, vars = {}) {
  const tpl = { contract: CONTRACT_PROMPT, supervise: SUPERVISE_PROMPT, judge: JUDGE_PROMPT, critic: CRITIC_PROMPT }[name];
  return fill(tpl, { policy: policyFor(group), ...vars }) + projectBlock(group, name) + tuning(group);
}

/** The contract prompt: coding-auto's as is; a polish group's gets the QUALITY BAR block (before the tuning). */
export function contractPromptFor(group, vars = {}) {
  if (!isPolishGroup(group)) return promptFor("contract", group, vars);
  return fill(CONTRACT_PROMPT, { policy: policyFor(group), ...vars }) + projectBlock(group, "contract") + "\n\n" + QUALITY_BAR_PROMPT + tuning(group);
}

// ------------------------------------------------------------------ JSON
export function parseJsonObject(text) {
  let t = String(text || "").trim().replace(/^```(?:json)?\s*/i, "").replace(/```\s*$/, "");
  const a = t.indexOf("{"), b = t.lastIndexOf("}");
  if (a < 0 || b <= a) throw new Error("no JSON object");
  t = t.slice(a, b + 1);
  const j = JSON.parse(t);
  if (!j || typeof j !== "object" || Array.isArray(j)) throw new Error("not a JSON object");
  return j;
}

/** One model call with ONE retry on unreadable JSON. Returns { json, cost } or throws. */
async function askJson(ask, { role, member, text, maxTokens = 4000 }) {
  let cost = 0;
  const once = async (t) => {
    const r = await ask({ role, member, text: t, maxTokens });
    cost += Number(r?.cost || 0);
    return parseJsonObject(r?.text);
  };
  try { return { json: await once(text), cost }; }
  catch (e1) {
    if (e1?.fatal) throw e1;
    try { return { json: await once(`${text}\n\nYour previous answer was not valid JSON. Reply with ONLY the JSON object.`), cost }; }
    catch (e2) { e2.cost = cost; throw e2; }
  }
}

// ------------------------------------------------------------------ state
const clip = (s, n) => String(s ?? "").slice(0, n);
const now = () => Date.now();

export function newState({ surface = "pi-chat", owner_email = "", request = "", ticket = null, id = null } = {}) {
  return {
    v: 1, id: id || crypto.randomUUID(), surface, owner_email: String(owner_email || ""),
    request: clip(request, 20000), amendments: [], items: [], phases: [], phase: "", kind: "do", no_changes: false,
    cycle: 0, spend_usd: 0, supervisor_usd: 0, helper_usd: 0, orchestrator_level: 0, status: "running",
    started_at: new Date().toISOString(), busy_ms: 0,
    ...(ticket ? { ticket: { name: String(ticket.name || ""), may_reply: !!ticket.may_reply } } : {}),
    emailed: [],
    // Bookkeeping the code rules need (not in the model's view of the contract).
    last_verify_item: null, error_counts: {}, cap_base: null, stop_reason: "",
    quiet_cycles: 0, rewrite_sent: false,
    // A retry ("try again") of the previous request: its kind and "no changes" carry over.
    inherited: null,
  };
}

/** Accept a state from a client (relay) or a session entry: fill missing fields, drop junk. */
export function normaliseState(s) {
  if (!s || typeof s !== "object" || typeof s.request !== "string") throw new Error("state.request is required");
  const base = newState({ surface: s.surface, owner_email: s.owner_email, request: s.request, ticket: s.ticket, id: s.id });
  const out = { ...base, ...s };
  out.items = (Array.isArray(s.items) ? s.items : []).filter((i) => i && i.id).map(normItem);
  out.amendments = (Array.isArray(s.amendments) ? s.amendments : []).filter((a) => a && a.text).map((a) => ({ ts: a.ts || new Date().toISOString(), text: clip(a.text, 4000) }));
  out.emailed = Array.isArray(s.emailed) ? s.emailed.map(String) : [];
  out.phases = Array.isArray(s.phases) ? s.phases : [];
  out.cycle = Math.max(0, Number(s.cycle) || 0);
  out.spend_usd = Math.max(0, Number(s.spend_usd) || 0);
  out.orchestrator_level = Math.min(MAX_LEVEL, Math.max(0, Number(s.orchestrator_level) || 0));
  // Step-down bookkeeping (only present once a run has escalated).
  if (s.clean_cycles != null) out.clean_cycles = Math.max(0, Number(s.clean_cycles) || 0);
  if (s.step_downs != null) out.step_downs = Math.min(STEP_DOWN.max, Math.max(0, Number(s.step_downs) || 0));
  if (s.tier_log != null) out.tier_log = (Array.isArray(s.tier_log) ? s.tier_log : []).filter((t) => t && typeof t === "object").slice(-20)
    .map((t) => ({ cycle: Number(t.cycle) || 0, kind: t.kind === "step_down" ? "step_down" : "escalate", from: clip(t.from, 20), to: clip(t.to, 20), why: clip(t.why, 200), at: clip(t.at, 40) }));
  out.error_counts = s.error_counts && typeof s.error_counts === "object" ? s.error_counts : {};
  out.kind = KINDS.includes(s.kind) ? s.kind : "do";
  out.no_changes = !!s.no_changes;
  out.quiet_cycles = Math.max(0, Number(s.quiet_cycles) || 0);
  out.rewrite_sent = !!s.rewrite_sent;
  if (s.idle_cycles != null) out.idle_cycles = Math.max(0, Number(s.idle_cycles) || 0);
  if (s.park_told != null) out.park_told = (Array.isArray(s.park_told) ? s.park_told : []).map((x) => clip(x, 40)).slice(-40);
  out.supervisor_usd = Math.max(0, Number(s.supervisor_usd) || 0);
  out.helper_usd = Math.max(0, Number(s.helper_usd) || 0);
  if (s.polish && typeof s.polish === "object") out.polish = normPolish(s.polish, out.kind); else delete out.polish;
  out.inherited = s.inherited && KINDS.includes(s.inherited.kind) ? { kind: s.inherited.kind, request: clip(s.inherited.request, 2000), no_changes: !!s.inherited.no_changes } : null;
  // Project-mode bookkeeping (only present once used, so older runs keep their state shape).
  for (const k of ["decisions", "needs", "failed"]) {
    if (s[k] != null) out[k] = (Array.isArray(s[k]) ? s[k] : []).map((x) => clip(x, 300)).filter(Boolean).slice(-LEDGER_MAX[k]);
  }
  for (const k of ["stall_cycles", "ask_cycles", "ask_overrides", "stuck_count"]) if (s[k] != null) out[k] = Math.max(0, Number(s[k]) || 0);
  if (s.day && typeof s.day === "object" && /^\d{4}-\d{2}-\d{2}$/.test(String(s.day.date || ""))) out.day = { date: String(s.day.date), base: Math.max(0, Number(s.day.base) || 0) };
  else delete out.day;
  return out;
}

function normItem(i) {
  return {
    id: clip(i.id, 40), text: clip(i.text || i.what || "", 600), verify: clip(i.verify || "", 600),
    phase: clip(i.phase || String(i.id).split(".")[0] || "", 20),
    status: STATUSES.includes(i.status) ? i.status : "open",
    evidence: clip(i.evidence || "", 1200), parked_reason: clip(i.parked_reason || "", 600),
    approved_patterns: Array.isArray(i.approved_patterns) ? i.approved_patterns.map((p) => clip(p, 300)) : [],
    failed_verifies: Number(i.failed_verifies) || 0,
    // Only present when used, so a run without dependencies keeps its old state shape.
    ...(deps(i).length ? { depends_on: deps(i) } : {}),
    ...(i.status === "blocked" ? { blocked_on: clip(i.blocked_on || "", 40), blocked_by: i.blocked_by === "quiet" ? "quiet" : "dep" } : {}),
  };
}

/** An item's depends_on (ids, also a single string or "a, b"), bounded; never itself. */
function deps(i) {
  const raw = Array.isArray(i?.depends_on) ? i.depends_on : typeof i?.depends_on === "string" ? i.depends_on.split(/[\s,]+/) : [];
  return [...new Set(raw.map((x) => clip(String(x ?? "").trim(), 40)).filter((x) => x && x !== String(i?.id || "")))].slice(0, 10);
}

const finished = (i) => (i.status === "done" && String(i.evidence || "").trim()) || i.status === "skipped";
export const openItems = (st, phase) => st.items.filter((i) => i.status === "open" && (!phase || i.phase === phase));
const itemById = (st, id) => (id ? st.items.find((i) => i.id === id) : null);
export const parkedItems = (st) => st.items.filter((i) => i.status === "parked");
export const blockedItems = (st) => st.items.filter((i) => i.status === "blocked");

// ------------------------------------------------------------------ parked -> blocked (dependants wait for the human)
/** The item `it` waits on through depends_on (transitively): a parked one first, else a skipped (declined) one, else null. */
function waitRoot(st, it) {
  const seen = new Set([it.id]);
  let skipped = null;
  const walk = (x) => {
    for (const id of x.depends_on || []) {
      if (seen.has(id)) continue;
      seen.add(id);
      const d = itemById(st, id);
      if (!d || d.status === "done") continue;
      if (d.status === "parked") return d;
      if (d.status === "skipped") { skipped = skipped || d; continue; }
      const r = walk(d);
      if (r) return r;
    }
    return null;
  };
  return walk(it) || skipped;
}

const unblock = (it) => { it.status = "open"; delete it.blocked_on; delete it.blocked_by; };

/**
 * Every open item that depends (directly or not) on a parked item is `blocked`: it is not work the orchestrator can
 * do, it waits on the human's decision. When the parked item is approved the dependants open again; when it is
 * declined they are skipped (they could only happen after it). Quiet-net blocks hold while their item is parked.
 */
export function refreshBlocked(st) {
  for (const it of st.items) {
    if (it.status !== "open" && it.status !== "blocked") continue;
    const root = waitRoot(st, it);
    if (root?.status === "parked") { it.status = "blocked"; it.blocked_on = root.id; it.blocked_by = "dep"; continue; }
    if (root?.status === "skipped") {
      unblock(it);
      it.status = "skipped";
      it.parked_reason = clip(`not done: it could only happen after "${clip(root.text, 160)}", which you declined`, 600);
      continue;
    }
    if (it.status === "blocked" && !(it.blocked_by === "quiet" && itemById(st, it.blocked_on)?.status === "parked")) unblock(it);
  }
  return st;
}

/** The end state's one message: what needs the human, and what waits on it. Plain words (ids only in the commands). */
export function waitingText(st, { project = false } = {}) {
  const parked = parkedItems(st), blocked = blockedItems(st);
  if (project) {
    // ONE message, one answer: yes covers every line, no skips them, anything else is read as the answer.
    const lines = ["Everything I can do without you is finished. What is left needs you:"];
    for (const i of parked) lines.push(`- ${clip(i.text, 200)}${i.parked_reason ? ` (${clip(i.parked_reason, 200)})` : ""}`);
    if (blocked.length) lines.push(`Waiting on that: ${blocked.map((i) => clip(i.text, 80)).join("; ")}`);
    lines.push(parked.length === 1 ? "Reply yes to go ahead, no to leave it, or tell me what you want instead."
      : "Reply yes to go ahead with all of them, no to leave them, or tell me which ones and how.");
    return lines.join("\n");
  }
  const lines = [parked.length === 1 ? "Everything I can do without you is done. This needs your decision:" : "Everything I can do without you is done. These need your decision:"];
  for (const i of parked) lines.push(`- ${clip(i.text, 200)}${i.parked_reason ? ` (${clip(i.parked_reason, 200)})` : ""}`);
  if (blocked.length) {
    lines.push("Waiting on that decision (they can only happen after it):");
    for (const i of blocked) lines.push(`- ${clip(i.text, 200)}`);
  }
  lines.push(parked.length === 1 ? "Reply in words, or /auto approve · /auto deny [reason]. Nothing more happens until you do." : "Reply in words and say which one you mean. Nothing more happens until you do.");
  return lines.join("\n");
}

/** Everything left is parked or blocked: stop for the human (status waiting_human), with ONE message. */
export function waitForHuman(st, why = "everything left waits on a human decision", { project = false } = {}) {
  st.status = "waiting_human";
  st.stop_reason = "";
  return {
    action: "ask_human", risk: "red", item: parkedItems(st)[0]?.id || null, message: waitingText(st, { project }), why: clip(why, 600),
    updates: [], proposed_action: "", new_items: [], target: "", waiting_human: true,
    status_line: blockedItems(st).length ? "waiting on your decision - the rest can only happen after it" : "waiting on your decision",
  };
}

// ------------------------------------------------------------------ the owner's "needs you" mail (short, human)
// ONE pure helper for every "needs you" email (auto-loop notifyPark and the relay's /auto/park). Plain text, the body
// is hard-capped at 900 chars, never cut mid-word (an ellipsis marks a cut), the item id appears only in the reply line.
const MAIL_CAP = 900;
const CHOICE_RE = /^\s*(?:[-*]\s+|\d{1,2}\)\s*|[a-z]\)\s*)\S/i;
const oneLine = (s) => String(s ?? "").replace(/\s+/g, " ").trim();
/** Cut `s` to at most `n` chars at a word end, with an ellipsis (counted in n). */
export function cutWords(s, n) {
  const t = oneLine(s);
  if (t.length <= n) return t;
  let cut = t.slice(0, Math.max(0, n - 1));
  if (!/\s/.test(t[n - 1] || " ") && /\s/.test(cut)) cut = cut.replace(/\s+\S*$/, "");
  return `${cut.replace(/[\s,;:.\-\u2013\u2014(]+$/, "")}\u2026`;
}
/**
 * { subject, body } of the brief "needs you" mail. `parkedCount` > 1 (or a `parked` list longer than 1) gives the
 * several-things form: up to 3 bullets of `parked` texts, "+N more in the chat", and blocked steps as ONE line.
 * `redact` runs on every input BEFORE cutting, so a secret is never cut in half and left behind.
 */
export function briefParkMail({ question = "", item = "", request = "", ticketName = "", parkedCount = 1, parked = [], blockedCount = 0, redact = (x) => x } = {}) {
  const red = (x) => { try { return String(redact(String(x ?? ""))); } catch { return String(x ?? ""); } };
  const qLines = red(question).split(/\r?\n/);
  const ask = oneLine(qLines.filter((l) => !CHOICE_RE.test(l)).join(" ")) || oneLine(red(question));
  const choices = qLines.filter((l) => CHOICE_RE.test(l)).map(oneLine).filter(Boolean).slice(0, 4).map((l) => cutWords(l, 100));
  const list = (Array.isArray(parked) ? parked : []).map((x) => oneLine(red(x))).filter(Boolean);
  const n = Math.max(1, Number(parkedCount) || 0, list.length);
  const about = cutWords(red(ticketName) || red(request), 140);
  const reply = n === 1 ? "Reply to this email or in the chat. Or in the chat: /auto approve \u00b7 /auto deny [reason]" : "Reply to this email or in the chat and say which one you mean.";
  const tail = "Ask me if you want the details.";
  const subject = `[auto] Needs you: ${n > 1 ? `${n} decisions` : cutWords(ask, 70)}`;
  let head = [], extra = [];
  if (n > 1) {
    const bullets = (list.length ? list : [ask]).slice(0, 3).map((x) => `- ${cutWords(x, 108)}`);
    head = [`Needs your decision on ${n} things:`, ...bullets];
    if (n > bullets.length) extra.push(`+${n - bullets.length} more in the chat`);
    if (blockedCount > 0) extra.push(blockedCount === 1 ? "1 more step waits on this." : `${blockedCount} more steps wait on this.`);
  } else head = [cutWords(ask, 300), ...choices];
  const build = () => [...head, ...extra, about ? `About: ${about}` : "", reply, tail].filter(Boolean).join("\n");
  let body = build();
  // over the cap: drop choices (down to 2), then shorten the first line, then the About line; last resort a word cut
  if (body.length > MAIL_CAP && n === 1) {
    while (body.length > MAIL_CAP && head.length > 3) { head.pop(); body = build(); }
    if (body.length > MAIL_CAP) { head[0] = cutWords(head[0], Math.max(60, head[0].length - (body.length - MAIL_CAP) - 1)); body = build(); }
  }
  if (body.length > MAIL_CAP) body = cutWords(body.replace(/\n/g, "\u0001"), MAIL_CAP).replace(/\u0001/g, "\n");
  return { subject, body };
}

function advancePhase(st) {
  const order = st.phases.length ? st.phases.map((p) => p.id) : [...new Set(st.items.map((i) => i.phase))];
  const next = order.find((p) => st.items.some((i) => i.phase === p && i.status === "open"));
  if (next) st.phase = next;
}

// ------------------------------------------------------------------ talking to the human
// The human's own words decide the kind when they are explicit: "do nothing" / "just tell me what you
// would do" is a plan whatever the model read into it.
const PLAN_RE = /\b(do (absolutely )?nothing|don'?t (change|touch|do|fix) (anything|a thing)|do not (change|touch|do|fix) anything|change nothing|no changes|just tell me|tell me what you('d| would)|what (would|should) you do|(make|create|give me|write) (me )?a list|list (of )?(everything|what) you would|read[- ]only)\b/i;
const QUESTION_RE = /\?|\b(what|why|explain|how come|how does|how do)\b/i;
const ANSWER_START = /^\s*(what|why|how|who|when|where|which|is|are|was|were|can|could|does|do|did|explain|status)\b/i;
const STOP_RE = /\b(do (absolutely )?nothing|don'?t (change|touch|do) anything|do not (change|touch|do) anything|change nothing|no (more |further )?changes|stop (changing|working|everything|now|it)|hold off|stand down)\b/i;

/** "plan" | "answer" | null (the model decides) from the human's words alone. */
export function classifyRequest(text) {
  const t = String(text || "");
  if (PLAN_RE.test(t)) return "plan";
  if (ANSWER_START.test(t) || /\?\s*$/.test(t.trim())) return "answer";
  return null;
}
export const isHumanQuestion = (t) => QUESTION_RE.test(String(t || ""));
export const saysStop = (t) => STOP_RE.test(String(t || ""));

// DECISION MARKER. The model ends a reply that needs the human with "WHAT I NEED FROM YOU: ..." (the
// old machine marker "PROPOSED ACTION: ..." is still read, and is never shown as such to the human).
const DECISION_RE = /^[ \t>#*_-]*(?:WHAT I NEED FROM YOU|PROPOSED ACTION)[*_]*\s*:[*_]*[ \t]*(.*)$/im;
/** The decision a reply asks of the human (either marker), else "". */
export function decisionAsk(text) {
  const t = String(text || "");
  const m = DECISION_RE.exec(t);
  if (!m) return "";
  const own = m[1].trim();
  if (own) return clip(own, 600);
  const after = t.slice(m.index + m[0].length).split("\n").map((l) => l.trim()).filter(Boolean)[0] || "";
  return clip(after, 600);
}
/** Text auto mode shows the human: the old marker becomes the human heading. */
export const humanizeMarkers = (text) => String(text ?? "").replace(/\bPROPOSED ACTION\b(\s*:)?/g, (_, c) => `WHAT I NEED FROM YOU${c ? ":" : ""}`);

// RETRIES. "try again" / "redo" / "again" repeats the previous request: same kind, same "do nothing",
// unless the human now says to go ahead.
const RETRY_RE = /\b(try (it |that |this )?again|retry|re-?do|do (it|that|this) (all )?again|run (it|that|this) again|one more time|once more)\b|^\s*again\b/i;
const GO_RE = /\b(go ahead|make the changes?|apply (it|them|the (fix|fixes|changes?))|implement (it|them|the)|fix (it|them|everything)( now)?|you('re| are) (now )?free|set you free|proceed with|do it (now|for real)|change (it|them))\b/i;
export const isRetry = (t) => RETRY_RE.test(String(t || ""));
/**
 * The kind a retry inherits from the previous auto request ({kind?, request, no_changes?} from the last
 * persisted state), or null. A previous state without a kind (older run) is classified from its words.
 */
export function inheritFrom(previous, text) {
  if (!previous || !isRetry(text) || GO_RE.test(String(text || ""))) return null;
  const prevReq = String(previous.request || "");
  const kind = KINDS.includes(previous.kind) && !(previous.kind === "do" && classifyRequest(prevReq) === "plan") ? previous.kind : (classifyRequest(prevReq) || "do");
  if (kind === "do") return null;
  return { kind, request: clip(prevReq, 2000), no_changes: kind === "plan" || !!previous.no_changes };
}
/** The CONTEXT block that tells the contract call about the previous request. */
export function previousContext(previous) {
  if (!previous?.request) return "";
  const k = KINDS.includes(previous.kind) ? previous.kind : classifyRequest(previous.request) || "unknown";
  return `PREVIOUS REQUEST IN THIS CHAT (kind ${k}${previous.no_changes || k === "plan" ? ", no changes" : ""}):\n${clip(previous.request, 3000)}`;
}

// COST. The run's own figures (never the session's history from logs).
const COST_RE = /\b(cost|costs|costing|spend|spent|spending|price|pricing|money|bill|billing|dollars?|budget)\b/i;
export const costAsked = (st) => COST_RE.test([st?.request, ...(st?.amendments || []).map((a) => a.text)].join(" "));
/** "this run: working agent $x, helpers $y, supervisor+judge $z, total $t ($d today, limit $100 a day), N cycles, M minutes" */
export function costLine(st, at = now()) {
  const total = Math.max(0, Number(st?.spend_usd) || 0);
  const sup = Math.min(total, Math.max(0, Number(st?.supervisor_usd) || 0));
  const help = Math.min(total - sup, Math.max(0, Number(st?.helper_usd) || 0));
  const agent = Math.max(0, total - sup - help);
  const end = Date.parse(st?.ended_at || "") || at;
  const min = Math.max(0, Math.round((end - (Date.parse(st?.started_at || "") || end)) / 60000));
  const n = Number(st?.cycle) || 0;
  if (st?.polish) {
    // Polish groups: the critic's calls (inside supervisor_usd) and the polish spend are listed on their own.
    const critic = Math.min(sup, Math.max(0, Number(st.polish.critic_usd) || 0));
    const pol = st.polish.usd_base == null ? 0 : Math.max(0, total - Number(st.polish.usd_base));
    return `this run: working agent $${agent.toFixed(2)}, helpers $${help.toFixed(2)}, Diety+judge $${(sup - critic).toFixed(2)}, critic $${critic.toFixed(2)}, total $${total.toFixed(2)} ($${spentToday(st, at).toFixed(2)} today, limit $${CAPS.usd} a day) (polish $${pol.toFixed(2)} of $${polishCap().toFixed(2)}), ${n} cycle${n === 1 ? "" : "s"}, ${min} minute${min === 1 ? "" : "s"}`;
  }
  return `this run: working agent $${agent.toFixed(2)}, helpers $${help.toFixed(2)}, Diety+judge $${sup.toFixed(2)}, total $${total.toFixed(2)} ($${spentToday(st, at).toFixed(2)} today, limit $${CAPS.usd} a day), ${n} cycle${n === 1 ? "" : "s"}, ${min} minute${min === 1 ? "" : "s"}`;
}

// WRAP-UP. When the last reply already holds the full answer, the wrap-up is at most 4 short lines
// (what was asked, the result, what needs the human) and never repeats the plan; internals are dropped
// unless the human asked about cost; the done line never repeats the wrap-up's first line.
const INTERNALS_RE = /\b(state file|usage (record|log|entr)\w*|session (log|file|entr)\w*|budget setting|\$\d+ (budget|limit|cap)|supervisor|diety|judge|cycle cap|cycles?\b \d|autopilot|contract item|\.jsonl?)\b/i;
export const WRAP_LINES = 4;
export function tidyWrapup(wrap, { last = "", line = "", fallback = "", costAsked: cost = false } = {}) {
  const n = (x) => String(x || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const lastN = n(last);
  let lines = humanizeMarkers(wrap).split("\n").map((l) => l.trim()).filter(Boolean);
  if (!cost) lines = lines.filter((l) => !INTERNALS_RE.test(l));
  if (lastN.length >= 300) {
    lines = lines.filter((l) => !/^(#|\||[-*\u2022]\s|\d+[.)]\s|```)/.test(l))
      .filter((l) => { const x = n(l); return !(x.length >= 25 && lastN.includes(x)); })
      .slice(0, WRAP_LINES).map((l) => (l.length > 220 ? l.slice(0, 219).trimEnd() + "\u2026" : l));
    const ask = decisionAsk(last);
    if (ask && lines.length < WRAP_LINES && !lines.some((l) => /\b(need|decide|choose|pick|your call|approve|tell me)\b/i.test(l))) lines.push(`What I need from you: ${clip(ask, 200)}`);
  }
  const dup = (a) => { const x = n(a), y = n(lines[0]); return !!x && !!y && (x === y || x.includes(y) || y.includes(x)); };
  const out = humanizeMarkers(!dup(line) ? line : !dup(fallback) ? fallback : "");
  return { wrap: lines.join("\n"), line: out };
}

const ID_RE = /\b[pP]\d+\.i\d+\b/g;
/** Mostly ids, query tables, SQL or code: not a reply a technician reads. */
export function looksMachiny(text) {
  const lines = String(text || "").split("\n").map((l) => l.trim()).filter(Boolean);
  if (!lines.length) return false;
  let fence = false, bad = 0;
  for (const l of lines) {
    if (l.startsWith("```")) { fence = !fence; bad++; continue; }
    if (fence || l.startsWith("|") || /^\s*(select|insert|update|delete|with)\s.+\b(from|into|set|where)\b/i.test(l) ||
      (l.match(ID_RE) || []).length >= 1 || /\bKB hit\b/i.test(l)) bad++;
  }
  return bad / lines.length >= 0.4;
}
/** Did the human ask for the raw stuff (SQL, tables, code, tool calls)? Then it is not jargon. */
const askedForRaw = (st) => /\b(sql|quer(y|ies)|table|code|json|commands?|tool calls?|raw|evidence|log)\b/i.test([st.request, ...st.amendments.map((a) => a.text)].join(" "));

/** The status line the human sees: the model's (ids stripped, clipped), else one derived from the action. */
export function statusLine(d, st = null) {
  const own = String(d?.status_line || "").replace(ID_RE, "").replace(/\s+/g, " ").replace(/\(\s+/g, "(").replace(/\s+([).,;:])/g, "$1")
    .replace(/\(\)/g, "").replace(/\s{2,}/g, " ").trim();
  if (own) return own.length > STATUS_MAX ? own.slice(0, STATUS_MAX - 1).trimEnd() + "\u2026" : own;
  const done = st?.kind === "plan" ? "finished - you have the plan, nothing was changed" : st?.kind === "answer" ? "finished - you have the answer" : "finished";
  return {
    continue: "continuing with the next step", verify: "checking that the last step really worked",
    phase_done: "that part is finished, moving on to the next part", escalate: "handing over to a stronger model - this one is stuck",
    park: "one step needs your decision; carrying on with the rest", ask_human: "waiting for your decision",
    done, release: "you signed off; the session backups will be deleted",
  }[d?.action] || "continuing";
}

export function applyContract(st, c, { previous = null } = {}) {
  const phases = (Array.isArray(c?.phases) ? c.phases : []).filter((p) => p && p.id).map((p) => ({ id: clip(p.id, 20), title: clip(p.title || "", 200) }));
  let items = Array.isArray(c?.items) ? c.items : [];
  // Also accept the nested shape {phases:[{id, items:[...]}]}.
  if (!items.length) for (const p of c?.phases || []) for (const i of p?.items || []) items.push({ ...i, phase: p.id });
  st.phases = phases;
  st.items = items.filter((i) => i && i.id && (i.text || i.what)).map(normItem);
  st.phase = phases[0]?.id || st.items[0]?.phase || "";
  // KIND: the human's explicit "do nothing / tell me" wins; else the model's; else a question is an answer.
  const said = classifyRequest(st.request);
  let k = said === "plan" ? "plan" : KINDS.includes(c?.kind) ? c.kind : (said || (KINDS.includes(st.kind) ? st.kind : "do"));
  // A retry ("try again") of a plan/answer is that plan/answer again, with its "no changes".
  const inh = inheritFrom(previous, st.request);
  if (inh) { k = inh.kind; st.inherited = inh; if (inh.no_changes) st.no_changes = true; }
  st.kind = k;
  if (k !== "do") {
    // answer / plan: ONE item, the reply itself. No evidence items, no KB tables, no stop items.
    const what = k === "plan" ? "plan" : "answer";
    st.phases = [{ id: "p1", title: `The ${what}` }];
    st.items = [normItem({ id: "p1.i1", phase: "p1", text: `The human has a complete, plain-language ${what}`, verify: "the reply itself" })];
    st.phase = "p1";
  }
  if (k === "plan") st.no_changes = true;
  return st;
}

/** A human message after the start: it outranks the contract. A finished or waiting loop resumes. */
export function amend(st, text) {
  const t = String(text || "").trim();
  if (!t) return st;
  const last = st.amendments[st.amendments.length - 1];
  if (!last || last.text !== clip(t, 4000)) st.amendments.push({ ts: new Date().toISOString(), text: clip(t, 4000) });
  if (saysStop(t)) st.no_changes = true;   // "do nothing" amends the contract at once
  st.quiet_cycles = 0;
  delete st.idle_cycles;
  // The quiet-cycle net only guessed that the rest waits on the human: a human message lets it be tried again.
  for (const it of st.items) if (it.status === "blocked" && it.blocked_by === "quiet") unblock(it);
  if (st.status === "waiting" || st.status === "stopped" || st.status === "waiting_human") {
    // A human speaking is permission to go on; after a cap it also restarts the cap window.
    if (st.stop_reason === "cap") {
      st.cap_base = { cycle: st.cycle, spend: st.spend_usd, at: now() };
      st.day = { date: dayKey(), base: Math.max(0, Number(st.spend_usd) || 0) };
    }
    st.status = "running";
    st.stop_reason = "";
  }
  return st;
}

export function park(st, itemId, reason) {
  const it = itemById(st, itemId);
  if (it && it.status !== "done" && it.status !== "skipped") { it.status = "parked"; it.parked_reason = clip(reason || "parked", 600); }
  refreshBlocked(st);
  if (!openItems(st).length && st.status === "running") st.status = it ? "waiting_human" : "waiting";
  return it;
}

/** /auto approve <item>: the human unlocks a parked item; the action it was parked for is approved. */
export function approveItem(st, itemId, by = "human") {
  const it = itemById(st, itemId);
  if (!it) return { ok: false, error: `no item "${itemId}"` };
  if (it.status !== "parked") return { ok: false, error: `${it.id} is ${it.status}, not parked` };
  it.status = "open";
  it.approved_patterns.push(`human:${by}:${it.parked_reason || it.text}`.slice(0, 300));
  it.parked_reason = "";
  it.failed_verifies = 0;
  if (Array.isArray(st.park_told)) st.park_told = st.park_told.filter((x) => x !== it.id);
  refreshBlocked(st);
  st.phase = it.phase || st.phase;
  if (st.status !== "done") { st.status = "running"; st.stop_reason = ""; }
  return { ok: true, item: it };
}

/** /auto deny <item> [reason]: the item is skipped (skipped counts as finished for `done`). */
export function denyItem(st, itemId, reason = "denied by the human") {
  const it = itemById(st, itemId);
  if (!it) return { ok: false, error: `no item "${itemId}"` };
  if (it.status === "done") return { ok: false, error: `${it.id} is already done` };
  if (it.status === "blocked") { delete it.blocked_on; delete it.blocked_by; }
  it.status = "skipped";
  it.parked_reason = clip(reason, 600);
  refreshBlocked(st);
  if (st.status !== "done") { st.status = "running"; st.stop_reason = ""; }
  return { ok: true, item: it };
}

/** Email bookkeeping: true the first time for this key, false after. */
export function markEmailed(st, key) {
  const k = String(key || "");
  if (st.emailed.includes(k)) return false;
  st.emailed.push(k);
  return true;
}

/** One line per tier change in state (escalations and step-downs), newest last, at most 20. */
function logTier(st, kind, from, to, why) {
  if (!Array.isArray(st.tier_log)) st.tier_log = [];
  st.tier_log.push({ cycle: st.cycle, kind, from, to, why: clip(why, 200), at: new Date().toISOString() });
  st.tier_log = st.tier_log.slice(-20);
}

export function statusText(st) {
  if (!st) return "Auto mode: no contract yet - the next message starts one.";
  const n = (s) => st.items.filter((i) => i.status === s).length;
  const lines = [
    `Auto mode: ${st.status}${st.stop_reason ? ` (${st.stop_reason})` : ""} · phase ${st.phase || "-"} · cycle ${st.cycle}/${cycleCap(st)} · ~$${st.spend_usd.toFixed(2)} ($${spentToday(st).toFixed(2)} of $${CAPS.usd} today) · orchestrator level ${st.orchestrator_level}`,
    `Items: ${n("done")} done, ${n("open")} open, ${n("parked")} parked, ${n("skipped")} skipped${n("blocked") ? `, ${n("blocked")} waiting on a decision` : ""}`,
    ...st.items.map((i) => `  ${(i.status === "blocked" ? "waiting" : i.status).padEnd(7)} ${i.id.padEnd(8)} ${clip(i.text, 100)}${i.parked_reason && i.status === "parked" ? ` — parked: ${clip(i.parked_reason, 120)}` : ""}${i.status === "blocked" ? ` — ${blockedWords(st, i)}` : ""}`),
  ];
  const parked = parkedItems(st);
  if (parked.length) {
    lines.push("Needs your decision:", ...parked.map((i) => `  - ${clip(i.text, 120)}${i.parked_reason ? ` (${clip(i.parked_reason, 120)})` : ""}`));
    const blocked = blockedItems(st);
    if (blocked.length) lines.push("Waiting on that decision:", ...blocked.map((i) => `  - ${clip(i.text, 120)} — ${blockedWords(st, i)}`));
  }
  if (st.items.some((i) => i.status === "parked")) lines.push(parked.length === 1 ? "Answer in words, or /auto approve · /auto deny [reason]." : "Answer in words and say which one you mean.");
  if (st.polish) lines.push(...polishStatusLines(st.polish));
  if (Array.isArray(st.tier_log) && st.tier_log.length) {
    lines.push(`Orchestrator tier: ${orchestratorRole(st.orchestrator_level)} · step-downs ${Number(st.step_downs) || 0}/${STEP_DOWN.max} · clean cycles ${Number(st.clean_cycles) || 0}/${STEP_DOWN.clean}`,
      ...st.tier_log.slice(-6).map((t) => `  cycle ${t.cycle}: ${t.kind === "step_down" ? "stepped down" : "escalated"} ${t.from} -> ${t.to}${t.why ? ` (${clip(t.why, 100)})` : ""}`));
  }
  return lines.join("\n");
}

/** "waiting on your decision about <the parked item>" */
const blockedWords = (st, i) => `waiting on your decision about "${clip(itemById(st, i.blocked_on)?.text || "a parked step", 100)}"`;

// ------------------------------------------------------------------ project mode: ledgers, replies, the report
const HEADING_RE = /^[ \t>#*_-]*(DECISIONS|NEEDS A PERSON|DONE|NEXT|EVIDENCE|WHAT I NEED FROM YOU|PROPOSED ACTION)[*_]*\s*:?[*_]*[ \t]*(.*)$/i;
/** The lines under a heading ("DECISIONS:", "NEEDS A PERSON:") of a reply, bullets stripped. */
export function sectionLines(text, heading) {
  const out = [];
  let on = false;
  for (const raw of String(text || "").split("\n")) {
    const m = HEADING_RE.exec(raw);
    if (m) {
      on = m[1].toUpperCase() === heading.toUpperCase();
      if (on && m[2].trim()) out.push(m[2].trim());
      continue;
    }
    if (!on) continue;
    const l = raw.replace(/^[ \t]*(?:[-*\u2022]|\d{1,2}[.)])[ \t]+/, "").trim();
    if (l) out.push(l);
  }
  return out.filter((l) => !/^(none|n\/a|nothing|-)\.?$/i.test(l)).map((l) => clip(l, 300));
}
const addUnique = (list, items, max) => {
  const have = new Set(list.map(norm));
  for (const x of items) { const k = norm(x); if (k && !have.has(k)) { have.add(k); list.push(clip(x, 300)); } }
  return list.slice(-max);
};
/** Does the reply end by asking the human (the decision marker, or a last line that is a question)? */
export function endsWithQuestion(text) {
  const t = String(text || "").trim();
  if (!t) return false;
  if (decisionAsk(t)) return true;
  const last = t.split("\n").map((l) => l.trim()).filter(Boolean).slice(-1)[0] || "";
  return /\?\s*[*_)]*$/.test(last);
}
/** Project mode: fold a cycle's reply and tool failures into the run's ledgers (decisions, needs a person, failed). */
export function noteLedgers(st, digest = {}) {
  const reply = digest.last_assistant || "";
  const dec = sectionLines(reply, "DECISIONS");
  if (dec.length) st.decisions = addUnique(st.decisions || [], dec, LEDGER_MAX.decisions);
  const needs = sectionLines(reply, "NEEDS A PERSON");
  if (needs.length) st.needs = addUnique(st.needs || [], needs, LEDGER_MAX.needs);
  const failed = (digest.tool_calls || []).filter((c) => c?.error).map((c) => `${c.name} ${clip(c.args160, 80)} -> ${clip(c.error, 140)}`);
  if (failed.length) st.failed = addUnique(st.failed || [], failed, LEDGER_MAX.failed);
  return st;
}

const YES_STRONG = /^(yes|yep|yeah|yup|approved?|go ahead|do it|proceed|please do)\b/i;
const YES_WEAK = /^(ok|okay|sure|go|continue|carry on)\b/i;          // only as a reply of its own ("ok", "go", "ok go")
const NO_LINE = /^(no|nope|skip (it|them|that)|leave (it|them)|deny|denied)\b/i;
const HEDGE = /\b(but|except|not|only|instead|unless|until|after|before|first)\b/i;
const lastLine = (t) => String(t || "").split("\n").map((l) => l.trim()).filter(Boolean).slice(-1)[0] || "";
const words = (l) => l.split(/\s+/).filter(Boolean).length;
/** Project mode: a reply whose last line is a short yes ("Yes, go") - it approves every waiting step. */
export const isYesReply = (t) => { const l = lastLine(t); return l.length <= 80 && !HEDGE.test(l) && (YES_STRONG.test(l) || (YES_WEAK.test(l) && words(l) <= 3)); };
/** Project mode: a reply whose last line is a short no ("no, leave it") - every waiting step is left undone. */
export const isNoReply = (t) => { const l = lastLine(t); return l.length <= 30 && NO_LINE.test(l) && !/\b(but|except|only|instead|unless|until)\b/i.test(l); };
/** Approve (or, with deny=true, skip) every parked step at once. Returns how many. */
export function answerAllParked(st, { deny = false, words = "" } = {}) {
  const ids = parkedItems(st).map((i) => i.id);
  for (const id of ids) { if (deny) denyItem(st, id, clip(words, 300) || "left undone on the human's word"); else approveItem(st, id, "reply"); }
  return ids.length;
}

/** The standing block every project instruction carries: what the human said, and what already failed. */
export function standingText(st) {
  const lines = [];
  const said = (st.amendments || []).slice(-8).map((a) => `- ${clip(a.text, 300)}`);
  if (said.length) lines.push(`THE HUMAN SAID (final - never ask for any of this again):\n${said.join("\n")}`);
  const failed = (st.failed || []).slice(-6).map((x) => `- ${clip(x, 200)}`);
  if (failed.length) lines.push(`TRIED AND FAILED (use another way):\n${failed.join("\n")}`);
  return lines.join("\n");
}

/** Project mode: the lines the final message adds - decisions made, steps set aside, what a person must do, helpers. */
export function projectReportLines(st, { helpers = "" } = {}) {
  const lines = [];
  const cut = (list, n) => list.slice(0, n).map((x) => `- ${clip(x, 160)}`).concat(list.length > n ? [`- +${list.length - n} more (/auto status)`] : []);
  if (st.decisions?.length) lines.push("Decisions I made for you (say so if any is wrong):", ...cut(st.decisions, 8));
  const dropped = st.items.filter((i) => i.status === "skipped" && /^not needed:/.test(i.parked_reason || "")).map((i) => `${i.text} (${i.parked_reason})`);
  if (dropped.length) lines.push("Closed as not needed:", ...cut(dropped, 4));
  if (st.needs?.length) lines.push("Left for a person:", ...cut(st.needs, 6));
  if (helpers) lines.push(`Helpers used: ${helpers}`);
  return lines;
}

/** The contract as text, for the orchestrator (start, and after every compaction). */
export function contractText(st) {
  // A project brief carries the ticket's own text (server.js loadTicketBrief): it is kept whole, not cut at 6000.
  const lines = [`ORIGINAL REQUEST:\n${clip(st.request, /TICKET TEXT \(the specification/.test(st.request) ? 14000 : 6000)}`];
  if (st.amendments.length) lines.push(`AMENDMENTS (newest wins):\n${st.amendments.map((a) => `- ${clip(a.text, 1500)}`).join("\n")}`);
  if (st.ticket?.name) lines.push(`TICKET: ${st.ticket.name} (customer reply ${st.ticket.may_reply ? "permitted" : "NOT permitted - draft only"})`);
  lines.push(`KIND: ${st.kind || "do"}${st.kind === "plan" ? " - reply with a plain-language plan; change nothing" : st.kind === "answer" ? " - reply with a plain-language answer" : ""}`);
  if (st.inherited) lines.push(`RETRY OF THE EARLIER REQUEST (kind ${st.inherited.kind}${st.inherited.no_changes ? ", no changes" : ""}): ${clip(st.inherited.request, 1500)}`);
  if (st.no_changes) lines.push("NO CHANGES: the human said to change nothing - read-only from here on, until the human says otherwise.");
  if (costAsked(st)) lines.push("COST: the exact figures for this run come with each instruction (\"Cost so far for this run: ...\", the same as /auto cost). Use them; never dig through logs or session files for cost.");
  // Project mode: what was decided, what a person must do, and what already failed - re-sent after every summary,
  // so a compaction never makes the worker ask again or retry a dead end (TICKET/65375: 8 summaries in 25 minutes).
  if (st.decisions?.length) lines.push(`DECISIONS ALREADY MADE (keep them; do not ask about them):\n${st.decisions.map((x) => `- ${clip(x, 240)}`).join("\n")}`);
  if (st.failed?.length) lines.push(`TRIED AND FAILED (do not repeat these; use another way):\n${st.failed.map((x) => `- ${clip(x, 240)}`).join("\n")}`);
  if (st.needs?.length) lines.push(`NEEDS A PERSON (reported at the end; do not stop for them):\n${st.needs.map((x) => `- ${clip(x, 240)}`).join("\n")}`);
  lines.push(`CURRENT PHASE: ${st.phase || "-"}`);
  for (const p of st.phases.length ? st.phases : [{ id: "", title: "" }]) {
    if (p.id) lines.push(`${p.id} ${p.title}`);
    for (const i of st.items.filter((x) => !p.id || x.phase === p.id)) {
      const mark = { done: "[x]", parked: "[parked]", skipped: "[skipped]", blocked: "[waiting]" }[i.status] || "[ ]";
      lines.push(`  ${mark} ${i.id} ${i.text} — verify: ${i.verify}` +
        (i.status === "blocked" ? ` — not now: ${blockedWords(st, i)} (${i.blocked_on})` : "") +
        (i.evidence ? ` — evidence: ${clip(i.evidence, 200)}` : "") +
        (i.parked_reason && i.status !== "open" ? ` — ${i.status === "skipped" ? "skipped" : "parked"}: ${clip(i.parked_reason, 160)}` : ""));
    }
  }
  return lines.join("\n");
}

/** What the supervisor sees of the state: the contract, never tool output. */
function stateView(st) {
  const elapsed = Math.round((now() - Date.parse(st.started_at || new Date().toISOString())) / 60000);
  return `CYCLE ${st.cycle + 1}/${cycleCap(st)}   SPEND ~$${st.spend_usd.toFixed(2)} ($${spentToday(st).toFixed(2)} of $${CAPS.usd} today)   ELAPSED ${elapsed} min   ORCHESTRATOR LEVEL ${st.orchestrator_level}\n` + contractText(st);
}

// ------------------------------------------------------------------ digest
function partsText(content) {
  if (typeof content === "string") return content;
  return (Array.isArray(content) ? content : []).filter((p) => p?.type === "text").map((p) => p.text).join("\n").trim();
}

/** Digest of session messages from index `from` (contract shape), plus the money they cost. */
const REFUSAL_RE = /^\s*(NOT EXECUTED|BLOCKED|REFUSED|NOT PERMITTED|NOT STARTED)\b/;
export function digestFromMessages(messages, from = 0, { human_since_last = [], context_pct = null, refusals = false } = {}) {
  const msgs = (messages || []).slice(Math.max(0, from));
  const calls = [];
  const byId = new Map();
  let last = "";
  let cost = 0;
  for (const m of msgs) {
    if (m?.role === "assistant") {
      cost += Number(m.usage?.cost?.total || 0);
      const t = partsText(m.content);
      if (t) last = t;
      for (const p of Array.isArray(m.content) ? m.content : []) {
        if (p?.type !== "toolCall") continue;
        const c = { name: String(p.name || "tool"), args160: clip(JSON.stringify(p.arguments || {}), ARGS_MAX), error: "" };
        calls.push(c);
        if (p.id) byId.set(p.id, c);
      }
    } else if (m?.role === "toolResult" && m.isError) {
      const c = byId.get(m.toolCallId);
      const err = clip(partsText(m.content), 160) || "error";
      if (c) c.error = err; else calls.push({ name: String(m.toolName || "tool"), args160: "", error: err });
    } else if (refusals && m?.role === "toolResult") {
      // Project mode: a command the bridge did not run ("NOT EXECUTED...", "BLOCKED...") is a failed step, not a
      // success - it counts towards "same error 3x" and goes on the tried-and-failed list.
      const t = partsText(m.content);
      if (REFUSAL_RE.test(t)) { const c = byId.get(m.toolCallId); if (c) { c.error = clip(t.replace(/\s+/g, " "), 160); c.refused = true; } }
    }
  }
  // A turn the provider rejected (no text, no tool call, an error stop): the caller must not judge it as work.
  const lastA = [...msgs].reverse().find((m) => m?.role === "assistant");
  const providerError = lastA && lastA.stopReason === "error" && !partsText(lastA.content) && !(Array.isArray(lastA.content) && lastA.content.some((p) => p?.type === "toolCall"))
    ? clip(lastA.errorMessage || "provider error", 300) : "";
  return {
    digest: { last_assistant: clip(last.slice(-LAST_TEXT_MAX), LAST_TEXT_MAX), tool_calls: calls.slice(-60), human_since_last: human_since_last.map((h) => clip(h, 1500)), context_pct },
    cost, next: (messages || []).length, provider_error: providerError, turns: msgs.filter((m) => m?.role === "assistant").length,
  };
}

function digestText(d) {
  const calls = (d?.tool_calls || []).map((c) => `${c.name} ${c.args160 || ""}${c.error ? `  [ERROR: ${clip(c.error, 120)}]` : ""}`);
  return [
    (d?.human_since_last || []).length ? `HUMAN MESSAGES SINCE LAST CYCLE (outrank you):\n${d.human_since_last.map((h) => `- ${clip(h, 1500)}`).join("\n")}` : "",
    d?.context_pct != null ? `CONTEXT USED: ${Math.round(Number(d.context_pct))}%` : "",
    `TOOL CALLS SINCE LAST CYCLE (${calls.length}):\n${calls.join("\n") || "(none)"}`,
    `LAST ASSISTANT TEXT:\n${clip(d?.last_assistant || "", LAST_TEXT_MAX) || "(none)"}`,
  ].filter(Boolean).join("\n\n");
}

// ------------------------------------------------------------------ contract
export async function buildContract({ ask, group, request, context = "", previous = null }) {
  const sup = memberOf(group, "diety");
  if (!sup) throw new Error("this group has no Diety (supervisor) seat");
  const ctx = [context ? clip(typeof context === "string" ? context : JSON.stringify(context), 12000) : "", previousContext(previous)].filter(Boolean).join("\n\n");
  const { json, cost } = await askJson(ask, {
    role: "diety", member: sup, maxTokens: 6000,
    text: contractPromptFor(group, { request: clip(request, 12000), context: ctx ? `\nCONTEXT:\n${ctx}` : "" }),
  });
  const st = applyContract(newState({ request }), json, { previous });
  if (!st.items.length) throw Object.assign(new Error("the Diety returned no usable contract"), { cost });
  const bar = isPolishGroup(group) ? normBar(json.quality_bar) : null;
  return { kind: st.kind, items: st.items, phases: st.phases, why: clip(json.why || "", 600), cost, ...(st.inherited ? { inherited: st.inherited } : {}), ...(bar ? { quality_bar: bar } : {}) };
}

// ------------------------------------------------------------------ supervise
function capHit(st) {
  const b = st.cap_base || { cycle: 0, spend: 0, at: Date.parse(st.started_at || "") || now() };
  if (st.cycle - b.cycle >= cycleCap(st)) return `cycle cap ${cycleCap(st)} reached`;
  // Money: per day, no time limit (see CAPS).
  const d = today(st);
  const spent = st.spend_usd - d.base;
  if (spent >= CAPS.usd) return `daily limit $${CAPS.usd} reached (~$${spent.toFixed(2)} today)`;
  return "";
}

const askHumanDecision = (message, why, item = null) => ({
  action: "ask_human", risk: "red", item, message, why, updates: [], proposed_action: "", new_items: [],
});

/**
 * One supervisor cycle. Mutates and returns `state`; `decision` is what the caller must do.
 * Code rules win over the model: see the header.
 */
export async function supervise({ ask, group, state, digest = {}, backups = null, ledger = null }) {
  const st = state;
  if (!isAutoGroup(group)) throw new Error("not an auto group");
  for (const h of digest.human_since_last || []) {
    if (!st.amendments.some((a) => a.text === clip(String(h).trim(), 4000))) amend(st, h);
  }
  if (isProjectGroup(group)) st.cap_cycles = PROJECT_CYCLES;
  // Caps first: no model call once a cap is reached.
  const cap = capHit(st);
  if (cap) {
    st.status = "stopped";
    st.stop_reason = "cap";
    const d = askHumanDecision(`Auto mode paused: ${cap}. Where things stand:\n${statusText(st)}\nSend a message to continue (that restarts the limit), or /auto stop.`, cap);
    d.status_line = `paused: ${cap}`;
    st.last_decision = { action: d.action, why: d.why, status_line: d.status_line, cycle: st.cycle };
    return { decision: d, state: st };
  }
  st.cycle++;
  st.quiet_cycles = (Number(st.quiet_cycles) || 0) + 1;
  const humans = (digest.human_since_last || []).map((h) => String(h || "").trim()).filter(Boolean);
  const project = isProjectGroup(group);
  // Project mode: only a real question ("...?" or one that starts with a question word) takes a turn of its own.
  // "Just use the info on racecar35 to get what you need" is an instruction, not a question (TICKET/65375).
  const question = humans.filter(project ? (h) => /\?/.test(h) || ANSWER_START.test(h) : isHumanQuestion).slice(-1)[0] || "";
  if (project) noteLedgers(st, digest);
  // Polish runs only: what the last orchestrator round cost (spend between two supervisor calls) - the estimate
  // reserved before another polish round is started (polish budget).
  if (st.polish) {
    if (st.polish.cycle_base != null) st.polish.cycle_usd = Math.max(0, st.spend_usd - st.polish.cycle_base);
    st.polish.cycle_base = st.spend_usd;
  }

  // Escalation signals from the digest (counted before the model is asked).
  let escalate = "";
  for (const c of digest.tool_calls || []) {
    if (!c?.error) continue;
    const k = `${c.name}: ${clip(c.error, 80)}`;
    st.error_counts[k] = (st.error_counts[k] || 0) + 1;
    if (st.error_counts[k] >= 3) escalate = `same tool error 3x (${clip(k, 80)})`;
  }

  const sup = memberOf(group, "diety");
  let d;
  try {
    const r = await askJson(ask, { role: "diety", member: sup, text: promptFor("supervise", group, { state: stateView(st), digest: digestText(digest), backups: backupsText(backups) }) });
    st.spend_usd += r.cost;
    st.supervisor_usd = (Number(st.supervisor_usd) || 0) + r.cost;
    d = r.json;
  } catch (e) {
    st.spend_usd += Number(e?.cost || 0);
    st.supervisor_usd = (Number(st.supervisor_usd) || 0) + Number(e?.cost || 0);
    d = askHumanDecision(`The Diety's answer could not be read twice (${clip(e?.message || e, 160)}). How should I continue?`, "unreadable Diety answer");
  }

  // Normalise.
  d = {
    action: ACTIONS.includes(d.action) ? d.action : "ask_human",
    risk: RISKS.includes(d.risk) ? d.risk : "green",
    item: d.item && itemById(st, String(d.item)) ? String(d.item) : null,
    message: humanizeMarkers(clip(d.message || d.instruction || d.question || "", 6000)),
    why: clip(d.why || "", 600),
    updates: Array.isArray(d.updates) ? d.updates : [],
    proposed_action: clip(d.proposed_action || "", 400),
    // answer / plan: never more work than the one reply (rule: don't overrule the human's scope).
    new_items: Array.isArray(d.new_items) && st.kind === "do" ? d.new_items : [],
    target: clip(d.target || "", 200),
    status_line: d.status_line || "",
  };

  // Project mode: an ask_human the MODEL chose is tested below (code-made ones - caps, release, no-changes - are not).
  const modelAsk = d.action === "ask_human";

  // RELEASE (delete the session backups) only on a HUMAN sign-off since the last cycle.
  if (d.action === "release") {
    if (!(digest.human_since_last || []).some((h) => String(h || "").trim())) {
      d = { ...askHumanDecision("Is everything working? Reply /auto release to delete the session backups, or tell me what is still wrong.",
        "release refused: no human message since the last cycle", d.item), target: d.target };
    } else d.risk = "green";
  }

  // Item updates: done only WITH evidence. Skipped is the human's word only.
  const finishedBefore = new Set(st.items.filter(finished).map((i) => i.id));
  const itemsBefore = st.items.length;
  const parkedBefore = new Set(parkedItems(st).map((i) => i.id));
  for (const u of d.updates) {
    const it = itemById(st, String(u?.id || ""));
    if (!it || it.status === "skipped") continue;
    if (u.status === "done") {
      const ev = String(u.evidence || "").trim();
      if (ev) { it.status = "done"; it.evidence = clip(ev, 1200); }
    } else if (u.status === "open" && it.status !== "done") {
      // Project mode: the Diety re-opens a parked step on the human's words - those words are the approval.
      if (project && it.status === "parked" && humans.length) {
        it.approved_patterns.push(`human:reply:${clip(humans[humans.length - 1], 200)}`.slice(0, 300));
        it.parked_reason = ""; it.failed_verifies = 0;
        if (Array.isArray(st.park_told)) st.park_told = st.park_told.filter((x) => x !== it.id);
      }
      if (it.status === "blocked") unblock(it); it.status = "open";
    }
    else if (u.status === "parked" && it.status === "open") { it.status = "parked"; it.parked_reason = clip(u.evidence || d.why || "parked", 600); }
    // Project mode: a step that no longer applies is closed with its reason (v1.8 had to park it and ask).
    else if (project && u.status === "skipped" && (it.status === "open" || it.status === "blocked")) {
      const why = String(u.evidence || "").trim();
      if (why) { if (it.status === "blocked") unblock(it); it.status = "skipped"; it.parked_reason = clip(`not needed: ${why}`, 600); }
    }
  }
  for (const n of d.new_items) {
    if (!n?.id || itemById(st, String(n.id)) || !(n.text || n.what)) continue;
    st.items.push(normItem({ ...n, phase: n.phase || String(n.id).split(".")[0] || st.phase }));
  }
  refreshBlocked(st);
  // QUIET CYCLES (counted only while something is parked): no tool calls, no new evidence, no new items and no
  // human word since the last cycle.
  const progress = (digest.tool_calls || []).length > 0 || humans.length > 0 || st.items.length > itemsBefore ||
    st.items.some((i) => finished(i) && !finishedBefore.has(i.id));
  if (progress || !parkedItems(st).length) delete st.idle_cycles; else st.idle_cycles = (Number(st.idle_cycles) || 0) + 1;
  // PROJECT BUMP COUNTERS: cycles in a row with no finished item, and replies in a row that ask instead of decide.
  if (project && st.kind === "do") {
    const finishedNow = st.items.some((i) => finished(i) && !finishedBefore.has(i.id));
    const asked = endsWithQuestion(digest.last_assistant);
    if (finishedNow || humans.length || !openItems(st).length) st.stall_cycles = 0; else st.stall_cycles = (Number(st.stall_cycles) || 0) + 1;
    st.ask_cycles = asked ? (Number(st.ask_cycles) || 0) + 1 : 0;
    const limit = PROJECT_BUMP.stall[st.orchestrator_level];
    if (limit && st.stall_cycles >= limit) escalate = escalate || `no step finished in ${st.stall_cycles} cycles`;
    else if (st.orchestrator_level < MAX_LEVEL && st.ask_cycles >= PROJECT_BUMP.asks) escalate = escalate || "keeps asking instead of deciding";
  }

  // HUMAN QUESTIONS FIRST: a question since the last cycle outranks the next work step.
  let answering = false;
  if (question && ["continue", "verify", "phase_done", "escalate"].includes(d.action)) {
    answering = true;
    d = { ...d, action: "continue", risk: "green", item: null, proposed_action: "",
      message: `The technician asked: "${clip(question, 600)}". If your last reply did not already answer it plainly, answer it now in a few sentences. ` +
        "Then say in one sentence what happens next. Do no other work in this turn.",
      status_line: "answering your question first", why: `a human question comes first; ${d.why}`.slice(0, 600) };
  }
  // ANSWER / PLAN: the reply is the evidence; at most ANSWER_CYCLES cycles, then done.
  if (st.kind !== "do") {
    const work = ["continue", "verify", "phase_done", "escalate"].includes(d.action);
    if (d.action === "done" || (work && !question && st.quiet_cycles >= ANSWER_CYCLES)) {
      if (d.action !== "done") d = { ...d, action: "done", risk: "green", message: "", status_line: "", why: `answer/plan cycle cap (${ANSWER_CYCLES}); ${d.why}`.slice(0, 600) };
      for (const it of st.items) if (it.status === "open") { it.status = "done"; it.evidence = it.evidence || "the reply itself"; }
    }
  }
  // PLAIN REPLIES: a final reply that is mostly ids, query tables or code goes back ONCE for a rewrite.
  if (d.action === "done" && !st.rewrite_sent && looksMachiny(digest.last_assistant) && !askedForRaw(st)) {
    st.rewrite_sent = true;
    for (const it of st.items) if (it.evidence === "the reply itself") { it.status = "open"; it.evidence = ""; }
    d = { ...d, action: "continue", risk: "green", item: null,
      message: "Rewrite your last reply for the technician in plain English: lead with the answer, keep the content, drop the item ids, " +
        "query tables, SQL and raw output (they did not ask for them). At most a 5-line EVIDENCE: block at the end. No tool calls.",
      status_line: "rewriting the reply in plain English", why: `reply is mostly ids/tables/code; ${d.why}`.slice(0, 600) };
  }
  // NO CHANGES: the human said "do nothing" - a change is the human's call again.
  if (st.no_changes && d.risk === "yellow") {
    d = { ...askHumanDecision(`You asked me not to change anything. Should I go ahead with this: ${d.proposed_action || d.message}? (yes / no)`,
      `no-changes amendment; ${d.why}`, d.item), target: d.target, status_line: "you said to change nothing, so I am asking first" };
  }

  // DONE GATE.
  if (d.action === "done") {
    const missing = st.items.filter((i) => !finished(i));
    if (missing.length) {
      const waits = missing.filter((i) => i.status === "parked" || i.status === "blocked");
      if (waits.length === missing.length && parkedItems(st).length) {
        d = { ...d, action: "park", risk: "red", item: null, message: "", why: "done refused: only parked items (and what waits on them) remain", only_waiting: true };
      } else {
        const open = missing.filter((i) => i.status !== "parked" && i.status !== "blocked");
        d = { ...d, action: "verify", risk: "green", item: open[0].id,
          message: `Not done yet - these items have no verified evidence: ${open.map((i) => `${i.id} (verify: ${i.verify || "state how"})`).join("; ")}. Run their verify steps and quote the output.`,
          why: `done refused: ${open.length} item(s) without evidence` };
      }
    } else if (!st.items.length) {
      d = { ...d, action: "ask_human", risk: "red", message: "The Diety wants to finish, but there is no contract to check it against. Is the request finished?", why: "done without a contract" };
    }
  }

  // POLISH REGRESSION: after a polish round, a check that passed before is reported failing -> undo that round.
  // A human message since the last cycle comes first: their question is answered (or, when they only said
  // something broke, they are asked) - never an automatic restore on a human's words.
  const pol = st.polish;
  const reopened = pol && pol.round > 0 && !pol.stopped && isPolishGroup(group)
    ? (Array.isArray(d.updates) ? d.updates : []).filter((u) => u?.status === "open" && pol.passing.includes(String(u?.id || ""))).map((u) => itemById(st, String(u.id))?.text || "a check").filter(Boolean)
    : [];
  if (reopened.length) {
    const what = `${reopened.map((t) => `"${clip(t, 120)}"`).join(", ")} passed before the last improvement and now fails`;
    if (humans.length) {
      pol.stopped = "regression-not-undone";
      pol.pending = [];
      if (!answering) {
        d = { ...askHumanDecision(`You told me something is wrong after my last improvement (${what}). I have not undone anything. ` +
          "Should I undo that improvement, or fix it another way?", `polish round ${pol.round}: a human reported a problem; no automatic undo`), target: "",
          status_line: "something got worse - asking you before undoing anything" };
      }
    } else d = polishRevert(st, ledgerEntries(ledger ?? backups), d, what);
  }

  // PROJECT MODE: a question the Diety wants to send to the human while work is still possible. With an item: that
  // item is set aside and the rest goes on (the human hears about it once, at the end). Without one: the worker is
  // told to decide it (twice per run at most; after that the Diety's question stands).
  if (project && modelAsk && d.action === "ask_human" && st.kind === "do") {
    const it = d.item ? itemById(st, d.item) : null;
    const rest = openItems(st).filter((i) => i.id !== d.item);
    if (it && it.status === "open") {
      d = { ...d, action: "park", risk: "red", status_line: rest.length ? "one step needs you; carrying on with the rest" : d.status_line,
        why: `project mode: set aside for the human, the rest goes on; ${d.why}`.slice(0, 600) };
    } else if (!it && rest.length && (Number(st.ask_overrides) || 0) < PROJECT_BUMP.overrides) {
      st.ask_overrides = (Number(st.ask_overrides) || 0) + 1;
      d = { ...d, action: "continue", risk: "green", item: null, proposed_action: "",
        message: `Do not put this to the technician - decide it yourself: pick the sensible default, record it under DECISIONS:, and carry on. ` +
          `The question was: ${clip(d.message || d.why, 600)}\nIf it really is something only a person can do, list it under NEEDS A PERSON: and continue with the other steps:\n` +
          rest.map((i) => `- ${i.id} ${i.text}`).join("\n"),
        status_line: "deciding that myself and carrying on", why: `project mode: answered instead of asked; ${d.why}`.slice(0, 600) };
    }
  }

  // Failed verifies: the same unfinished item asked to verify again.
  let failedVerify = false;
  if (d.action === "verify" && d.item) {
    const it = itemById(st, d.item);
    if (it && it.status !== "done") {
      if (st.last_verify_item === d.item) { it.failed_verifies++; failedVerify = true; if (it.failed_verifies >= 2) escalate = escalate || `2 failed verifies on ${d.item}`; }
      else if (!it.failed_verifies) it.failed_verifies = 0;
    }
    st.last_verify_item = d.item;
  } else if (d.action !== "verify") st.last_verify_item = null;

  // LIVE NETWORK GUARD (loop-fix 2026-12-08): deleting or replacing an existing live tunnel, VPN or firewall rule is
  // always a human decision. Go mode, "just get it done" and the judges never cover it: red, unless THIS item was
  // approved by the human through /auto approve.
  if (d.risk !== "red" && ["continue", "verify", "phase_done", "escalate"].includes(d.action) &&
      deletesLiveNetwork(d.proposed_action, d.message) &&
      !(d.item && itemById(st, d.item)?.approved_patterns.some((p) => p.startsWith("human:")))) {
    d = { ...d, risk: "red", why: `code: deleting or replacing a live tunnel, VPN or firewall rule is a human decision (go mode never covers it); ${d.why}`.slice(0, 600),
      proposed_action: d.proposed_action || clip(d.message, 300), status_line: "this deletes a live tunnel/VPN/firewall rule - it needs your yes" };
  }
  // Red never runs: park the item (or ask when there is none).
  if (d.risk === "red" && d.action !== "ask_human" && d.action !== "park") {
    d = { ...d, action: d.item ? "park" : "ask_human", message: d.message || d.proposed_action };
  }
  // A yellow action the human already approved for this item is green.
  if (d.risk === "yellow" && d.item && itemById(st, d.item)?.approved_patterns.some((p) => p.startsWith("human:") || p === norm(d.proposed_action))) d.risk = "green";

  // Code-triggered escalation (only over plain work steps).
  if (escalate && (d.action === "continue" || d.action === "verify")) {
    d = { ...d, action: "escalate", why: `${escalate}; ${d.why}`.slice(0, 600) };
  }
  if (d.action === "escalate") {
    if (st.orchestrator_level < MAX_LEVEL) {
      const from = orchestratorRole(st.orchestrator_level);
      st.orchestrator_level++;
      logTier(st, "escalate", from, orchestratorRole(st.orchestrator_level), d.why);
      st.error_counts = {};
      for (const it of st.items) it.failed_verifies = 0;
      st.last_verify_item = null;
    } else {
      // PROJECT MODE: the top seat is stuck on ONE step. Set that step aside, go back to the first seat and carry on
      // with the rest; it is reported at the end. (v1.8 stopped the whole run here - TICKET/65375, cycle 23.)
      const named = itemById(st, d.item);
      const stuck = project && st.kind === "do" ? (named?.status === "open" ? named : openItems(st, st.phase)[0] || openItems(st)[0]) : null;
      if (stuck) {
        const from = orchestratorRole(st.orchestrator_level);
        st.orchestrator_level = 0;
        logTier(st, "step_down", from, orchestratorRole(0), "a stuck step was set aside");
        st.error_counts = {};
        for (const it of st.items) it.failed_verifies = 0;
        st.last_verify_item = null;
        st.stuck_count = (Number(st.stuck_count) || 0) + 1;
        d = { ...d, action: "park", risk: "red", item: stuck.id, proposed_action: "",
          message: `stuck: every model tried this step and could not finish it (${clip(d.why, 240)})`,
          status_line: "one step is stuck; it is set aside and the rest goes on",
          why: `project mode: stuck step set aside instead of stopping; ${d.why}`.slice(0, 600), step_down: { from, to: orchestratorRole(0) } };
      } else {
        d = { ...askHumanDecision(`The strongest orchestrator is already working and it is still stuck (${d.why}). How should I continue?`, `escalation exhausted: ${d.why}`, d.item) };
      }
    }
    if (project) { st.stall_cycles = 0; st.ask_cycles = 0; }
  }

  // STEP-DOWN: STEP_DOWN.clean clean cycles in a row on an escalated tier -> one tier down (max STEP_DOWN.max per run).
  // Clean = the Diety said continue/verify, no failed verify, no tool error in the digest. Other actions neither count nor reset.
  if (d.action === "escalate" || d.action === "phase_done") {
    if (st.clean_cycles) st.clean_cycles = 0;
  } else if (d.action === "continue" || d.action === "verify") {
    const toolError = (digest.tool_calls || []).some((c) => c?.error);
    if (st.orchestrator_level > 0 && !failedVerify && !toolError && !escalate) {
      st.clean_cycles = (Number(st.clean_cycles) || 0) + 1;
      if (st.clean_cycles >= STEP_DOWN.clean && (Number(st.step_downs) || 0) < STEP_DOWN.max) {
        const from = orchestratorRole(st.orchestrator_level);
        st.orchestrator_level--;
        st.step_downs = (Number(st.step_downs) || 0) + 1;
        st.clean_cycles = 0;
        logTier(st, "step_down", from, orchestratorRole(st.orchestrator_level), `${STEP_DOWN.clean} clean cycles in a row`);
        d = { ...d, step_down: { from, to: orchestratorRole(st.orchestrator_level) } };
      }
    } else if (st.clean_cycles) st.clean_cycles = 0;
  }

  // PARKED ONCE: the orchestrator is told "do not do it" once per parked item; a repeat park of the same item is
  // not a new instruction - the work goes on with the open rest (or the run waits for the human below).
  const told = Array.isArray(st.park_told) ? st.park_told : [];
  if (d.action === "park" && d.item && !d.only_waiting) {
    if (told.includes(d.item) && parkedBefore.has(d.item)) {
      d = { ...d, action: "continue", risk: "green", item: null, proposed_action: "", status_line: "carrying on with the steps that do not wait on you",
        message: `Continue with the open items (do not report the parked step again):\n${openItems(st).map((i) => `- ${i.id} ${i.text}`).join("\n")}`,
        why: `already parked and told; ${d.why}`.slice(0, 600) };
    } else if (!told.includes(d.item)) st.park_told = [...told, d.item];
  }

  // State transitions.
  if (d.action === "park" && !d.only_waiting) park(st, d.item, d.message || d.why);
  if (d.action === "phase_done") {
    advancePhase(st);
    st.orchestrator_level = 0;
    if (st.clean_cycles) st.clean_cycles = 0;
  }
  if (d.action === "done") { st.status = "done"; st.ended_at = new Date().toISOString(); }
  if (d.action === "release") st.status = st.items.length && st.items.every(finished) ? "done" : "waiting";
  if (d.action === "ask_human") st.status = "waiting";
  if (d.action !== "park" && d.action !== "done" && d.action !== "ask_human" && d.action !== "release") advancePhase(st);
  refreshBlocked(st);
  // QUIET-CYCLE NET: something is parked and the last QUIET_CYCLES cycles moved nothing - the open rest cannot go on
  // without the human either (the model gave no depends_on). Never a third identical instruction.
  const WAITABLE = ["continue", "verify", "phase_done", "escalate", "park"];
  if (st.kind === "do" && WAITABLE.includes(d.action) && parkedItems(st).length && openItems(st).length && (Number(st.idle_cycles) || 0) >= QUIET_CYCLES) {
    const on = parkedItems(st)[0].id;
    for (const it of openItems(st)) { it.status = "blocked"; it.blocked_on = on; it.blocked_by = "quiet"; }
  }
  // END STATE: everything left is parked or blocked -> waiting_human, one message, no further cycles.
  if ((WAITABLE.includes(d.action) || d.only_waiting) && parkedItems(st).length && !openItems(st).length) {
    const stepDown = d.step_down;
    d = waitForHuman(st, d.only_waiting ? d.why : `everything left waits on a human decision; ${d.why}`, { project });
    if (stepDown) d.step_down = stepDown;
    st.last_decision = { action: d.action, risk: d.risk, item: d.item, why: d.why, status_line: d.status_line, cycle: st.cycle };
    return { decision: d, state: st };
  }
  delete d.only_waiting;
  d.status_line = statusLine(d, st);
  st.last_decision = { action: d.action, risk: d.risk, item: d.item, why: d.why, status_line: d.status_line, cycle: st.cycle };
  return { decision: d, state: st };
}

const norm = (x) => String(x || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim().slice(0, 300);

/** The ledger for a prompt: a summary string, or entries (never output, never secrets). */
function backupsText(b) {
  if (!b) return "";
  if (typeof b === "string") return clip(b, 4000);
  const es = Array.isArray(b) ? b : Array.isArray(b.entries) ? b.entries : [];
  if (!es.length) return "SESSION BACKUPS: none yet.";
  return clip("SESSION BACKUPS:\n" + es.slice(-40).map((e) => `- ${clip(e.id, 40)} ${clip(e.target, 80)} ${clip(e.kind, 10)}${e.spec?.preset ? `:${clip(e.spec.preset, 20)}` : ""} ${e.baseline ? "baseline" : "checkpoint"} ${clip(e.status, 10)}`).join("\n"), 4000);
}

// ------------------------------------------------------------------ judge ladder
/** The two judging seats: judge, judge-2; missing seats fall back to the reviewer. Never the Diety (supervisor). */
export function judgeSeats(group) {
  const seats = [];
  const add = (role) => {
    const m = memberOf(group, role);
    if (m && role !== "supervisor" && role !== "diety" && !seats.some((s) => s.role === role)) seats.push({ role, member: m });
  };
  if (memberOf(group, "judge")) add("judge"); else add("reviewer");
  if (memberOf(group, "judge-2")) add("judge-2"); else add("reviewer");
  return seats.slice(0, 2);
}

export async function judgeLadder({ ask, group, state, item = null, proposed_action = "", why = "", target = "", backups = null, uncoverable = null }) {
  // CODE CHECK (session backups): when the caller passes the ledger, a yellow action needs a named
  // target with a live backup in it. No model is asked; the verdict is deny with `uncovered`.
  const entries = Array.isArray(backups) ? backups : Array.isArray(backups?.entries) ? backups.entries : null;
  if (entries) {
    const t = String(target || "").trim();
    if (!t) return { verdict: "deny", level: 1, reasons: ["code: the yellow action names no target (trmm:<hostname>, ssh:<alias>, local, erp:<model>:<id>) - name it and take a session backup of it first"], uncovered: "" };
    if (!(typeof uncoverable === "function" && uncoverable(t)) && !backupCovers(entries, t)) {
      return { verdict: "deny", level: 1, reasons: [`code: no session backup of ${t} in this session - take one (session_backup take) before this change`], uncovered: t };
    }
  }
  const seats = judgeSeats(group);
  const reasons = [];
  let level = 0;
  for (const s of seats) {
    level++;
    let v;
    try {
      const r = await askJson(ask, { role: s.role, member: s.member, maxTokens: 800,
        text: promptFor("judge", group, { level, request: clip([state?.request, ...(state?.amendments || []).map((a) => a.text)].filter(Boolean).join("\n- "), 4000), item: item || "-", target: clip(target || "-", 200), backups: entries ? backupsText(entries) : "", proposed_action: clip(proposed_action, 400), why: clip(why, 600) }) });
      if (state) { state.spend_usd += r.cost; state.supervisor_usd = (Number(state.supervisor_usd) || 0) + r.cost; }
      v = r.json;
    } catch (e) {
      if (state) { state.spend_usd += Number(e?.cost || 0); state.supervisor_usd = (Number(state.supervisor_usd) || 0) + Number(e?.cost || 0); }
      v = { verdict: "deny", reason: `judge unavailable: ${clip(e?.message || e, 160)}` };
    }
    const verdict = String(v.verdict || "").toLowerCase() === "approve" ? "approve" : "deny";
    reasons.push(`${s.role}: ${verdict} - ${clip(v.reason || "", 300)}`);
    if (verdict === "approve") return { verdict, level, reasons };
  }
  if (!seats.length) reasons.push("no judge or reviewer in this group");
  return { verdict: "deny", level: Math.max(1, level), reasons };
}

/** Apply a ladder result: approve records the action on the item; deny parks it. */
export function applyVerdict(st, itemId, result, proposed_action = "") {
  const it = itemById(st, itemId);
  if (result.verdict === "approve") {
    if (it) it.approved_patterns.push(norm(proposed_action));
    return { parked: false };
  }
  if (it) park(st, it.id, `judges denied: ${clip(proposed_action, 200)} (${result.reasons.join("; ").slice(0, 300)})`);
  return { parked: !!it };
}

// ------------------------------------------------------------------ polish (coding-auto-best)
// Runs only in a polish group (isPolishGroup: an auto group with a `critic`), when the supervisor's done passed
// every code gate. The critic proposes; these rules decide (code, not prompt):
//   - only in-scope green/yellow improvements serving the request become instructions; out-of-scope, red and
//     unknown-risk ones become "ideas" for the human; yellow only with a session backup of its target, and
//     then the normal judge path; under "no changes" only the wording of the answer is improved;
//   - stop on good_enough, overall >= 9, two flat rounds in a row (gain < 1 and no high-value improvement),
//     the round cap (answer/plan 1, do 4), the polish budget, the run's caps, or the human saying it is enough;
//   - a round that breaks a check that passed before is undone from the session backups and polishing stops.
const POLISH_END_RE = /\b(good enough|that'?s (enough|fine|good|great|perfect)|that is (enough|fine|good)|stop (polishing|improving)|no more (polish(ing)?|improvements?|changes)|leave it( as it is)?|looks (good|great|perfect)|all good|perfect,? thanks?)\b/i;
export const endsPolish = (t) => POLISH_END_RE.test(String(t || ""));
const RISK_OK = ["green", "yellow"];

export function normBar(b) {
  return (Array.isArray(b) ? b : typeof b === "string" ? b.split(/\n|;/) : []).map((x) => clip(String(x ?? "").replace(/^\s*[-*\d.)]+\s*/, "").trim(), 200)).filter(Boolean).slice(0, 5);
}

export function newPolish(kind = "do", bar = []) {
  return {
    on: true, max_rounds: POLISH.rounds[kind] ?? POLISH.rounds.do, round: 0, calls: 0, bar: normBar(bar),
    overall: null, gain_expected: null, scores: {}, flat: 0, usd_base: null, critic_usd: 0,
    improved: [], pending: [], sent: false, suggestions: [], passing: [], round_started_at: "", stopped: "", status_line: "", wrap: "",
    round_usd_base: null, last_round_usd: 0, cycle_base: null, cycle_usd: 0,
  };
}

const num10 = (x) => { if (x == null || x === "") return null; const n = Math.round(Number(x)); return Number.isFinite(n) && n >= 1 ? Math.min(10, n) : null; };
const imp = (i) => ({ what: clip(i?.what, 300), why: clip(i?.why || i?.why_it_matters, 300) });
const scoresOf = (s) => (s && typeof s === "object" && !Array.isArray(s) ? Object.fromEntries(Object.entries(s).slice(0, 8).map(([k, v]) => [clip(k, 200), num10(v)])) : {});

/** A client-sent or persisted polish state, bounded. */
export function normPolish(p, kind = "do") {
  const b = newPolish(kind, p.bar);
  return {
    ...b, on: p.on !== false, max_rounds: Math.max(0, Math.min(POLISH.maxRounds, Math.round(Number(p.max_rounds ?? b.max_rounds)) || 0)),
    round: Math.max(0, Number(p.round) || 0), calls: Math.max(0, Number(p.calls) || 0),
    overall: num10(p.overall), gain_expected: num10(p.gain_expected), scores: scoresOf(p.scores),
    flat: Math.max(0, Number(p.flat) || 0), usd_base: p.usd_base == null ? null : Math.max(0, Number(p.usd_base) || 0),
    critic_usd: Math.max(0, Number(p.critic_usd) || 0),
    improved: (Array.isArray(p.improved) ? p.improved : []).slice(-12).map(imp).filter((i) => i.what),
    pending: (Array.isArray(p.pending) ? p.pending : []).slice(0, POLISH.maxImprovements).map(imp).filter((i) => i.what), sent: !!p.sent,
    suggestions: (Array.isArray(p.suggestions) ? p.suggestions : []).slice(-8).map((x) => clip(x, 300)).filter(Boolean),
    passing: (Array.isArray(p.passing) ? p.passing : []).map((x) => clip(x, 40)),
    round_started_at: clip(p.round_started_at, 40), stopped: clip(p.stopped, 200), status_line: clip(p.status_line, STATUS_MAX), wrap: clip(p.wrap, 2000),
    round_usd_base: p.round_usd_base == null ? null : Math.max(0, Number(p.round_usd_base) || 0), last_round_usd: Math.max(0, Number(p.last_round_usd) || 0),
    cycle_base: p.cycle_base == null ? null : Math.max(0, Number(p.cycle_base) || 0), cycle_usd: Math.max(0, Number(p.cycle_usd) || 0),
  };
}

/** The critic's JSON, normalised. Unknown risk counts as red; in_scope must be literally true. */
export function normCritic(j) {
  const c = j && typeof j === "object" ? j : {};
  return {
    verdict: c.verdict === "improve" ? "improve" : "good_enough",
    scores: scoresOf(c.scores), overall: num10(c.overall), gain_expected: num10(c.gain_expected),
    improvements: (Array.isArray(c.improvements) ? c.improvements : []).filter((i) => i && typeof i === "object" && String(i.what || "").trim()).slice(0, 8).map((i) => ({
      what: clip(String(i.what).trim(), 300), why_it_matters: clip(i.why_it_matters || i.why || "", 300), verify: clip(i.verify || "", 300),
      risk: RISKS.includes(i.risk) ? i.risk : "red", cost: ["low", "med", "high"].includes(i.cost) ? i.cost : "med",
      in_scope: i.in_scope === true, target: clip(i.target || "", 200),
    })),
    suggestions: (Array.isArray(c.suggestions) ? c.suggestions : []).map((x) => clip(typeof x === "string" ? x : x?.what || "", 300)).filter(Boolean).slice(0, 8),
    regressed: c.regressed === true,
    status_line: clip(c.status_line || "", 400), instruction: clip(c.instruction || "", 600),
  };
}

const withWhy = (s, why) => (/-\s*(out of scope|needs your yes)\b/i.test(s) ? s : `${s} - ${why}`);

/**
 * Which improvements may become the instruction (`todo`, at most 3) and which stay ideas for the human.
 * `covered(target)`: does the session ledger hold a backup of that target (yellow needs one).
 */
export function selectImprovements(c, { noChanges = false, covered = () => false } = {}) {
  const todo = [], ideas = [];
  for (const i of c.improvements || []) {
    let no = "";
    if (!i.in_scope) no = "out of scope";
    else if (!RISK_OK.includes(i.risk)) no = "needs your yes";
    else if (i.risk === "yellow" && noChanges) no = "needs your yes (you said to change nothing)";
    else if (i.risk === "yellow" && !(i.target && covered(i.target))) no = `needs your yes (no session backup of ${i.target || "its target"} yet)`;
    else if (todo.length >= POLISH.maxImprovements) continue;   // the 1-3 highest-value only
    if (no) ideas.push(withWhy(i.what, no)); else todo.push(i);
  }
  for (const s of c.suggestions || []) ideas.push(withWhy(s, "out of scope"));
  return { todo, ideas };
}

/**
 * Why polishing stops after this critic answer, or "" to go on. `prev` = the overall score of the previous
 * critic call (null on the first); `spent`/`cap` = polish spend and its cap; `estimate` = what one more round
 * is expected to cost (the last measured round), reserved before it starts. Mutates p.flat.
 */
export function polishStopReason(p, c, prev, { spent = 0, cap = polishCap(), estimate = 0 } = {}) {
  if (c.verdict === "good_enough") return "the critic finds it good enough";
  if ((c.overall ?? 0) >= POLISH.overall) return `scored ${c.overall}/10`;
  if (prev != null && c.overall != null) {
    const flat = c.overall - prev < POLISH.minGain && !((c.gain_expected ?? 0) >= POLISH.highValue);
    p.flat = flat ? (Number(p.flat) || 0) + 1 : 0;
    if (p.flat >= POLISH.flatRounds) return "diminishing returns (two rounds without a real gain)";
  }
  if (p.round >= p.max_rounds) return `round cap (${p.max_rounds})`;
  if (spent >= cap) return `polish budget $${cap.toFixed(2)} used`;
  if (estimate > 0 && cap - spent < estimate) return `polish budget $${cap.toFixed(2)}: $${Math.max(0, cap - spent).toFixed(2)} left, less than one more round (~$${estimate.toFixed(2)})`;
  return "";
}

/** The instruction for one polish round (built in code from the selected improvements). */
export function polishInstruction(st, todo, ideas = []) {
  const p = st.polish;
  const lines = [`POLISH ROUND ${p.round}/${p.max_rounds}. The request is done. Make the result better for the technician - these improvements only, nothing else:`];
  todo.forEach((i, n) => lines.push(`${n + 1}. ${i.what}\n   Why it matters: ${i.why_it_matters || "it makes the result better for what was asked"}\n   How to verify: ${i.verify || "check it and say how"}`));
  lines.push("Re-run the earlier verifies so nothing regressed, and say in the EVIDENCE: block that they still pass.");
  if (st.no_changes || st.kind !== "do") lines.push("NO CHANGES: improve the written answer only (wording, completeness, order). Change nothing on any system and run nothing that changes anything.");
  else if (todo.some((i) => i.risk === "yellow")) lines.push("Before a change on a live system, take a session backup (checkpoint) of it first, then make the change.");
  if (ideas.length) lines.push(`Do NOT do these - they are ideas for the human only: ${ideas.join("; ")}.`);
  lines.push(st.kind === "do" ? "Then tell the technician in a few plain lines what you improved and why." : "Then give the technician the whole improved reply, not only the changes.");
  return lines.join("\n");
}

/** A polish round broke a check that passed: undo that round from the session backups (judge path), stop polishing.
 *  No checkpoint from that round (or no changes): nothing is restored - the human is asked (risk red). */
export function polishRevert(st, entries = [], base = {}, why = "a check that passed before now fails") {
  const p = st.polish;
  const r = p.round;
  p.stopped = "regression";
  p.pending = [];
  const since = Date.parse(p.round_started_at || "") || 0;
  const first = new Map();
  for (const e of Array.isArray(entries) ? entries : []) {
    if (!e || e.status === "purged" || first.has(e.target)) continue;
    if ((Date.parse(e.created_at || "") || 0) >= since) first.set(e.target, e);
  }
  const list = [...first.values()];
  const d = { ...base, action: "continue", item: null, new_items: [], updates: [], polish: null, revert: list.map((e) => e.id),
    status_line: "undoing the last improvement - it broke something that worked before", why: `polish round ${r} regressed: ${why}` };
  if (st.no_changes || !list.length) {
    // No checkpoint from that round: nothing can be restored safely - never an automatic undo. Ask, stop polishing.
    p.stopped = "regression-not-undone";
    return { ...askHumanDecision(`My last improvement made things worse: ${why}. There is no backup from that round, so I have not undone anything ` +
      "and I stopped improving. Should I undo that change by hand, keep it as it is, or fix it another way?", `polish round ${r} regressed (${why}); no backup from that round, asking`),
      target: "", polish: null, revert: [], status_line: "something got worse and there is no backup to undo it - asking you" };
  }
  const how = st.surface === "local" ? list.map((e) => `auto-backup restore ${e.id}`).join(", then ") : `session_backup action "restore" with backup ${list.map((e) => e.id).join(", ")}`;
  return { ...d, risk: "yellow", target: list[0].target,
    proposed_action: clip(`restore the session backups taken in polish round ${r}: ${list.map((e) => `${e.id} on ${e.target}`).join(", ")}`, 400),
    message: `Polish round ${r} broke something that worked before (${why}). Undo that round: ${how} (a checkpoint is taken first). Then re-run the earlier verifies and report. Make no other change.` };
}

/** The evidence/changes digest the critic reads (never tool output). */
export function polishEvidence(st, digest = {}) {
  const items = st.items.map((i) => `- ${clip(i.text, 200)}: ${i.status}${i.evidence ? ` - ${clip(i.evidence, 300)}` : ""}`).join("\n");
  const calls = (digest.tool_calls || []).slice(-30).map((c) => `${c.name} ${c.args160 || ""}${c.error ? `  [ERROR: ${clip(c.error, 120)}]` : ""}`).join("\n");
  const done = (st.polish?.improved || []).map((i) => `- ${i.what}`).join("\n");
  return clip(`ITEMS:\n${items || "(none)"}\n\nTOOL CALLS IN THE LAST STRETCH:\n${calls || "(none)"}${done ? `\n\nIMPROVED IN EARLIER POLISH ROUNDS:\n${done}` : ""}`, 6000);
}

const ledgerEntries = (b) => (Array.isArray(b) ? b : Array.isArray(b?.entries) ? b.entries : []);

/**
 * One polish step, called when the supervisor's `done` passed the done gate. Returns { decision, state, critic }:
 * decision.action "continue" (one polish round: the instruction, decision.polish = {round, max}) or "done"
 * (polishing is over; decision.message is the supervisor's wrap-up, the surface adds polishWrapLines()).
 */
export async function polish({ ask, group, state, decision = null, reply = "", evidence = "", backups = null, human = [] }) {
  const st = state;
  if (!isPolishGroup(group)) throw new Error("not a polish group (no critic)");
  if (!st.polish) st.polish = newPolish(st.kind);
  const p = st.polish;
  const base = { action: "done", risk: "green", item: null, message: "", why: "", updates: [], proposed_action: "", new_items: [], target: "", status_line: "", ...(decision || {}) };
  if (base.action === "done" && base.message) p.wrap = clip(base.message, 2000);
  // The last round passed the done checks without a regression: its improvements count as made. A round whose
  // instruction never reached the orchestrator (a human spoke first, Stop) did not happen: it is taken back.
  if (p.pending.length && !p.sent) p.round = Math.max(0, p.round - 1);
  else if (p.pending.length && !String(p.stopped || "").startsWith("regression")) p.improved = [...p.improved, ...p.pending].slice(-12);
  // The last polish round's measured cost (the estimate reserved before another round).
  if (p.round_usd_base != null && p.sent) p.last_round_usd = Math.max(0, st.spend_usd - p.round_usd_base);
  p.round_usd_base = null;
  p.pending = [];
  const end = (why, critic = null) => {
    if (!p.stopped) p.stopped = clip(why, 200);
    st.status = "done";
    st.ended_at = st.ended_at || new Date().toISOString();
    const d = { ...base, action: "done", risk: "green", item: null, polish: null, message: p.wrap || base.message || "",
      status_line: statusLine({ action: "done", status_line: base.status_line }, st), why: clip(`polish stopped: ${p.stopped}; ${base.why || ""}`, 600) };
    st.last_decision = { action: d.action, risk: d.risk, item: null, why: d.why, status_line: d.status_line, cycle: st.cycle };
    return { decision: d, state: st, critic };
  };
  const humans = (human || []).map((h) => String(h || "").trim()).filter(Boolean);
  if (humans.some(endsPolish)) { p.on = false; return end("you said it is good as it is"); }
  if (!p.on) return end("polish is off for this run");
  if (p.stopped) return end(p.stopped);
  const cap = capHit(st);
  if (cap) return end(cap);
  if (p.round >= p.max_rounds) return end(`round cap (${p.max_rounds})`);
  if (p.usd_base == null) p.usd_base = st.spend_usd;
  const spentBefore = st.spend_usd - p.usd_base;
  if (spentBefore >= polishCap()) return end(`polish budget $${polishCap().toFixed(2)} used`);
  // Reserve one more orchestrator round (the last one's measured cost) before the critic is even asked.
  const estimate = Math.max(Number(p.last_round_usd) || 0, Number(p.cycle_usd) || 0);
  if (estimate > 0 && polishCap() - spentBefore < estimate) return end(`polish budget $${polishCap().toFixed(2)}: $${Math.max(0, polishCap() - spentBefore).toFixed(2)} left, less than one more round (~$${estimate.toFixed(2)})`);

  const entries = ledgerEntries(backups);
  const request = [st.request, ...st.amendments.map((a) => `- ${a.text}`)].join("\n");
  const constraints = st.no_changes
    ? "NO CHANGES: the human said to change nothing. Improvements are the wording and completeness of the ANSWER only - never a change to any system."
    : `KIND ${st.kind}${st.kind === "do" ? "" : " - the result is the reply itself: improve the answer only, change nothing"}.`;
  let c, cost = 0;
  try {
    const r = await askJson(ask, { role: "critic", member: memberOf(group, "critic"), maxTokens: 3000,
      text: promptFor("critic", group, {
        bar: p.bar.length ? p.bar.map((b) => `- ${b}`).join("\n") : "- correct and verified\n- complete for what was asked\n- easy to read and use",
        rounds: `${p.round} of ${p.max_rounds}`, budget: `$${Math.max(0, polishCap() - spentBefore).toFixed(2)}`,
        request: clip(request, 6000), constraints, reply: clip(reply, 8000) || "(none)", evidence: clip(evidence, 6000) || "(none)",
        backups: backups ? backupsText(backups) : "",
      }) });
    cost = r.cost;
    c = normCritic(r.json);
  } catch (e) {
    cost = Number(e?.cost || 0);
    st.spend_usd += cost; st.supervisor_usd = (Number(st.supervisor_usd) || 0) + cost; p.critic_usd += cost;
    if (e?.fatal) throw e;
    return end(`the critic's answer could not be read (${clip(e?.message || e, 120)})`);
  }
  st.spend_usd += cost;
  st.supervisor_usd = (Number(st.supervisor_usd) || 0) + cost;
  p.critic_usd += cost;
  p.calls++;
  const prev = p.overall;
  p.overall = c.overall;
  p.gain_expected = c.gain_expected;
  p.scores = c.scores;
  const sel = selectImprovements(c, { noChanges: st.no_changes || st.kind !== "do", covered: (t) => backupCovers(entries, t) });
  p.suggestions = [...new Set([...p.suggestions, ...sel.ideas])].slice(-8);
  if (c.regressed && p.round > 0) {
    const d = polishRevert(st, entries, base, "the critic sees a check that passed before now failing");
    st.status = d.action === "ask_human" ? "waiting" : "running"; delete st.ended_at;
    d.status_line = statusLine(d, st);
    st.last_decision = { action: d.action, risk: d.risk, item: null, why: d.why, status_line: d.status_line, cycle: st.cycle };
    return { decision: d, state: st, critic: c };
  }
  const stop = polishStopReason(p, c, prev, { spent: st.spend_usd - p.usd_base, cap: polishCap(), estimate });
  if (stop) return end(stop, c);
  if (!sel.todo.length) return end("nothing in scope is left worth doing", c);
  // One polish round.
  p.round++;
  p.round_started_at = new Date().toISOString();
  p.round_usd_base = st.spend_usd;
  p.passing = st.items.filter((i) => i.status === "done").map((i) => i.id);
  p.pending = sel.todo.map((i) => ({ what: i.what, why: i.why_it_matters }));
  p.sent = false;   // the surface sets it once the instruction is sent
  const yellow = sel.todo.filter((i) => i.risk === "yellow");
  st.status = "running";
  delete st.ended_at;
  const line = statusLine({ action: "continue", status_line: c.status_line || "improving the result before I hand it over" }, st);
  p.status_line = line;
  const d = { ...base, action: "continue", risk: yellow.length ? "yellow" : "green", item: null, updates: [], new_items: [],
    target: yellow[0]?.target || "", proposed_action: yellow.length ? clip(yellow.map((i) => i.what).join("; "), 400) : "",
    message: polishInstruction(st, sel.todo, sel.ideas), status_line: line, polish: { round: p.round, max: p.max_rounds },
    why: clip(`polish round ${p.round}/${p.max_rounds}: overall ${c.overall ?? "?"}/10, expected gain ${c.gain_expected ?? "?"}`, 600) };
  st.last_decision = { action: d.action, risk: d.risk, item: null, why: d.why, status_line: d.status_line, cycle: st.cycle };
  return { decision: d, state: st, critic: c };
}

/** /auto status lines for a polish run. */
export function polishStatusLines(p) {
  return [
    `Polish: ${p.on ? "on" : "off"} · round ${p.round}/${p.max_rounds}${p.overall != null ? ` · last score ${p.overall}/10` : ""}${p.stopped ? ` · stopped: ${p.stopped}` : ""} · /auto polish off|on|<max rounds>`,
    `Quality bar: ${p.bar.length ? p.bar.join("; ") : "(default: correct and verified; complete; easy to read and use)"}`,
  ];
}

/** The two wrap-up lines after a polish run (both lists, plain, no ids). Empty when the critic never ran. */
export function polishWrapLines(p) {
  if (!p || !p.calls) return [];
  const cut = (t) => (t.length > 400 ? t.slice(0, 399).trimEnd() + "\u2026" : t);
  const done = p.improved.length
    ? `What I improved after the first pass: ${p.improved.map((i) => `${i.what}${i.why ? ` (${i.why})` : ""}`).join("; ")}`
    : `What I improved after the first pass: nothing - ${p.stopped === "regression" ? "the improvement broke something, so it was undone" : p.stopped === "regression-not-undone" ? "the improvement broke something; nothing was undone automatically (I asked you what to do)" : `the first pass was already good${p.overall != null ? ` (score ${p.overall}/10)` : ""}`}`;
  const ideas = p.suggestions.length ? `Ideas I did not do: ${p.suggestions.join("; ")}` : "Ideas I did not do: none";
  return [cut(done.replace(ID_RE, "").replace(/\s{2,}/g, " ")), cut(ideas.replace(ID_RE, "").replace(/\s{2,}/g, " "))];
}
