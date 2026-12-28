// /unguard (guard-bypass.js) and the narrowed PRINTS_SECRET check (credential-command.js).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { makeGuardBypass } from "../src/guard-bypass.js";
import { credentialCommandTool } from "../src/credential-command.js";
import { makeChatCommands } from "../src/chat-commands.js";

// hd = null: a command that passes the text checks stops at "IT Notebook is not available",
// so the reply tells us whether the guard refused it without touching TRMM or the ERP.
async function guardSays(command, guardBypass = null, shell = "powershell") {
  const tool = credentialCommandTool({ hd: null, guardBypass });
  const r = await tool.execute("x", { agent_id: "A", shell, command, company: "C", label: "L" });
  return r.content[0].text;
}
const blocked = (txt) => /^BLOCKED - the command would print or save the password/.test(txt);

test("still refused: printing or writing the expanded password", async () => {
  for (const c of [
    "echo $PI_PASS",
    'printf "%s" "$PI_PASS"',
    "Write-Output $env:PI_PASS",
    "Set-Content -Path C:\\t\\p.txt -Value $env:PI_PASS",
    'Set-Content -Path $f -Value "$env:PI_PASS"',
    '"$PI_PASS" > /tmp/p',
    "$PI_PASS >> /tmp/p",
    '"$env:PI_PASS" | Out-File x',
    "[IO.File]::WriteAllText($f, $env:PI_PASS)",
    "printenv | grep PI_USER",
    "Get-ChildItem env: ; $env:PI_USER",
  ]) assert.ok(blocked(await guardSays(c)), c);
});

test("no longer refused: TICKET/65219 false positives", async () => {
  for (const c of [
    // plink with a later stderr redirect
    "$raw = & $plink -ssh -batch -pw $env:PI_PASS \"$($env:PI_USER)@10.0.0.1\" mca-dump 2>$null",
    'sshpass -p "$PI_PASS" ssh "$PI_USER@10.0.0.1" "cat /var/run/system.cfg" 2>/dev/null > /tmp/out.txt',
    'sshpass -p "$PI_PASS" ssh "$PI_USER@10.0.0.1" info 2>&1',
    // askpass helper whose body is the LITERAL variable name (single quotes: not expanded)
    "Set-Content -Path $ap -Value '@powershell -NoProfile -Command \"[Console]::Out.Write($env:PI_PASS)\"' -Encoding ASCII; ssh $env:PI_USER@10.0.0.1 info 2>&1",
  ]) assert.equal(blocked(await guardSays(c)), false, c);
});

test("TICKET/65219 replay: every refused command now passes the text check", async (t) => {
  const f = "/tmp/s65219_cmds.json";
  if (!existsSync(f)) return t.skip("no local replay file");
  const cmds = JSON.parse(readFileSync(f, "utf8"));
  const still = [];
  for (const c of cmds) if (blocked(await guardSays(c.command))) still.push(c.at);
  assert.deepEqual(still, []);
});

test("the refusal names /unguard only where it exists", async () => {
  assert.doesNotMatch(await guardSays("echo $PI_PASS"), /unguard/);
  const g = makeGuardBypass({ isAdmin: () => false });
  assert.match(await guardSays("echo $PI_PASS", g), /\/unguard/);
});

test("/unguard lifts the check for a Super Admin holding the seat, and only then", async () => {
  let admin = true; let t0 = 1_000_000;
  const logs = []; const notes = [];
  const g = makeGuardBypass({ isAdmin: () => admin, now: () => t0, log: (...a) => logs.push(a.join(" ")), note: (n) => notes.push(n) });
  assert.ok(blocked(await guardSays("echo $PI_PASS", g)), "guarded by default");
  assert.match(g.command("", "Chris"), /LIFTED for 30 min/);
  assert.ok(g.active());
  const r = await guardSays("echo $PI_PASS", g);
  assert.equal(blocked(r), false);
  assert.match(r, /IT Notebook is not available/); // every other check still runs
  // the credential-store block is not lifted
  assert.match(await guardSays("echo $PI_PASS; select * from partner_secure_note", g), /credential store/);
  // the seat passes to a non-admin: not applied
  admin = false;
  assert.equal(g.active(), null);
  assert.ok(blocked(await guardSays("echo $PI_PASS", g)));
  assert.match(g.describe(), /NOT applying now/);
  admin = true;
  // expiry
  t0 += 31 * 60000;
  assert.equal(g.active(), null);
  assert.ok(blocked(await guardSays("echo $PI_PASS", g)));
  // minutes, hours, cap, off
  assert.match(g.command("90", "Chris"), /90 min/);
  assert.match(g.command("2h", "Chris"), /120 min/);
  assert.match(g.command("999", "Chris"), /240 min/);
  assert.match(g.command("banana", "Chris"), /Say "\/unguard"/);
  assert.match(g.command("off", "Chris"), /restored/);
  assert.equal(g.active(), null);
  assert.ok(logs.some((l) => /guard_bypass on/.test(l)) && logs.some((l) => /guard_bypass off/.test(l)));
});

test("chat command: refused with the reason for a non-admin, runs for an admin", () => {
  let admin = false;
  const g = makeGuardBypass({ isAdmin: () => admin });
  const cmds = makeChatCommands({
    actions: {
      unguard: {
        get allowed() { return admin; },
        denied: "Only a Super Admin holding this window can lift the credential guard.",
        run: (arg, who) => g.command(arg, who),
        state: () => (g.active() ? "lifted" : "on"),
      },
    },
  });
  for (const spelling of ["/unguard", "/bypass", "/clear-guard 15"]) {
    const p = cmds.parse(spelling);
    assert.ok(p, spelling);
    const r = cmds.run(p, "tech");
    assert.match(r.reply, /not available to your role.*Super Admin/);
    assert.equal(g.active(), null);
  }
  admin = true;
  const r = cmds.run(cmds.parse("/unguard 15"), "Chris");
  assert.match(r.reply, /LIFTED for 15 min/);
  assert.ok(g.active());
  assert.equal(cmds.spec().find((c) => c.name === "unguard").state, "lifted");
});
