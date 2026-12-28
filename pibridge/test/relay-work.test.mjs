// PI ADDON TIME + COST IN THE WORK LEDGER (src/relay-work.js). A fake clock and a captured
// `post`, so every rule is checked without a network: what is a human turn, when a burst closes,
// how minutes are counted, where a delegated specialist's cost lands, what the row says the
// work was about, and that an open burst survives a restart.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { makeRelayWorkLedger, classifyRequest, messageText } from "../src/relay-work.js";

const MIN = 60_000;
const T0 = Date.parse("2026-11-16T15:00:00Z");
const auth = { user: { username: "sean", display: "Sean" }, key: { key_id: "KEY1", label: "laptop" } };
const user = (text, ts) => ({ role: "user", content: [{ type: "text", text }], ...(ts ? { timestamp: ts } : {}) });
const asst = { role: "assistant", content: [{ type: "text", text: "ok" }] };
const tool = { role: "toolResult", content: [{ type: "text", text: "out" }] };

function rig(opts = {}) {
  let t = T0;
  const posted = [];
  const ledger = makeRelayWorkLedger({ post: async (e) => { posted.push(e); }, timers: false, now: () => t, ...opts });
  return {
    ledger, posted,
    at: (ms) => { t = ms; },
    // one request: arrives at `from`, finishes at `to`
    call: (messages, { from, to, cost = 0.01, role = "orchestrator", sid = "S1", group = "coding" } = {}) => {
      t = to;
      ledger.observe({ auth, messages, role, group, model: "deepseek/deepseek-flash", piSessionId: sid, startedAt: from, cost });
    },
  };
}
const tick = () => new Promise((r) => setImmediate(r));

test("classify: the technician speaking, the AI continuing, and a delegated specialist", () => {
  assert.deepEqual(
    (({ human, delegated, toolResult }) => ({ human, delegated, toolResult }))(classifyRequest({ messages: [user("fix dns")], role: "orchestrator" })),
    { human: true, delegated: false, toolResult: false });
  const cont = classifyRequest({ messages: [user("fix dns"), asst, tool], role: "orchestrator" });
  assert.equal(cont.human, false);
  assert.equal(cont.toolResult, true);
  const del = classifyRequest({ messages: [user("Task: read the nginx config")], role: "scout" });
  assert.equal(del.delegated, true);
  assert.equal(del.human, false, "a delegated task is the orchestrator's tool call, not a person typing");
  // A person who picked a specialist model directly IS typing.
  assert.equal(classifyRequest({ messages: [user("why is this slow")], role: "coder" }).human, true);
  assert.equal(messageText({ content: "plain" }), "plain");
});

test("one burst: span + lead-in + tail, the tech's own words as the note, cost summed, posted when the idle cap passes", async () => {
  const r = rig();
  r.call([user("Check the backup job on PBS1 for TICKET/64133", T0)], { from: T0, to: T0 + 0.5 * MIN, cost: 0.02 });
  r.call([user("x", T0), asst, tool], { from: T0 + 1 * MIN, to: T0 + 1.5 * MIN, cost: 0.03 });
  r.call([user("x", T0), asst, tool, asst, user("now restart it", T0 + 10 * MIN)], { from: T0 + 10 * MIN, to: T0 + 11 * MIN, cost: 0.05 });
  assert.equal(r.ledger.sweep(), 0, "still inside the idle cap");
  assert.equal(r.posted.length, 0);
  r.at(T0 + 11 * MIN + 15 * MIN + 1);
  assert.equal(r.ledger.sweep(), 1);
  await tick();
  assert.equal(r.posted.length, 1);
  const e = r.posted[0];
  assert.equal(e.surface, "relay");
  assert.equal(e.actor_kind, "tech_via_ai");
  assert.equal(e.actor_username, "sean");
  assert.equal(e.human_minutes, 15, "11 min span + 2 lead-in + 2 tail");
  assert.equal(e.evidence.cost_usd, 0.1);
  assert.equal(e.evidence.human_turns, 2);
  assert.equal(e.evidence.model_calls, 3);
  assert.equal(e.evidence.tool_result_calls, 1);
  assert.equal(e.ticket_ref, "TICKET/64133");
  assert.match(e.note, /^Check the backup job on PBS1/);
  assert.deepEqual(e.evidence.prompts.length, 2);
  assert.equal(e.started_at, new Date(T0).toISOString());
  assert.equal(e.ended_at, new Date(T0 + 11 * MIN).toISOString());
  assert.equal(e.confidence, "measured");
  assert.match(e.method, /^relay-burst-split15\/lead2\/tail2$/);
});

test("walking away splits the work: a new human turn after the idle cap starts a new row", async () => {
  const r = rig();
  r.call([user("first job", T0)], { from: T0, to: T0 + MIN });
  r.call([user("first job", T0), asst, user("second job", T0 + 40 * MIN)], { from: T0 + 40 * MIN, to: T0 + 41 * MIN });
  await tick();
  assert.equal(r.posted.length, 1, "the first burst closed when the tech came back");
  assert.equal(r.posted[0].human_minutes, 5);   // 1 + 2 + 2
  assert.equal(r.posted[0].evidence.closed_by, "idle gap");
  r.ledger.flushAll();
  await tick();
  assert.equal(r.posted.length, 2);
  assert.match(r.posted[1].note, /^second job/);
});

test("a long tool run does not split a burst - only the technician speaking can", async () => {
  const r = rig();
  r.call([user("rebuild the index", T0)], { from: T0, to: T0 + MIN });
  // tool ran for 10 minutes, then the AI carries on
  r.call([user("rebuild the index", T0), asst, tool], { from: T0 + 11 * MIN, to: T0 + 12 * MIN });
  r.ledger.flushAll();
  await tick();
  assert.equal(r.posted.length, 1);
  assert.equal(r.posted[0].human_minutes, 16, "12 + 2 + 2");
  assert.equal(r.posted[0].evidence.unattended_calls, 0);
});

test("a pi left looping unattended is AI time and money, not the technician's hours", async () => {
  // Seen on prod 2026-11-16: one tool call every 25 minutes from 04:46 to 07:06, nobody typing.
  const r = rig();
  r.call([user("watch the migration", T0)], { from: T0, to: T0 + MIN, cost: 0.01 });
  let h = [user("watch the migration", T0), asst, tool];
  for (let i = 1; i <= 6; i++) {
    r.call(h, { from: T0 + i * 25 * MIN - MIN, to: T0 + i * 25 * MIN, cost: 0.001 });
    h = [...h, asst, tool];
  }
  // Morning: the technician is back.
  r.call([...h, asst, user("ok, what happened?", T0 + 151 * MIN)], { from: T0 + 151 * MIN, to: T0 + 152 * MIN });
  await tick();
  assert.equal(r.posted.length, 1, "the night's loop did not join the evening's work to the morning's");
  const e = r.posted[0];
  assert.equal(e.human_minutes, 19, "credited to one idle cap past the last turn: 15 + 2 + 2");
  assert.equal(e.evidence.unattended_calls, 6);
  assert.equal(e.evidence.cost_usd, 0.016, "the loop's cost stays on the ledger");
  assert.equal(e.evidence.unattended_min, 135);
  assert.equal(e.evidence.closed_by, "idle gap");
});

test("parallel pi windows are separate rows and count in full", async () => {
  const r = rig();
  r.call([user("window A", T0)], { from: T0, to: T0 + 10 * MIN, sid: "A" });
  r.call([user("window B", T0)], { from: T0, to: T0 + 10 * MIN, sid: "B" });
  r.ledger.flushAll();
  await tick();
  assert.equal(r.posted.length, 2);
  assert.equal(r.posted.reduce((a, e) => a + e.human_minutes, 0), 28);
});

test("a delegated specialist's cost lands on the technician's open burst, without adding time", async () => {
  const r = rig();
  r.call([user("audit the firewall rules", T0)], { from: T0, to: T0 + MIN, cost: 0.01 });
  r.call([user("Task: list every NAT rule")], { from: T0 + 2 * MIN, to: T0 + 3 * MIN, cost: 0.2, role: "scout", sid: "" });
  r.ledger.flushAll();
  await tick();
  assert.equal(r.posted.length, 1);
  const e = r.posted[0];
  assert.equal(e.evidence.cost_usd, 0.21);
  assert.equal(e.evidence.cost_by_role.scout, 0.2);
  assert.equal(e.evidence.delegated_calls, 1);
  assert.equal(e.evidence.human_turns, 1);
});

test("specialist work with no open burst is still on the ledger - as cost, with zero human minutes", async () => {
  const r = rig();
  r.call([user("Task: summarise the logs")], { from: T0, to: T0 + MIN, cost: 0.4, role: "researcher", sid: "" });
  r.ledger.flushAll();
  await tick();
  assert.equal(r.posted.length, 1);
  assert.equal(r.posted[0].human_minutes, 0);
  assert.equal(r.posted[0].evidence.cost_usd, 0.4);
});

test("a registered secret typed into the prompt never reaches the ledger", async () => {
  const r = rig({ redact: (s) => s.replaceAll("Hunter2!", "[REDACTED]") });
  r.call([user("log in to the switch with Hunter2! and save", T0)], { from: T0, to: T0 + MIN });
  r.ledger.flushAll();
  await tick();
  const blob = JSON.stringify(r.posted[0]);
  assert.ok(!blob.includes("Hunter2!"));
  assert.match(r.posted[0].note, /\[REDACTED\]/);
});

test("an open burst survives a bridge restart", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "relay-work-"));
  const stateFile = path.join(dir, "relay-work.json");
  try {
    const a = rig({ stateFile });
    a.call([user("migrate the mailbox", T0)], { from: T0, to: T0 + 5 * MIN, cost: 0.1 });
    assert.ok(fs.existsSync(stateFile));
    // restart: a new ledger reads the file and carries on the same burst
    const b = rig({ stateFile });
    b.call([user("migrate the mailbox", T0), asst, user("and the archive", T0 + 8 * MIN)], { from: T0 + 8 * MIN, to: T0 + 9 * MIN, cost: 0.1 });
    b.ledger.flushAll();
    await tick();
    assert.equal(b.posted.length, 1);
    assert.equal(b.posted[0].human_minutes, 13);
    assert.equal(b.posted[0].evidence.cost_usd, 0.2);
    assert.equal(b.posted[0].evidence.human_turns, 2);
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
});

test("a failed post is logged, never thrown into the relay", async () => {
  const logs = [];
  const ledger = makeRelayWorkLedger({ post: async () => { throw new Error("API down"); }, timers: false, now: () => T0 + MIN, log: (...a) => logs.push(a) });
  ledger.observe({ auth, messages: [user("x", T0)], startedAt: T0, cost: 0.01 });
  ledger.flushAll();
  await tick(); await tick();
  assert.ok(logs.some((l) => l[0] === "relay_work_post_failed"));
});

test("pi retrying a failed call re-sends the same message: one turn, not two", async () => {
  const r = rig();
  r.call([user("restart the spooler", T0)], { from: T0, to: T0 + 0.2 * MIN, cost: 0 });
  r.call([user("restart the spooler", T0)], { from: T0 + 0.5 * MIN, to: T0 + MIN, cost: 0.01 });
  r.ledger.flushAll();
  await tick();
  assert.equal(r.posted[0].evidence.human_turns, 1);
  assert.equal(r.posted[0].evidence.model_calls, 2);
  assert.equal(r.posted[0].evidence.prompts.length, 1);
});
