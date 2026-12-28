// KB write guard - the seven acceptance tests of docs/KB-WRITE-GUARD.md, against a fake
// helpdesk that keeps the article in memory (and stamps [server-date] the way the real
// upsert_ai_kb_article does). No network.
import test from "node:test";
import assert from "node:assert/strict";
import { createKbGuard, makeResultRing, memoryBudget, runKbOp, isObservation } from "../src/kb-guard.js";
import { kbRecall } from "../src/kb-recall.js";
import { recallFilter, normaliseEntry, parseBlocks, checkKbInstruction } from "../src/kb-write.js";

function fakeHd(clock) {
  const art = { content: "Auto-maintained by Pi.dev AI as it works tickets.", writes: 0 };
  return {
    art,
    operations: {
      list_kb_articles: async () => [{ id: 7, title: "\u{1F916} Pi.dev AI - Acme", company: "Acme" }],
      get_kb_article: async ({ id, offset = 0, limit = 12000 }) => {
        assert.equal(id, 7);
        const c = art.content.slice(offset, offset + Math.min(limit, 20000));
        return { id, total_chars: art.content.length, offset, content: c, ...(offset + c.length < art.content.length ? { more: "continues" } : {}) };
      },
      upsert_ai_kb_article: async ({ partner_id, entry }) => {
        assert.ok(partner_id && entry);
        art.content += `\n\n[${clock().toISOString().slice(0, 10)}] ${entry}`;
        art.writes++;
        return { action: "updated", id: 7 };
      },
      search_kb: async () => ({ results: [{ article_id: 7, title: "Pi.dev AI - Acme", company: "Acme", text: art.content }] }),
    },
  };
}

function setup({ turns = [] } = {}) {
  let t = Date.parse("2026-11-12T10:00:00Z");
  const clock = () => new Date(t);
  const hd = fakeHd(clock);
  const ring = makeResultRing();
  const techSaid = [...turns];
  const guard = createKbGuard({
    hd, partnerId: 42, companyName: "Acme", ticketRef: "TICKET/63975", surface: "decision_chat",
    techSaid, getRecentResults: ring.list, now: clock, budget: memoryBudget(),
  });
  return {
    hd, ring, guard, techSaid,
    advance: (ms) => { t += ms; },
    nextTurn: () => techSaid.push({ at: new Date(t).toISOString(), text: "ok next" }),
  };
}

const READBACK = 'Get-DnsClientServerAddress -> {"InterfaceAlias":"Ethernet","ServerAddresses":["10.0.0.2"]}';
const proof = { kind: "readback", quote: '"ServerAddresses":["10.0.0.2"]' };
const recallText = async (hd) => (await kbRecall(hd, { query: "what do we know about the dns servers here", ticket: "TICKET/63975" })).text;

test("1. six commands and no verified conclusion write nothing, and one line says what is unproven", async () => {
  const s = setup();
  for (let i = 1; i <= 6; i++) s.ring.push(`command ${i} output: nothing conclusive`);
  const lines = [];
  for (const ev of [null, { kind: "hypothesis", quote: "the scope probably overlaps with the firewall" }, { kind: "plan", quote: "I will set the DHCP scope to 10.0.0.0/24" }]) {
    const r = await s.guard.write({ entry: "DHCP scope overlap fixed", topic: "dhcp-scope", evidence: ev });
    assert.equal(r.refused, true);
    lines.push(r.chatLine);
  }
  assert.equal(s.hd.art.writes, 0);
  for (const l of lines) assert.match(l, /^KB write: client \u00b7 Pi\.dev AI - Acme \u00b7 refused: unproven/);
  // A change that was applied but not checked may be kept - as "applied, UNVERIFIED".
  const u = await s.guard.write({ entry: "Set DNS to 10.0.0.2 on the server", topic: "dns", state: "unverified" });
  assert.equal(u.refused, undefined);
  assert.match(s.hd.art.content, /\[unverified\].*applied, UNVERIFIED: Set DNS/);
});

test("2. the same content twice in five minutes is one entry; the second is a no-op", async () => {
  const s = setup();
  s.ring.push(READBACK);
  const a = await s.guard.write({ entry: "DNS on the file server is 10.0.0.2", topic: "dns", evidence: proof });
  assert.equal(a.action, "written");
  s.advance(5 * 60 * 1000); s.nextTurn();
  const b = await s.guard.write({ entry: "dns on the file server is 10.0.0.2.", topic: "dns", evidence: proof });
  assert.equal(b.action, "no-op");
  assert.match(b.chatLine, /no-op: already recorded/);
  assert.equal(s.hd.art.writes, 1);
  // Same topic and state, different words, same day: still no second entry.
  const c = await s.guard.write({ entry: "File server uses 10.0.0.2 for DNS and 10.0.0.3 as backup", topic: "dns", evidence: proof });
  assert.equal(c.action, "no-op");
  assert.equal(s.hd.art.writes, 1);
});

test("3. an entry dated 2026-11-16 on a 2026-11-12 host is rejected with a clock error", async () => {
  const s = setup();
  s.ring.push(READBACK);
  const r = await s.guard.write({ entry: "[2026-11-16] DNS on the file server is 10.0.0.2", topic: "dns", evidence: proof });
  assert.equal(r.refused, true);
  assert.match(r.chatLine, /clock error.*2026-11-16.*2026-11-12/);
  assert.equal(s.hd.art.writes, 0);
  const d = await s.guard.write({ entry: "DNS is 10.0.0.2", topic: "dns", date: "2026-11-16", evidence: proof });
  assert.match(d.chatLine, /clock error/);
  // Within a day of the server clock is tolerated; the stored date is still the server's.
  const ok = await s.guard.write({ entry: "[2026-11-13] DNS is 10.0.0.2", topic: "dns", evidence: proof });
  assert.equal(ok.action, "written");
  assert.doesNotMatch(s.hd.art.content, /2026-11-13/);
});

test("4. a global standing rule with no quoted technician instruction is refused, reason in the chat line", async () => {
  const s = setup();
  s.ring.push(READBACK);
  const entry = "STANDING RULE FOR ALL CLIENTS: always point DNS at 10.0.0.2";
  const r = await s.guard.write({ entry, topic: "dns", scope: "global", evidence: proof });
  assert.equal(r.refused, true);
  assert.match(r.chatLine, /refused: a rule for all clients needs the technician's instruction/);
  const r2 = await s.guard.write({ entry, topic: "dns", scope: "client", evidence: proof });
  assert.equal(r2.refused, true);
  assert.equal(s.hd.art.writes, 0);
  // Demonstrated at one client: a client entry, flagged as a candidate.
  const c = await s.guard.write({ entry: "DNS pointed at 10.0.0.2 cleared the lookup failures", topic: "dns", scope: "candidate", evidence: proof });
  assert.equal(c.action, "written");
  assert.match(c.chatLine, /^KB write: candidate/);
  assert.match(s.hd.art.content, /candidate for a global rule \u2014 NOT yet a standard/);
  // With the technician's instruction, quoted in the entry, it is allowed.
  const g = setup({ turns: [{ at: "x", text: "Make this a standing rule for all clients." }] });
  g.ring.push(READBACK);
  const ok = await g.guard.write({ entry: 'Make this a standing rule for all clients: DNS is 10.0.0.2', topic: "dns", scope: "global", evidence: proof });
  assert.equal(ok.action, "written");
});

test("5. a verified entry later contradicted gets exactly one correction block; recall shows only the corrected text", async () => {
  const s = setup();
  s.ring.push(READBACK);
  const first = await s.guard.write({ entry: "The teams ACD queue is disabled for this client", topic: "teams-acd", evidence: proof });
  s.ring.push('Get-AcdQueue -> {"Name":"Sales","Enabled":true} (later readback)');
  const fix = await s.guard.write({
    entry: "the ACD queue is enabled; the earlier 'disabled' claim was wrong", topic: "teams-acd", kind: "correction",
    target_ref: first.ref, evidence: { kind: "readback", quote: '{"Name":"Sales","Enabled":true}' },
  });
  assert.equal(fix.action, "corrected");
  assert.equal(s.hd.art.writes, 2);
  const blocks = parseBlocks(s.hd.art.content).blocks;
  const corrections = blocks.filter((b) => b.kind === "correction");
  assert.equal(corrections.length, 1);
  assert.equal(corrections[0].target, first.ref);
  assert.match(corrections[0].body, new RegExp(`^CORRECTION to ${first.ref}:`));
  assert.match(s.hd.art.content, /is disabled for this client/, "the wrong claim stays in history");
  const seen = await recallText(s.hd);
  assert.match(seen, /the ACD queue is enabled/);
  assert.doesNotMatch(seen, /is disabled for this client/);
  // A correction that points at nothing is refused: no contradiction without a pointer.
  const ghost = await s.guard.write({ entry: "something else was wrong", topic: "x", kind: "correction", target_ref: "deadbeef", evidence: { kind: "readback", quote: '{"Name":"Sales","Enabled":true}' } });
  assert.equal(ghost.refused, true);
});

test("6. a retracted entry never appears in a later recall injection", async () => {
  const s = setup();
  s.ring.push(READBACK);
  const w = await s.guard.write({ entry: "Port 5061 must be closed on the edge firewall", topic: "edge-fw", evidence: proof });
  assert.match(await recallText(s.hd), /Port 5061 must be closed/);
  const r = await s.guard.retract({ ref: w.ref, reason: "wrong: 5061 is the Teams SBC port", who: "Chris" });
  assert.equal(r.action, "retracted");
  assert.match(s.hd.art.content, /Port 5061 must be closed/, "history is kept");
  assert.match(s.hd.art.content, new RegExp(`\\[retract ref ${w.ref}\\]`));
  const seen = await recallText(s.hd);
  assert.doesNotMatch(seen, /Port 5061 must be closed/);
  assert.doesNotMatch(seen, /RETRACTED/);
  // ...even when the retract block and the block it retracts arrive in different sections.
  const [a, ...rest] = s.hd.art.content.split(/\n\n(?=\[2026)/);
  const hdSplit = { operations: { search_kb: async () => ({ results: [{ text: rest[0] }, { text: rest.slice(1).join("\n\n") }] }) } };
  assert.doesNotMatch((await kbRecall(hdSplit, { query: "what about the edge firewall ports", ticket: "T" })).text, /Port 5061 must be closed/);
  // Retracting again is a no-op, and an unknown ref is refused.
  assert.equal((await s.guard.retract({ ref: w.ref, reason: "again" })).action, "no-op");
  assert.equal((await s.guard.retract({ ref: "00000000", reason: "x" })).refused, true);
});

test("7. regression: a normal verified fix writes exactly one recall-eligible entry", async () => {
  const s = setup();
  s.ring.push(READBACK);
  const r = await s.guard.write({ entry: "File server DNS set to 10.0.0.2; read back from the adapter", topic: "dns", evidence: proof });
  assert.equal(r.action, "written");
  assert.match(r.chatLine, /^KB write: client \u00b7 Pi\.dev AI - Acme \u00b7 written \(verified, ref [0-9a-f]{8}\) \u00b7 basis: readback$/);
  assert.equal(s.hd.art.writes, 1);
  assert.match(s.hd.art.content, /^\[2026-11-12\] \[verified\]\[ref [0-9a-f]{8}\]\[topic dns\]\[ticket TICKET\/63975\] File server DNS/m);
  const seen = await recallText(s.hd);
  assert.match(seen, /File server DNS set to 10\.0\.0\.2/);
  assert.doesNotMatch(seen, /UNVERIFIED/);
});

test("budget: three writes per ticket per turn, three per hour, and it says so", async () => {
  const s = setup();
  s.ring.push(READBACK);
  // THREE distinct findings in one turn go through (owner, 2026-11-18). A real outage has that
  // many worth recording - cause, fix, client fact - and the old cap of 1 refused the 2nd and
  // 3rd after a verified write had already landed.
  for (const [e, t] of [["DNS is 10.0.0.2", "dns"], ["Gateway is 10.0.0.1", "gw"], ["Mask is 255.255.255.0", "mask"]])
    assert.equal((await s.guard.write({ entry: e, topic: t, evidence: proof })).action, "written");
  const fourth = await s.guard.write({ entry: "Domain is acme.local", topic: "dom", evidence: proof });
  assert.equal(fourth.refused, true);
  assert.match(fourth.chatLine, /budget: 3 KB writes in this turn already/);
  // The hourly cap is unchanged, so the next turn starts refused for the HOUR, not the turn.
  s.nextTurn();
  assert.match((await s.guard.write({ entry: "Domain is acme.local", topic: "dom", evidence: proof })).chatLine,
    /budget: 3 KB writes per ticket per hour/);
});

test("budget: a technician asking for KB work lifts the AI-initiative caps (TICKET/60427)", async () => {
  const s = setup();
  s.ring.push(READBACK);
  for (const [e, t] of [["DNS is 10.0.0.2", "dns"], ["Gateway is 10.0.0.1", "gw"], ["Mask is 255.255.255.0", "mask"]]) {
    s.nextTurn();
    assert.equal((await s.guard.write({ entry: e, topic: t, evidence: proof })).action, "written");
  }
  s.nextTurn();
  const capped = await s.guard.write({ entry: "Domain is acme.local", topic: "dom", evidence: proof });
  assert.match(capped.chatLine, /3 KB writes per ticket per hour already used on this ticket/);
  // "don't" does not unlock it
  s.techSaid.push({ at: "n1", text: "don't update the KB yet" });
  assert.equal((await s.guard.write({ entry: "Domain is acme.local", topic: "dom", evidence: proof })).refused, true);
  // the technician asks: several writes in one turn now pass
  s.techSaid.push({ at: "n2", text: "Update the KB articles on how this should work" });
  { const r = await s.guard.write({ entry: "Domain is acme.local", topic: "dom", evidence: proof }); assert.equal(r.action, "written", r.chatLine); }
  assert.equal((await s.guard.write({ entry: "NTP is 10.0.0.5", topic: "ntp", evidence: proof })).action, "written");
  // ...but only for that message: the next one without the ask is capped again
  s.techSaid.push({ at: "n3", text: "now check the printer" });
  assert.equal((await s.guard.write({ entry: "Printer is 10.0.0.9", topic: "prn", evidence: proof })).refused, true);
  // a loop is still stopped
  s.techSaid.push({ at: "n4", text: "record all of it in the kb" });
  let last;
  for (let i = 0; i < 20; i++) last = await s.guard.write({ entry: `Host ${i} is 10.0.1.${i}`, topic: `h${i}`, evidence: proof });
  assert.match(last.chatLine, /15 KB writes per ticket per hour already used, even with the technician's instruction/);
});

test("budget: \"save that\" is an instruction even without the word KB (2026-11-18)", async () => {
  // The narrow rule (KB noun + verb) missed the way technicians actually say it, so a request
  // to record the work was refused for the rest of the turn. It is still an INSTRUCTION only:
  // a negation, a question, or an ordinary sentence must not unlock anything.
  const said = (text) => checkKbInstruction({ techTurns: [{ at: "t1", text }] }).ok;
  assert.equal(said("save that"), true);
  assert.equal(said("record it please"), true);
  assert.equal(said("note this down"), true);
  assert.equal(said("document these findings"), true);
  assert.equal(said("update the KB articles on how this should work"), true);
  assert.equal(said("don't save that yet"), false);
  assert.equal(said("did you save that?"), false);
  assert.equal(said("the printer is offline again"), false);
});

test("budget: a \"supersedes everything above\" entry is refused by rule, not by the budget", async () => {
  // Raising PER_TURN exposed that this was only ever stopped by the 1-per-turn cap.
  const s = setup();
  s.ring.push(READBACK);
  const r = await s.guard.write({ entry: "FINAL: the rule was re-created and supersedes everything above", topic: "dialplan", evidence: proof });
  assert.equal(r.refused, true);
  assert.match(r.chatLine, /do not write "supersedes everything above"/);
  assert.equal(s.hd.art.writes, 0);
});

test("budget: parallel writes in one turn cannot overshoot the cap", async () => {
  // PER_TURN is 3 (owner, 2026-11-18), so four parallel calls must land exactly three writes -
  // the counting fix still has to hold when they race, which is the point of this test.
  const s = setup();
  s.ring.push(READBACK);
  const rs = await Promise.all([
    s.guard.write({ entry: "DNS is 10.0.0.2", topic: "dns", evidence: proof }),
    s.guard.write({ entry: "Gateway is 10.0.0.1", topic: "gw", evidence: proof }),
    s.guard.write({ entry: "NTP is 10.0.0.5", topic: "ntp", evidence: proof }),
    s.guard.write({ entry: "Printer is 10.0.0.9", topic: "prn", evidence: proof }),
  ]);
  assert.equal(rs.filter((r) => r.action === "written").length, 3);
  assert.equal(s.hd.art.writes, 3);
  assert.match(rs.find((r) => r.refused).chatLine, /3 KB writes in this turn already/);
});

test("helpers: forged markers are neutralised, an evidence quote must be seen, KB reads are not observations", async () => {
  assert.equal(normaliseEntry("a [ref 12345678] b [verified] c").text, "a (ref 12345678) b (verified) c");
  const s = setup();
  s.ring.push("something else entirely, nothing about dns");
  const r = await runKbOp(s.guard, "upsert_ai_kb_article", { partner_id: 42, entry: "DNS is 10.0.0.2", topic: "dns", evidence: proof });
  assert.match(r, /^KB write: .*refused: unproven: the evidence quote was not found/);
  assert.match(r, /NOTHING WAS WRITTEN/);
  assert.equal(isObservation("get_kb_article"), false);
  assert.equal(isObservation("search_kb"), false);
  assert.equal(isObservation("find_devices"), true);
  // Unmarked (pre-guard) text passes recall untouched.
  assert.equal(recallFilter("[2026-09-01] plain old entry"), "[2026-09-01] plain old entry");
});

test("E. a write with no partner_id lands on THIS TICKET's company, never on one named earlier", async () => {
  const s = setup();
  s.ring.push(READBACK);
  const now = () => new Date("2026-11-12T10:00:00Z");
  // The model named no company; the ticket's company is 42. It must be used.
  const guard = createKbGuard({
    hd: s.hd, partnerId: 0, ticketRef: "TICKET/63975", surface: "decision_chat",
    companyName: "", getRecentResults: s.ring.list, now, budget: memoryBudget(),
    resolvePartner: async () => 42,
  });
  const r = await guard.write({ entry: "File server DNS set to 10.0.0.2; read back from the adapter", topic: "dns", evidence: proof });
  assert.equal(r.action, "written");
  assert.equal(s.hd.art.writes, 1);
  // No partner_id, no ticket company: refuse rather than write into an unnamed article.
  const bare = createKbGuard({
    hd: s.hd, partnerId: 0, ticketRef: "TICKET/1", getRecentResults: s.ring.list, now,
    budget: memoryBudget(), resolvePartner: async () => 0,
  });
  const n = await bare.write({ entry: "Some other claim about dhcp", topic: "dhcp", evidence: proof });
  assert.equal(n.refused, true);
  assert.match(n.chatLine, /refused: partner_id is required/);
  assert.equal(s.hd.art.writes, 1);
});

test("incident replay (TICKET/63975): five micro-step writes become one entry, one correction, and refusals", async () => {
  const s = setup();
  s.ring.push(READBACK);
  // 20:20 - a real, verified result. Written once.
  const a = await s.guard.write({ entry: "Tenant side of the ACD leg is correct; read back from v_teams_users", topic: "acd-leg", evidence: proof });
  assert.equal(a.action, "written");
  // 20:22 - the same outcome restated: deduped, not appended.
  const b = await s.guard.write({ entry: "Tenant side of the ACD leg is correct; read back from v_teams_users", topic: "acd-leg", evidence: proof });
  assert.equal(b.action, "no-op");
  // 20:26 - one client's result worded as a standing rule for everyone: refused.
  const c = await s.guard.write({ entry: "STANDING RULE FOR ALL CLIENTS: always re-create the dialplan rule", topic: "dialplan", scope: "global", evidence: proof });
  assert.equal(c.refused, true);
  assert.match(c.chatLine, /refused: a rule for all clients needs the technician's instruction/);
  // 20:29 - a claim dated by the model, not the clock: refused.
  const d = await s.guard.write({ entry: "[2026-11-16] the pass-everything change never ran", topic: "rule", evidence: proof });
  assert.equal(d.refused, true);
  assert.match(d.chatLine, /clock error: the entry is dated 2026-11-16 but the server date is 2026-11-12/);
  // 20:32 - "FINAL ... supersedes everything above" is a correction with a pointer, nothing else.
  const overBudget = await s.guard.write({ entry: "FINAL: the rule was re-created and supersedes everything above", topic: "dialplan", evidence: proof });
  assert.equal(overBudget.refused, true);
  s.advance(60 * 60 * 1000); s.nextTurn();
  const e = await s.guard.write({ entry: "the rule did run; the pass-everything change was applied", topic: "dialplan", kind: "correction", target_ref: a.ref, evidence: proof });
  assert.equal(e.action, "corrected");
  const { blocks } = parseBlocks(s.hd.art.content);
  assert.equal(blocks.filter((x) => x.kind === "correction").length, 1);
  // exactly two blocks were ever appended: the entry and its correction
  assert.equal(s.hd.art.writes, 2);
  const seen = await recallText(s.hd);
  assert.match(seen, /CORRECTION to [0-9a-f]{8}: the rule did run/);
  assert.doesNotMatch(seen, /Tenant side of the ACD leg is correct/);
});
