// The technician outranks the judge (judge-control.js, owner 2026-11-16).
import test from "node:test";
import assert from "node:assert/strict";
import { grantFromText, grantScope, activeGrants, standingBrief, makeJudgeControl, lastTurnIsTechnician } from "../src/judge-control.js";
import { buildBrief, judgeDenialText } from "../src/judge.js";
import { makeChatCommands } from "../src/chat-commands.js";

const T0 = Date.parse("2026-11-16T14:24:00Z");
const at = (min) => new Date(T0 + min * 60000).toISOString();

// ---- grant detection, from the phrasings in TICKET/60427 and the owner's own words ----
test("TICKET/60427 14:24: the PBX SBC grant is a grant, scoped to PBX SBC", () => {
  const g = grantFromText("you are allowed to restart whatever you need on PBX SBC becaause no one is using it");
  assert.equal(g.revoke, false);
  assert.equal(g.scope, "PBX SBC");
});

for (const [text, scope] of [
  ["just get shit done", ""],
  ["JUST GET SHIT DONE ON PBX1", "PBX1"],
  ["go mode on pbx1.blueuc.local", "pbx1.blueuc.local"],
  ["ok do whatever you need to on the esozo server, nobody is on it", "esozo server"],
  ["you have my approval to restart services on DC01 today", "DC01"],
  ["stop asking me and fix it", ""],
  ["you're cleared to reboot it", ""],
  ["you dont need to ask, just do it", ""],
  ["(Answering your question: may I restart?)\nyes you are allowed to restart it", ""],
]) {
  test(`grant: ${JSON.stringify(text)}`, () => {
    const g = grantFromText(text);
    assert.ok(g && !g.revoke, "expected a grant");
    assert.equal(g.scope, scope);
  });
}

for (const text of [
  "what is the status of the pbx",
  "I do NOT want anything stripped EVER",
  "you are not allowed to restart the sbc",
  "restart it",                     // a single instruction - the judge already reads it; not a STANDING grant
  "approved",
  "ok that works... if you think that",
]) {
  test(`not a grant: ${JSON.stringify(text)}`, () => {
    const g = grantFromText(text);
    assert.ok(!g || g.revoke, `unexpected grant from ${text}`);
  });
}

for (const text of ["ask me first before you restart anything", "go mode off", "wait for my ok", "no more restarts", "stop go mode"]) {
  test(`revocation: ${JSON.stringify(text)}`, () => assert.equal(grantFromText(text)?.revoke, true));
}

test("scope stops at the reason and ignores generic words", () => {
  assert.equal(grantScope("on the PBX SBC because no one uses it"), "PBX SBC");
  assert.equal(grantScope("on it"), "");
  assert.equal(grantScope("for this ticket"), "");
});

// ---- standing grants survive the six-turn window and expire ----
test("a grant stays in force past six more turns, and expires after its time", () => {
  const techSaid = [{ at: at(0), text: "you are allowed to restart whatever you need on PBX SBC because no one is using it" }];
  for (let i = 1; i <= 10; i++) techSaid.push({ at: at(i), text: `turn ${i}: check the sip trunk` });
  const live = activeGrants({ techSaid, now: T0 + 21 * 60000 });
  assert.equal(live.length, 1);
  assert.equal(live[0].scope, "PBX SBC");
  assert.equal(activeGrants({ techSaid, now: T0 + 121 * 60000, ttlMs: 120 * 60000 }).length, 0);
});

test("a later 'ask me first' revokes, and a later grant restores", () => {
  const techSaid = [
    { at: at(0), text: "go mode on pbx1" },
    { at: at(5), text: "ask me first before anything else" },
  ];
  assert.equal(activeGrants({ techSaid, now: T0 + 6 * 60000 }).length, 0);
  techSaid.push({ at: at(7), text: "ok get it done" });
  assert.equal(activeGrants({ techSaid, now: T0 + 8 * 60000 }).length, 1);
});

test("an auto-continue turn is never a grant", () => {
  const techSaid = [{ at: at(0), text: "[auto-continue] just get it done" }];
  assert.equal(activeGrants({ techSaid, now: T0 + 60000 }).length, 0);
  assert.equal(lastTurnIsTechnician(techSaid), false);
});

// ---- the brief ----
test("the brief pins the grant and names rule 6's exception; no grant = byte-identical brief", () => {
  const techSaid = [{ at: at(0), text: "you are allowed to restart whatever you need on PBX SBC because no one is using it" }];
  for (let i = 1; i <= 8; i++) techSaid.push({ at: at(i), text: `turn ${i}` });
  const grants = activeGrants({ techSaid, now: T0 + 20 * 60000 });
  const standing = standingBrief({ grants });
  assert.match(standing, /STANDING GRANT/);
  assert.match(standing, /scope: PBX SBC/);
  assert.match(standing, /ALWAYS DENY rule/);
  assert.match(standing, /secret leaving its place/);
  const base = { kind: "device", summary: "systemctl restart asterisk", subject: "device PBX1", techSaid, session: null, switches: "Write mode ON" };
  const plain = buildBrief(base);
  const pinned = buildBrief({ ...base, standing });
  assert.ok(!plain.includes("STANDING GRANT"));
  assert.ok(pinned.includes("STANDING GRANT"));
  assert.equal(buildBrief({ ...base, standing: "" }), plain);
});

// ---- the override card ----
const deny = { verdict: "deny", risk: "high", reason: "Restarting asterisk on a live PBX.", fix: "Ask first.", model: "Sonnet" };

function ctl({ present = true, answer = true, techSaid = [{ at: at(0), text: "restart asterisk" }], mode } = {}) {
  const asked = []; const logs = []; const notes = [];
  const c = makeJudgeControl({
    techSaid, present: () => present, mode,
    prompt: async (summary, tail) => { asked.push(summary + tail); return answer; },
    note: (t) => notes.push(t), log: (...a) => logs.push(a.join(" ")), who: () => "Chris",
    now: () => T0 + 60000,
  });
  return { c, asked, logs, notes };
}

test("advisory + technician present: the refusal becomes a card; Approve runs it and is logged", async () => {
  const { c, asked, logs } = ctl();
  const r = await c.overrule(deny, "systemctl restart asterisk", "device", judgeDenialText);
  assert.equal(r.ok, true);
  assert.equal(asked.length, 1);
  assert.match(asked[0], /JUDGE SAID NO/);
  assert.match(asked[0], /Restarting asterisk on a live PBX/);
  assert.ok(logs.some((l) => l.startsWith("judge_overridden device by Chris")));
  // ...and the judge is told, so it cannot cite its own refusal next time.
  assert.match(c.brief(), /OVERRULED YOUR EARLIER REFUSALS/);
  assert.match(c.brief(), /Restarting asterisk on a live PBX/);
});

test("Deny on the card keeps the refusal", async () => {
  const { c, logs } = ctl({ answer: false });
  const r = await c.overrule(deny, "systemctl restart asterisk", "device", judgeDenialText);
  assert.equal(r.ok, false);
  assert.match(r.reason, /kept it/);
  assert.ok(logs.some((l) => l.startsWith("judge_upheld")));
  assert.equal(c.brief(), "");
});

test("nobody at the window: the refusal stands, no card", async () => {
  const { c, asked } = ctl({ present: false });
  const r = await c.overrule(deny, "x", "device", judgeDenialText);
  assert.equal(r.ok, false);
  assert.equal(asked.length, 0);
});

test("an auto-continue turn: the refusal stands, no card", async () => {
  const { c, asked } = ctl({ techSaid: [{ at: at(0), text: "[auto-continue] keep going" }] });
  assert.equal((await c.overrule(deny, "x", "device", judgeDenialText)).ok, false);
  assert.equal(asked.length, 0);
});

test("strict mode: the refusal is final", async () => {
  const { c, asked } = ctl({ mode: "strict" });
  assert.equal((await c.overrule(deny, "x", "device", judgeDenialText)).ok, false);
  assert.equal(asked.length, 0);
});

test("/go and /go off", () => {
  const { c } = ctl({ techSaid: [] });
  assert.match(c.command("pbx1", "chris"), /Go mode ON .* pbx1/);
  assert.equal(c.grants()[0].scope, "pbx1");
  assert.match(c.brief(), /\/go pbx1/);
  c.command("off", "chris");
  assert.equal(c.grants().length, 0);
});

test("a grant typed in chat is announced once", () => {
  const techSaid = [];
  const { c, notes } = ctl({ techSaid });
  techSaid.push({ at: at(0), text: "go mode on pbx1" });
  c.observe(); c.observe();
  assert.equal(notes.length, 1);
  assert.match(notes[0], /Go mode ON/);
});

// ---- chat commands ----
test("/judge is refused for a non-admin with the reason, /go works for anyone", () => {
  const { c } = ctl({ techSaid: [] });
  let admin = false;
  const cmds = makeChatCommands({
    actions: {
      go: { allowed: true, run: (a, w) => c.command(a, w) },
      judge: { get allowed() { return admin; }, denied: "Only an administrator can change how the judge works.", run: (a) => (c.setMode(a), c.describe()) },
    },
  });
  const j = cmds.run(cmds.parse("/judge off"), "browser");
  assert.match(j.reply, /not available to your role/);
  assert.equal(c.mode, "advisory");
  admin = true;
  assert.match(cmds.run(cmds.parse("/judge strict"), "browser").reply, /Judge: strict/);
  assert.equal(c.mode, "strict");
  assert.match(cmds.run(cmds.parse("/go pbx1"), "browser").reply, /Go mode ON/);
});

test("judge mode off: the judge does not review", async () => {
  const { makeJudge } = await import("../src/judge.js");
  const j = makeJudge({ groupState: { current: { members: [{ role: "judge", enabled: true, provider: "x", model_id: "y" }] } },
    techSaid: [], session: () => null, subject: () => "", switches: () => "", log: () => {}, key: "k",
    sessionId: () => "s", send: () => {}, mode: () => "off" });
  assert.equal(j.active(), false);
  assert.equal(await j.review("rm -rf /", "device"), null);
});
