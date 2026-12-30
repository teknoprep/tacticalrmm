// CODING-AUTO SESSION BACKUPS (spec: docs/AUTO.md "Session backups"; shared with the local kit).
//
// Owner: "on coding-auto, when we do mutable actions (PBX, server, ...) we must have backups to
// revert ANY change made during the ENTIRE session. Once a tech says things are good, or the ticket
// is closed because it works, delete the backups the AI made."
//
// This file holds everything that is not wiring:
//   - the LEDGER model (one per chat session; persisted as custom entry "auto-backups" and mirrored
//     into the auto state as `state.backups`);
//   - script builders for Linux (bash) and Windows (PowerShell): take, restore, purge, with a
//     free-space check (refuse when the estimate is > 20% of free space);
//   - presets: fusionpbx, linux-etc, docker-compose, nginx, systemd-unit (Linux), windows-config
//     (Windows). Preset credentials (FusionPBX's own DB login) are read ON THE TARGET by the script
//     and exported to pg_dump only - never passed in, never printed;
//   - MUTATION_HEURISTICS (one editable list) + isMutating(command, os) + targetOf(tool call);
//   - makeBackupManager(): the session_backup tool, the guard on the device run tools, release
//     (grace + /auto keep), revert, purge and the ticket-close sweep - all with injected I/O so
//     the tests drive it on fakes.
//
// Purge deletes ONLY <root>/<session>/<backup-id> after checking the path prefix and that the
// manifest.json in it names this session and this id - in JS before the script is built AND in
// the script on the target.
import crypto from "node:crypto";
import { Type } from "typebox";
import { isAutoGroup } from "./agent-groups.js";
import { SECRETS } from "./secret-store.js";

export const ROOTS = { linux: "/var/backups/pi-auto", windows: "C:\\ProgramData\\pi-auto" };
export const GRACE_MS = 2 * 60_000;
export const SWEEP_MS = 30 * 60_000;
export const STALE_MS = 30 * 86400_000;
export const RESULT_TAG = "PI_AUTO_BACKUP_RESULT";
export const SCRIPT_MARK = "PI_AUTO_BACKUP_SCRIPT";
const MIN_FREE_UNKNOWN = 512 * 1024 * 1024;   // a dump of unknown size needs at least this much free

const SAFE_ID = /^[A-Za-z0-9][\w.-]{0,95}$/;
const clip = (s, n) => String(s ?? "").slice(0, n);

// ------------------------------------------------------------------ mutation heuristics
// ONE editable list (the relay serves it to the local kit: POST /pi/relay/v1/auto/backup-policy).
// `os`: linux | windows | any. Applied per command SEGMENT (split on ; && || | & newlines, quotes
// respected). A segment whose first word is a read-only verb (READONLY_HEADS) is only checked by
// the rules marked `always` (redirects, tee, sed -i, find -delete): the words after `grep` are data.
// `strip_quotes`: the rule runs on the segment with quoted strings blanked (redirect characters
// inside a quoted string are text, not redirects).
export const MUTATION_HEURISTICS = [
  // --- Linux / Unix
  { id: "sed-inplace", os: "linux", always: true, pattern: String.raw`(?<![\w./-])sed\s(?:[^|;&\n]*\s)?(?:-[a-zA-Z]*i[a-zA-Z]*\b|--in-place)` },
  { id: "tee", os: "linux", always: true, pattern: String.raw`(?<![\w./-])tee\s+(?:-[a-z]+\s+)*(?!/tmp/|/var/tmp/|/dev/null|/dev/std)[^\s|;&]` },
  { id: "redirect", os: "linux", always: true, strip_quotes: true, pattern: String.raw`(?:^|[^<>=&\-\d])\d?>>?\s*(?!&|/tmp/|/var/tmp/|/dev/null|/dev/std|\s)[^\s|;&<>()]` },
  // cp/ln/install/rsync change their DESTINATION (the last word); mv/rm/chmod/... change every path.
  { id: "file-dest", os: "linux", pattern: String.raw`(?:^|[\s;&|(])(?:sudo\s+)?(?:cp|ln|rsync)\s+[^;&|\n]*\s(?!-|/tmp/|/var/tmp/)[^\s;&|]+\s*$` },
  { id: "file-op", os: "linux", pattern: String.raw`(?:^|[\s;&|(])(?:sudo\s+)?(?:mv|rm|chmod|chown|chgrp|truncate|shred|unlink)\s+(?:[^;&|\n]*\s)?(?!-|/tmp/|/var/tmp/|[0-7]{3,4}\s|[ugoa]*[-+=][rwxXst]+\s)[^\s;&|]+` },
  { id: "find-delete", os: "linux", always: true, pattern: String.raw`(?<![\w./-])find\s[^;&|\n]*\s(?:-delete\b|-exec(?:dir)?\s+(?:rm|mv|chmod|chown|sed\s+-i)\b)` },
  { id: "systemctl", os: "linux", pattern: String.raw`(?<![\w./-])systemctl\s+(?:--?[\w-]+\s+)*(?:restart|reload|enable|disable|stop|start|mask|unmask|daemon-reload|edit|kill|try-restart|reload-or-restart|set-property|isolate)\b` },
  { id: "service", os: "linux", pattern: String.raw`(?<![\w./-])service\s+\S+\s+(?:restart|reload|stop|start|force-reload)\b` },
  { id: "packages", os: "linux", pattern: String.raw`(?<![\w./-])(?:(?:apt|apt-get|aptitude)\s+(?:-\S+\s+)*(?:install|remove|purge|upgrade|dist-upgrade|full-upgrade|autoremove|reinstall)|(?:dnf|yum|zypper)\s+(?:-\S+\s+)*(?:install|remove|erase|upgrade|update|reinstall|downgrade)|dpkg\s+(?:-\S+\s+)*(?:-i|-r|-P|--install|--remove|--purge)|snap\s+(?:install|remove|refresh)|pip3?\s+(?:install|uninstall))\b` },
  { id: "sql-write", os: "any", pattern: String.raw`(?<![\w./-])(?:psql|mysql|mariadb|sqlite3)\b[\s\S]*\b(?:UPDATE|INSERT|DELETE|ALTER|DROP|TRUNCATE|CREATE|GRANT|REVOKE|REPLACE)\b`, flags: "i" },
  { id: "db-restore", os: "any", pattern: String.raw`(?<![\w./-])(?:pg_restore|mysqlimport)\b|(?<![\w./-])(?:psql|mysql|mariadb)\b[^|;&\n]*<\s*\S` },
  { id: "fs_cli", os: "linux", pattern: String.raw`(?<![\w./-])fs_cli\b[\s\S]*\b(?:reload\w*|unload|load|restart|shutdown|hupall|uuid_kill|killgw|rescan|flush_inbound_reg)\b` },
  { id: "docker", os: "any", pattern: String.raw`(?<![\w./-])docker(?:-compose|\s+compose)?\s+(?:(?:-f|--file|-p|--project-name|--env-file)\s+\S+\s+)*(?:up|down|restart|rm|rmi|stop|kill|start|create|run|pull|build|prune|(?:system|volume|network|image|container)\s+(?:prune|rm))\b` },
  { id: "power", os: "linux", pattern: String.raw`(?:^|[\s;&|])(?:sudo\s+)?(?:reboot|poweroff|halt|shutdown|init\s+[06])\b` },
  { id: "process-kill", os: "linux", pattern: String.raw`(?:^|[\s;&|])(?:sudo\s+)?(?:kill|pkill|killall)\s` },
  { id: "accounts", os: "linux", pattern: String.raw`(?<![\w./-])(?:useradd|userdel|usermod|groupadd|groupdel|gpasswd|passwd|chpasswd)\b` },
  { id: "firewall", os: "linux", pattern: String.raw`(?<![\w./-])(?:iptables|ip6tables)\s+[^;&|\n]*-[AIDFRXNP]\b|(?<![\w./-])ufw\s+(?:allow|deny|delete|enable|disable|reset|reject|limit)\b|(?<![\w./-])nft\s+(?:add|delete|flush|insert|replace)\b|(?<![\w./-])firewall-cmd\b[^;&|\n]*--(?:add|remove|reload)` },
  { id: "crontab", os: "linux", pattern: String.raw`(?<![\w./-])crontab\s+(?:-[er]\b|(?!-l\b)[^\s-])` },
  { id: "mount", os: "linux", pattern: String.raw`(?:^|[\s;&|])(?:sudo\s+)?(?:mount|umount)\s+(?!-l\b)\S` },
  { id: "extract", os: "linux", pattern: String.raw`(?<![\w./-])tar\s+(?:-?[a-zA-Z]*x[a-zA-Z]*\b|[^;&|\n]*--extract)|(?<![\w./-])unzip\s` },
  { id: "download-to", os: "linux", pattern: String.raw`(?<![\w./-])(?:curl|wget)\b[^;&|\n]*\s(?:-o|-O|--output|--output-document)\s*(?!/tmp/|/var/tmp/|/dev/null|-\s)[^\s;&|]` },
  { id: "web-reload", os: "linux", pattern: String.raw`(?<![\w./-])(?:nginx\s+-s\s+(?:reload|stop|quit)|apachectl\s+(?:restart|graceful|stop|start)|a2(?:en|dis)(?:mod|site|conf))\b` },
  // --- Windows (PowerShell / cmd)
  { id: "ps-verb", os: "windows", pattern: String.raw`(?<![\w./-])(?:Set|New|Remove|Rename|Move|Restart|Stop|Install|Uninstall|Enable|Disable|Clear|Register|Unregister|Reset|Grant|Revoke|Suspend|Resume|Mount|Dismount|Format|Initialize|Resize|Repair|Add|Update|Import|Publish|Unblock)-(?!(?:Location|Variable|StrictMode|Object|TimeSpan|Host|Member|Type|Alias|PSDebug|PSBreakpoint|PSSession|CimSession|Guid|PSReadLineOption|Module|Csv|Clixml|LocalizedData|PowerShellDataFile|Help|FormatData|TypeData|Transcript|Content(?=\s+-Path\s+['"]?\$env:TE?MP))\b)[A-Za-z]\w*`, flags: "i" },
  { id: "ps-copy-start", os: "windows", pattern: String.raw`(?<![\w./-])(?:Copy-Item|Start-Service|Start-Process|Invoke-WmiMethod|Invoke-CimMethod|Out-File\s+(?:-FilePath\s+)?['"]?(?!\$env:TE?MP|C:\\Windows\\Temp)\S)`, flags: "i" },
  { id: "ps-redirect", os: "windows", always: true, strip_quotes: true, pattern: String.raw`(?:^|[^<>=&\-\d])\d?>>?\s*(?!&|\$null|\$env:TE?MP|C:\\Windows\\Temp|NUL\b|\s)[^\s|;&<>()]`, flags: "i" },
  { id: "reg", os: "windows", pattern: String.raw`(?<![\w./-])reg(?:\.exe)?\s+(?:add|delete|import|copy|restore|load|unload)\b`, flags: "i" },
  { id: "netsh", os: "windows", pattern: String.raw`(?<![\w./-])netsh\b[^;&|\n]*\s(?:set|add|delete|reset)\b`, flags: "i" },
  { id: "sc-net", os: "windows", pattern: String.raw`(?<![\w./-])sc(?:\.exe)?\s+(?:\\\\\S+\s+)?(?:stop|start|config|delete|create|failure|pause|continue)\b|(?<![\w./-])net\s+(?:stop|start|pause|continue)\b|(?<![\w./-])net\s+(?:user|localgroup|share|use)\b[^;&|\n]*\/(?:add|delete|active)`, flags: "i" },
  { id: "cmd-file", os: "windows", pattern: String.raw`(?:^|[\s;&|(])(?:del|erase|rd|rmdir|ren|rename|xcopy|robocopy|mklink|attrib|copy|move|icacls|takeown|cacls)\s`, flags: "i" },
  { id: "installers", os: "windows", pattern: String.raw`(?<![\w./-])(?:msiexec(?:\.exe)?\s+[^;&|\n]*\/[ixfu]\b|winget\s+(?:install|uninstall|upgrade)|choco\s+(?:install|uninstall|upgrade)|dism(?:\.exe)?\s+[^;&|\n]*\/(?:enable|disable|add|remove)-|wusa\s)`, flags: "i" },
  { id: "win-system", os: "windows", pattern: String.raw`(?<![\w./-])(?:shutdown(?:\.exe)?\s+\/[rsp]|bcdedit\s+\/(?:set|delete|create)|schtasks\s+\/(?:create|delete|change|run|end)|wmic\b[^;&|\n]*\s(?:call|delete|set)\b|ipconfig\s+\/(?:release|renew)|taskkill\s|appcmd(?:\.exe)?\s+(?:add|delete|set|stop|start|recycle)|gpupdate\b|w32tm\s+\/(?:config|resync|register|unregister))`, flags: "i" },
  // --- ERP (the local kit's ERP tools; the bridge's ERP writes go through helpdesk_call)
  // ticket-write: only the subcommands that write something other than an internal note (show/note are fine).
  { id: "erp-ticket-write", os: "any", pattern: String.raw`(?<![\w./-])ticket-write\s+(?:--\S+\s+)*(?:reply|log-time|tag-needs-input)\b(?![^;&|\n]*\s--(?:dry-run|check)\b)` },
  { id: "erp-odoo-write", os: "any", pattern: String.raw`(?:odoo(?:-bin)?\s+shell|execute_kw|/jsonrpc|/web/dataset)[\s\S]*(?:\.(?:write|create|unlink)\s*\(|['"](?:write|create|unlink)['"])` },
];

// The first word of a segment that only reads. Escapes (redirects, tee, sed -i, find -delete) are
// caught by the `always` rules.
export const READONLY_HEADS = {
  linux: String.raw`^(?:sudo\s+)?(?:grep|egrep|fgrep|zgrep|rg|ag|awk|sed|cat|bat|tail|head|less|more|wc|sort|uniq|cut|tr|jq|column|ls|ll|stat|df|du|find|file|strings|md5sum|sha\d*sum|zcat|zless|journalctl|echo|printf|which|type|whoami|id|uname|hostname|date|uptime|free|ps|top|ss|netstat|ip\s+(?:a|addr|r|route|link)\b|lsblk|blkid|dig|nslookup|host|ping|getent|test|\[)\b`,
  windows: String.raw`^(?:Get|Select|Format|Measure|Sort|Test|Where|Compare|Resolve|Find|Search|ConvertTo|ConvertFrom|Out-String|Write-(?:Host|Output|Verbose))\b|^(?:findstr|type|dir|echo|where|whoami|hostname|ping|nslookup|tracert|systeminfo|tasklist|query)\b`,
};

const compiled = MUTATION_HEURISTICS.map((h) => ({ ...h, re: new RegExp(h.pattern, h.flags || "") }));
const headRe = { linux: new RegExp(READONLY_HEADS.linux, "i"), windows: new RegExp(READONLY_HEADS.windows, "i") };

/** Split a command into segments on ; && || | & and newlines, respecting quotes. */
export function segments(command) {
  const s = String(command ?? "");
  const out = [];
  let cur = "", q = "";
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (q) {
      cur += c;
      if (c === "\\" && q === '"' && i + 1 < s.length) { cur += s[++i]; continue; }
      if (c === q) q = "";
      continue;
    }
    if (c === "'" || c === '"') { q = c; cur += c; continue; }
    if (c === "\\" && i + 1 < s.length) { cur += c + s[++i]; continue; }
    // `2>&1` and `>&2` are redirects, not separators.
    if (c === "&" && (s[i - 1] === ">" || s[i - 1] === "<")) { cur += c; continue; }
    if (c === ";" || c === "\n" || c === "|" || c === "&") {
      if (cur.trim()) out.push(cur.trim());
      cur = "";
      if ((c === "|" || c === "&") && s[i + 1] === c) i++;
      continue;
    }
    cur += c;
  }
  if (cur.trim()) out.push(cur.trim());
  return out;
}

const blankQuotes = (seg) => seg.replace(/'[^']*'|"(?:[^"\\]|\\.)*"/g, (m) => m[0] + " ".repeat(Math.max(0, m.length - 2)) + m[0]);

/** sha256 of a script, the key of a manager's set of scripts it generated itself. */
export const scriptHash = (s) => crypto.createHash("sha256").update(String(s ?? "")).digest("hex");

/**
 * Is this command EXACTLY a script the bridge generated (its hash is in `generated`, the manager's
 * per-session set)? A `# PI_AUTO_BACKUP_SCRIPT` marker or an `auto-backup` prefix proves nothing:
 * the model can write either in front of any command.
 */
export function isBackupTool(command, generated = null) {
  return !!(generated && typeof generated.has === "function" && generated.has(scriptHash(command)));
}

// ------------------------------------------------------------------ secrets in commands
// A dump command / label is stored in the ledger, the manifest on the target, the ticket note and
// list output. Registered secret values (SECRETS) and these inline patterns are redacted first, and a
// dump whose command carries one is refused (read the credentials ON THE TARGET, like fusionpbx).
// A value that is a shell reference ($VAR, $(...)) or (for the key=value rules) a path is not a
// secret and is left alone.
const SECRET_VALUE = String.raw`("[^"]*"|'[^']*'|[^\s;&|,]+)`;
const INLINE_SECRET_RULES = [
  // scheme://user:password@host
  { re: /(\b[a-z][\w+.-]*:\/\/[^\s:@\/]+:)([^\s@\/]+)(@)/gi, val: 2 },
  // PGPASSWORD=x, MYSQL_PWD=x, API_TOKEN=x, DB_PASSWORD=x ...
  { re: new RegExp(String.raw`(\b(?:PGPASSWORD|MYSQL_PWD|[A-Za-z_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY))\s*=\s*)` + SECRET_VALUE, "gi"), val: 2, skipPath: true },
  // --password x, --password=x, -Password x, --pass x
  { re: new RegExp(String.raw`((?:^|\s)--?pass(?:word)?(?:=|\s+))` + SECRET_VALUE, "gi"), val: 2, skipPath: true },
  // Authorization: Bearer x
  { re: /(\bBearer\s+)([A-Za-z0-9._~+\/=-]{4,})/gi, val: 2 },
  // password=x, pwd: x, token=x, key=x, secret=x, api_key=x (URLs, JSON-ish, config strings)
  { re: new RegExp(String.raw`(\b(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|key)["']?\s*[=:]\s*)` + SECRET_VALUE, "gi"), val: 2, skipPath: true },
  // mysql/mysqldump/mariadb/sshpass -p<password> (attached)
  { re: /(\b(?:mysql\w*|mariadb[\w-]*|sshpass)\b[^|;&\n]*?\s-p)([^\s;&|]+)/g, val: 2 },
];

/** Redact registered secret values and inline secret patterns (password=, -p<x>, PGPASSWORD=, --password, Bearer, key=, token=). */
export function redactCommand(text) {
  let out = String(text ?? "");
  try { out = SECRETS.redact(out); } catch { /* registry unavailable: patterns still apply */ }
  for (const r of INLINE_SECRET_RULES) {
    out = out.replace(r.re, (m, pre, val, post = "") => {
      const v = String(val ?? "").replace(/^["']|["']$/g, "");
      if (!v || v.startsWith("$") || v.includes("[REDACTED") || (r.skipPath && /^[\/~]/.test(v))) return m;
      return `${pre}[REDACTED]${typeof post === "string" ? post : ""}`;
    });
  }
  return out;
}

/** Does this text carry an inline secret (a registered value or one of the patterns)? */
export const hasInlineSecret = (text) => redactCommand(text) !== String(text ?? "");

/**
 * Does this command change the system? os: "linux" | "windows" | null/"any" (both rule sets).
 * Returns { rule, match } or null. Read-only commands return null.
 */
export function isMutating(command, os = null) {
  const cmd = String(command ?? "");
  if (!cmd.trim()) return null;
  const oses = os === "linux" || os === "windows" ? [os] : ["linux", "windows"];
  // Whole-command rules first (they span segments: `psql <<EOF ... UPDATE ...`).
  for (const r of compiled) {
    if (r.id !== "sql-write" && r.id !== "erp-odoo-write") continue;
    const m = cmd.match(r.re);
    if (m) return { rule: r.id, match: clip(m[0], 120) };
  }
  for (const seg of segments(cmd)) {
    for (const o of oses) {
      const ro = headRe[o].test(seg);
      for (const r of compiled) {
        if (r.os !== o && r.os !== "any") continue;
        // OS unknown (local kit): a POSIX redirect to /tmp is not a Windows redirect.
        if (oses.length > 1 && r.id === "ps-redirect") continue;
        if (ro && !r.always) continue;
        const m = (r.strip_quotes ? blankQuotes(seg) : seg).match(r.re);
        if (m) return { rule: r.id, match: clip(m[0].trim(), 120) };
      }
    }
  }
  return null;
}

/** Which backup to suggest for a mutating command. */
function suggestPreset(command, os) {
  const c = String(command || "");
  if (os === "windows") return /\breg(?:\.exe)?\s|Set-ItemProperty|New-ItemProperty|Remove-ItemProperty/i.test(c) ? "windows-config" : "path";
  if (/fs_cli|fusionpbx|freeswitch/i.test(c)) return "fusionpbx";
  if (/\bdocker\b/.test(c)) return "docker-compose";
  if (/\bnginx\b/.test(c)) return "nginx";
  if (/\/etc\//.test(c)) return "path";
  return "linux-etc";
}

/**
 * The target a tool call changes, or null when it changes nothing remote.
 * Bridge tools: run_command_on_device (ctx.machines from buildTools), run_device_command
 * (agent_id + shell). Local kit: bash commands through `trmm-cmd <host>`, `ssh <alias>`,
 * `docker exec <container>`; anything else is `local`.
 */
// Device tools that change the device whatever their arguments say (the guard needs a backup first).
// value: the rule name reported in the block.
export const ALWAYS_MUTATING_TOOLS = {
  run_script_on_device: "library-script",
  kill_process: "process-kill",
  reboot_device: "power",
  schedule_action: "scheduled-action",
};
/** Every device tool the guard wraps in an auto group. */
export const GUARDED_TOOLS = ["run_command_on_device", "run_device_command", "run_device_command_with_credential", ...Object.keys(ALWAYS_MUTATING_TOOLS)];

const shellOs = (shell, dflt = "powershell") => {
  const sh = String(shell || dflt).toLowerCase();
  return sh === "bash" || sh === "/bin/bash" || sh === "sh" ? "linux" : "windows";
};

export function targetOf(call, { machines = [] } = {}) {
  const name = String(call?.name || call?.toolName || "");
  const a = call?.args || call?.arguments || call?.input || {};
  const pick = () => {
    const want = String(a.machine || "").trim().toLowerCase();
    const m = (want ? machines.find((x) => String(x.label || x.hostname || "").toLowerCase() === want || String(x.agentId) === a.machine) : null) || machines[0];
    if (!m) return null;
    const host = m.label || m.hostname || m.agentId;
    return { target: `trmm:${host}`, agent_id: String(m.agentId || ""), host, os: m.plat === "windows" ? "windows" : "linux", machine: m.label || "" };
  };
  if (name === "run_command_on_device") {
    const m = pick();
    return m ? { ...m, command: String(a.command || "") } : null;
  }
  if (name === "run_device_command" || name === "run_device_command_with_credential") {
    const id = String(a.agent_id || "").trim();
    if (!id) return null;
    return { target: `trmm:${id}`, agent_id: id, host: "", os: shellOs(a.shell, name === "run_device_command" ? "powershell" : "bash"), machine: "", command: String(a.command || "") };
  }
  if (ALWAYS_MUTATING_TOOLS[name]) {
    if (name === "schedule_action" && a.allow_mutating === false) return null;
    const what = name === "run_script_on_device" ? `library script #${a.script_id ?? "?"}` : name === "kill_process" ? `kill PID ${a.pid ?? "?"}` : name === "reboot_device" ? "reboot" : `scheduled: ${clip(a.action, 100)}`;
    const id = String(a.agent_id || "").trim();
    const m = id ? { target: `trmm:${id}`, agent_id: id, host: "", os: null, machine: "" } : pick();
    return m ? { ...m, command: what, always: ALWAYS_MUTATING_TOOLS[name] } : null;
  }
  if (name === "bash" || name === "shell" || name === "powershell") {
    const c = String(a.command || "");
    let m = /(?:^|[\s;&|(])trmm-cmd\s+(?:-\S+\s+)*([\w.-]+)/.exec(c);
    if (m) return { target: `trmm:${m[1]}`, agent_id: "", host: m[1], os: null, machine: "", command: c };
    m = /(?:^|[\s;&|(])ssh((?:\s+-[46AaCfGgKkMNnqsTtVvXxYy]+|\s+-[bcDEeFIiJLlmOopQRSWw]\s*\S+)*)\s+([^\s-]\S*)/.exec(c);
    if (m) { const alias = m[2].replace(/^[^@]*@/, ""); return { target: `ssh:${alias}`, agent_id: "", host: alias, os: "linux", machine: "", command: c }; }
    return { target: "local", agent_id: "", host: "", os: name === "powershell" ? "windows" : "linux", machine: "", command: c };
  }
  return null;
}

// ------------------------------------------------------------------ ledger
export function newLedger(session, ticket = null) {
  if (!SAFE_ID.test(String(session || ""))) throw new Error("bad session id");
  return { v: 1, session: String(session), ticket: ticket ? String(ticket) : null, entries: [] };
}

export function normaliseLedger(l, session, ticket = null) {
  const base = newLedger(session, ticket);
  if (!l || typeof l !== "object" || l.session !== base.session) return base;
  base.entries = (Array.isArray(l.entries) ? l.entries : []).filter((e) => e && SAFE_ID.test(String(e.id || "")) && e.session === base.session);
  base.ticket = base.ticket || l.ticket || null;
  return base;
}

export function newBackupId(now = new Date()) {
  const ts = now.toISOString().replace(/[-:T]/g, "").slice(0, 14);
  return `b${ts}-${crypto.randomBytes(3).toString("hex")}`;
}

const lc = (s) => String(s || "").trim().toLowerCase();
/** Every name an entry answers to: its target, trmm:<agent id>, trmm:<host>. */
function namesOf(e) {
  const n = new Set([lc(e.target)]);
  if (e.agent_id) n.add(`trmm:${lc(e.agent_id)}`);
  if (e.host) n.add(`trmm:${lc(e.host)}`);
  return n;
}
export const live = (e) => e && e.status !== "purged";

/** Is `target` (string, or {target, agent_id, host}) covered by a live backup in this ledger? */
export function covers(entries, target) {
  const want = typeof target === "string" ? [lc(target)] : [lc(target?.target), target?.agent_id ? `trmm:${lc(target.agent_id)}` : "", target?.host ? `trmm:${lc(target.host)}` : ""].filter(Boolean);
  return (entries || []).some((e) => live(e) && want.some((w) => namesOf(e).has(w)));
}

function specKey(kind, spec) {
  return `${kind}:${spec.preset || ""}:${JSON.stringify([spec.paths || [], spec.keys || [], spec.dir || "", spec.name || "", spec.command || ""])}`;
}

/** Short summary for the supervisor / judge prompts (never output, never secrets). */
export function ledgerSummary(ledger) {
  const es = (ledger?.entries || []);
  if (!es.length) return "SESSION BACKUPS: none yet. Every yellow change to a device needs a session_backup of that target first.";
  return "SESSION BACKUPS (id target kind what status):\n" + es.map((e) =>
    `- ${e.id} ${e.target} ${e.kind}${e.spec?.preset ? `:${e.spec.preset}` : ""} ${clip(describeSpec(e), 120)} ${e.baseline ? "baseline" : "checkpoint"} ${e.status}`).join("\n");
}

export function describeSpec(e) {
  const s = e.spec || {};
  if (e.kind === "path") return (s.paths || []).join(", ");
  if (e.kind === "dump") return `dump: ${clip(redactCommand(s.command), 80)}`;
  if (e.kind === "preset") return [s.preset, s.dir, s.name, ...(s.keys || []), ...(s.paths || [])].filter(Boolean).join(" ");
  return "";
}

// ------------------------------------------------------------------ spec validation
export const PRESETS = {
  linux: ["fusionpbx", "linux-etc", "docker-compose", "nginx", "systemd-unit"],
  windows: ["windows-config"],
};
const BAD_LINUX_ROOTS = /^\/(?:proc|sys|dev|run)(?:\/|$)/;
const REG_KEY = /^(?:HKLM|HKCU|HKCR|HKU|HKCC|HKEY_LOCAL_MACHINE|HKEY_CURRENT_USER|HKEY_CLASSES_ROOT|HKEY_USERS|HKEY_CURRENT_CONFIG)\\[^"\r\n\0]{1,250}$/i;

function cleanPaths(paths, os) {
  const list = (Array.isArray(paths) ? paths : paths ? [paths] : []).map((p) => String(p).trim()).filter(Boolean);
  if (list.length > 20) throw new Error("at most 20 paths per backup");
  for (const p of list) {
    if (/[\0\r\n]/.test(p)) throw new Error(`bad path: ${clip(p, 80)}`);
    if (os === "windows") {
      if (!/^[A-Za-z]:\\/.test(p) || /["`$]/.test(p)) throw new Error(`Windows paths must be absolute (C:\\...) without quotes or $: ${clip(p, 80)}`);
    } else {
      if (!p.startsWith("/") || p === "/" || BAD_LINUX_ROOTS.test(p) || /(^|\/)\.\.(\/|$)/.test(p)) throw new Error(`Linux paths must be absolute, not / or /proc|/sys|/dev|/run, no '..': ${clip(p, 80)}`);
    }
  }
  return list.map((p) => (os === "windows" ? p.replace(/\\+$/, "") : p.replace(/\/+$/, "")));
}

/** Validate and normalise what the model asked to back up. Throws a model-readable error. */
// A model-supplied restore command is never accepted (it would run unreviewed on a revert): restores
// are generated by code from the entry's kind/spec/location, and a dump is restored by hand.
export function normaliseSpec({ kind, os, preset = "", paths = [], command = "", dir = "", name = "", keys = [] }) {
  if (os !== "linux" && os !== "windows") throw new Error("os must be linux or windows");
  if (kind === "path") {
    const p = cleanPaths(paths, os);
    if (!p.length) throw new Error("kind=path needs paths");
    return { kind, spec: { paths: p } };
  }
  if (kind === "dump") {
    const c = String(command || "").trim();
    if (!c || c.length > 2000 || /[\0]/.test(c)) throw new Error("kind=dump needs command (its stdout is saved), max 2000 chars");
    if (hasInlineSecret(c)) {
      throw new Error("kind=dump command contains an inline secret (password/token/key in the command). It would be stored in the " +
        "ledger, the manifest and the ticket note. Read the credentials ON THE TARGET inside the command instead - e.g. " +
        "PGPASSWORD=$(sed -n 's/^password=//p' /etc/app/db.conf) pg_dump ..., mysqldump --defaults-file=/etc/mysql/debian.cnf ..., " +
        "or use a preset (fusionpbx reads FusionPBX's own login on the target).");
    }
    const hit = isMutating(c, os);
    if (hit) throw new Error(`kind=dump command must only READ (its stdout is saved); it matched the mutation rule ${hit.rule} ("${hit.match}")`);
    return { kind, spec: { command: c } };
  }
  if (kind === "preset") {
    const pr = String(preset || "").trim();
    if (!PRESETS[os].includes(pr)) throw new Error(`preset must be one of ${PRESETS[os].join(", ")} on ${os}`);
    if (pr === "docker-compose") {
      const d = cleanPaths([dir], os);
      if (d.length !== 1) throw new Error("preset docker-compose needs dir (the compose project directory)");
      return { kind, spec: { preset: pr, dir: d[0], paths: d } };
    }
    if (pr === "systemd-unit") {
      const n = String(name || "").trim();
      if (!/^[\w@.:-]{1,120}$/.test(n)) throw new Error("preset systemd-unit needs name (the unit, e.g. nginx.service)");
      return { kind, spec: { preset: pr, name: n, paths: [`/etc/systemd/system/${n}`, `/etc/systemd/system/${n}.d`] } };
    }
    if (pr === "windows-config") {
      const k = (Array.isArray(keys) ? keys : keys ? [keys] : []).map((x) => String(x).trim()).filter(Boolean);
      for (const x of k) if (!REG_KEY.test(x)) throw new Error(`bad registry key: ${clip(x, 80)}`);
      const p = cleanPaths(paths, os);
      if (!k.length && !p.length) throw new Error("preset windows-config needs keys (registry keys) and/or paths");
      return { kind, spec: { preset: pr, keys: k, paths: p } };
    }
    if (pr === "linux-etc") return { kind, spec: { preset: pr, paths: ["/etc"] } };
    if (pr === "nginx") return { kind, spec: { preset: pr, paths: ["/etc/nginx"] } };
    if (pr === "fusionpbx") return { kind, spec: { preset: pr, paths: ["/etc/freeswitch", "/etc/fusionpbx"] } };
  }
  throw new Error("kind must be path, dump or preset");
}

// ------------------------------------------------------------------ script helpers
export const shq = (s) => `'${String(s).replace(/'/g, `'\\''`)}'`;
export const psq = (s) => `'${String(s).replace(/'/g, "''")}'`;

function checkIds(session, id) {
  if (!SAFE_ID.test(String(session || ""))) throw new Error("bad session id");
  if (!SAFE_ID.test(String(id || ""))) throw new Error("bad backup id");
}
export function locationFor(os, session, id) {
  checkIds(session, id);
  return os === "windows" ? `${ROOTS.windows}\\${session}\\${id}` : `${ROOTS.linux}/${session}/${id}`;
}

/** A spec without fields that are never stored (a legacy model-supplied restore_command). */
function specForStorage(spec) {
  const { restore_command: _drop, ...rest } = spec || {};
  return rest;
}

/** Can this entry be restored by a script generated from its kind/spec? (A dump cannot: manual restore.) */
export const canRestore = (e) => !!e && e.kind !== "dump" && (e.kind === "path" || e.kind === "preset");

/** The manifest fields known before the backup runs (bytes/sha256 are added on the target). */
function manifestHead(e) {
  const head = JSON.stringify({ v: 1, session: e.session, id: e.id, target: e.target, os: e.os, kind: e.kind,
    spec: { ...specForStorage(e.spec), ...(e.spec?.command ? { command: clip(redactCommand(e.spec.command), 500) } : {}) }, label: clip(redactCommand(e.label), 200), created_at: e.created_at, baseline: !!e.baseline });
  return head.slice(0, -1);  // without the closing brace
}

const LINUX_PRELUDE = (e, op) => [
  "#!/bin/bash",
  `# ${SCRIPT_MARK} ${op} ${e.id}`,
  "set -u",
  "umask 077",
  `ROOT=${shq(ROOTS.linux)}`,
  `SES=${shq(e.session)}`,
  `BID=${shq(e.id)}`,
  'DIR="$ROOT/$SES/$BID"',
  // A take that fails after creating its dir removes the partial dir (CLEAN=1 is set only by take).
  `fail(){ [ -n "\${CLEAN:-}" ] && rm -rf --one-file-system -- "$DIR"; printf '${RESULT_TAG} {"ok":false,"id":"%s","error":"%s"}\\n' "$BID" "$1"; exit 1; }`,
  '[ "$(id -u)" = 0 ] || fail "must run as root"',
  'TAROPT=(--xattrs --acls --numeric-owner); tar --help 2>/dev/null | grep -q -- --acls || TAROPT=(--numeric-owner)',
];

const LINUX_FREE = [
  'check_free(){ local est="${1:-0}" min="${2:-0}" free',
  '  free=$(df -PB1 "$ROOT" 2>/dev/null | awk \'NR==2{print $4}\')',
  '  [ -n "$free" ] || fail "cannot read free space on $ROOT"',
  '  if [ "$est" -gt 0 ] && [ $((est * 5)) -gt "$free" ]; then fail "estimate $est bytes is more than 20% of the $free bytes free on $ROOT"; fi',
  '  [ "$free" -ge "$min" ] || fail "less than $min bytes free on $ROOT"',
  "}",
];

// FusionPBX's own DB login, read on the target. Never echoed: only exported for pg_dump/pg_restore.
const LINUX_FUSION_CREDS = [
  "CONF=/etc/fusionpbx/config.conf; PHPCONF=/etc/fusionpbx/config.php",
  String.raw`cfg(){ sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$CONF" 2>/dev/null | head -n1 | tr -d '\r'; }`,
  String.raw`phpv(){ sed -n "s/^[[:space:]]*\\\$$1[[:space:]]*=[[:space:]]*['\"]\([^'\"]*\)['\"].*/\1/p" "$PHPCONF" 2>/dev/null | head -n1; }`,
  'if [ -r "$CONF" ]; then',
  "  DBH=$(cfg 'database\\.0\\.host'); DBP=$(cfg 'database\\.0\\.port'); DBN=$(cfg 'database\\.0\\.name'); DBU=$(cfg 'database\\.0\\.username')",
  "  PGPASSWORD=$(cfg 'database\\.0\\.password')",
  'elif [ -r "$PHPCONF" ]; then',
  "  DBH=$(phpv db_host); DBP=$(phpv db_port); DBN=$(phpv db_name); DBU=$(phpv db_username); PGPASSWORD=$(phpv db_password)",
  "else",
  '  fail "FusionPBX config not found (/etc/fusionpbx/config.conf or config.php)"',
  "fi",
  'export PGPASSWORD; DBH=${DBH:-127.0.0.1}; DBP=${DBP:-5432}; DBN=${DBN:-fusionpbx}; DBU=${DBU:-fusionpbx}',
];

/** Lines that tar the entry's paths (relative to /), skipping and recording missing ones. */
function linuxTarPaths(paths, file = "files.tgz", extra = []) {
  const rel = paths.map((p) => p.replace(/^\/+/, ""));
  return [
    `PATHS=(${rel.map(shq).join(" ")})`,
    'KEEP=(); : > "$DIR/missing.txt"',
    'for p in "${PATHS[@]}"; do if [ -e "/$p" ]; then KEEP+=("$p"); else echo "/$p" >> "$DIR/missing.txt"; fi; done',
    '[ ${#KEEP[@]} -gt 0 ] || fail "none of the paths exist"',
    'printf "/%s\\n" "${KEEP[@]}" > "$DIR/paths.txt"',
    `tar -czpf "$DIR/${file}" "\${TAROPT[@]}" ${extra.join(" ")} -C / -- "\${KEEP[@]}" 2> "$DIR/tar.err"; RC=$?`,
    '[ $RC -le 1 ] || fail "tar failed (exit $RC)"',
  ];
}

function linuxEstimate(paths) {
  const rel = paths.map((p) => shq(p.replace(/^\/+/, ""))).join(" ");
  return `EST=$(cd / && du -sxb -- ${rel} 2>/dev/null | awk '{s+=$1} END{print s+0}')`;
}

const LINUX_FINISH = (e) => [
  'SHA=$(cd "$DIR" && find . -type f ! -name manifest.json -print0 | sort -z | xargs -0 -r sha256sum | sha256sum | cut -d" " -f1)',
  'BYTES=$(du -sb "$DIR" | cut -f1)',
  `M0=${shq(manifestHead(e))}`,
  `printf '%s,"bytes":%s,"sha256":"%s"}\\n' "$M0" "$BYTES" "$SHA" > "$DIR/manifest.json"`,
  'MISSING=$(wc -l < "$DIR/missing.txt" 2>/dev/null || echo 0)',
  `printf '${RESULT_TAG} {"ok":true,"id":"%s","location":"%s","bytes":%s,"sha256":"%s","missing":%s}\\n' "$BID" "$DIR" "$BYTES" "$SHA" "$MISSING"`,
];

// ------------------------------------------------------------------ Linux scripts
export function linuxTakeScript(e) {
  checkIds(e.session, e.id);
  const s = e.spec || {};
  const L = [...LINUX_PRELUDE(e, "take"), ...LINUX_FREE,
    'mkdir -p "$ROOT" && chmod 700 "$ROOT" || fail "cannot create $ROOT"',
    '[ -e "$DIR" ] && fail "backup dir already exists"',
    'mkdir -p "$DIR" && chmod 700 "$ROOT/$SES" "$DIR" || fail "cannot create the backup dir"',
    "CLEAN=1",
    ': > "$DIR/missing.txt"'];
  if (e.kind === "dump") {
    L.push("check_free 0 " + MIN_FREE_UNKNOWN,
      `bash -c ${shq(s.command)} > "$DIR/dump.out" 2> "$DIR/dump.err"; RC=$?`,
      '[ $RC -eq 0 ] || fail "dump command failed (exit $RC)"');
  } else if (s.preset === "fusionpbx") {
    L.push(...LINUX_FUSION_CREDS,
      'DBSIZE=$(psql -h "$DBH" -p "$DBP" -U "$DBU" -d "$DBN" -tAc "select pg_database_size(current_database())" 2>/dev/null | tr -dc 0-9); DBSIZE=${DBSIZE:-0}',
      linuxEstimate(s.paths), 'check_free $((EST + DBSIZE)) ' + MIN_FREE_UNKNOWN,
      'pg_dump -Fc -h "$DBH" -p "$DBP" -U "$DBU" -f "$DIR/fusionpbx.pgdump" "$DBN" 2> "$DIR/pg_dump.err"; RC=$?',
      "unset PGPASSWORD",
      '[ $RC -eq 0 ] || fail "pg_dump failed (exit $RC)"',
      'printf \'{"host":"%s","port":"%s","db":"%s","user":"%s"}\\n\' "$DBH" "$DBP" "$DBN" "$DBU" > "$DIR/db.json"',
      ...linuxTarPaths(s.paths, "config.tgz", ["--exclude='*/recordings'", "--exclude='*/voicemail'", "--exclude='*/log'", "--exclude='*/logs'", "--exclude='*/storage'"]));
  } else {
    L.push(linuxEstimate(s.paths), "check_free $EST 0", ...linuxTarPaths(s.paths));
    if (s.preset === "docker-compose") {
      L.push(`IDS=$(cd ${shq(s.dir)} && (docker compose ps -aq 2>/dev/null || docker-compose ps -q 2>/dev/null))`,
        '[ -n "$IDS" ] && docker inspect $IDS > "$DIR/inspect.json" 2>/dev/null');
    }
  }
  return [...L, ...LINUX_FINISH(e)].join("\n") + "\n";
}

const LINUX_VERIFY = [
  '[ "$(readlink -f -- "$DIR")" = "$DIR" ] || fail "backup path does not resolve to itself"',
  '[ -f "$DIR/manifest.json" ] || fail "no manifest.json"',
  'grep -qF "\\"session\\":\\"$SES\\"" "$DIR/manifest.json" && grep -qF "\\"id\\":\\"$BID\\"" "$DIR/manifest.json" || fail "manifest does not match this session/backup"',
];

export function linuxRestoreScript(e) {
  checkIds(e.session, e.id);
  const s = e.spec || {};
  if (!canRestore(e)) throw new Error(`${e.id} (${e.kind}) has no generated restore: manual restore needed from ${locationFor(e.os, e.session, e.id)}`);
  const L = [...LINUX_PRELUDE(e, "restore"), ...LINUX_VERIFY];
  if (s.preset === "fusionpbx") {
    L.push(...LINUX_FUSION_CREDS,
      'pg_restore --clean --if-exists -h "$DBH" -p "$DBP" -U "$DBU" -d "$DBN" "$DIR/fusionpbx.pgdump" 2> "$DIR/pg_restore.err"; PRC=$?',
      "unset PGPASSWORD",
      'tar -xzpf "$DIR/config.tgz" "${TAROPT[@]}" -C / || fail "untar of the config failed"',
      'fs_cli -x reloadxml >/dev/null 2>&1 || echo "[pi] fs_cli reloadxml failed - reload FreeSWITCH config by hand"',
      '[ $PRC -eq 0 ] || echo "[pi] pg_restore exit $PRC (warnings are common with --clean; see $DIR/pg_restore.err)"');
  } else {
    L.push('tar -xzpf "$DIR/files.tgz" "${TAROPT[@]}" -C / || fail "untar failed"',
      '[ -s "$DIR/missing.txt" ] && { echo "[pi] these paths did not exist at backup time and were NOT removed:"; cat "$DIR/missing.txt"; }');
    if (s.preset === "docker-compose") L.push(`(cd ${shq(s.dir)} && (docker compose up -d || docker-compose up -d)) || echo "[pi] compose up failed"`);
    if (s.preset === "nginx") L.push('nginx -t && (systemctl reload nginx || nginx -s reload) || echo "[pi] nginx -t failed - not reloaded"');
    if (s.preset === "systemd-unit") L.push("systemctl daemon-reload");
  }
  L.push(`printf '${RESULT_TAG} {"ok":true,"id":"%s","restored":true}\\n' "$BID"`);
  return L.join("\n") + "\n";
}

// ------------------------------------------------------------------ Windows scripts
const WIN_PRELUDE = (e, op) => [
  `# ${SCRIPT_MARK} ${op} ${e.id}`,
  "$ErrorActionPreference = 'Stop'",
  `$Root = ${psq(ROOTS.windows)}`,
  `$Ses = ${psq(e.session)}`,
  `$Bid = ${psq(e.id)}`,
  "$Dir = Join-Path (Join-Path $Root $Ses) $Bid",
  "$Clean = $false",
  `function Fail($m) { if ($Clean) { Remove-Item -LiteralPath $Dir -Recurse -Force -ErrorAction SilentlyContinue }; Write-Output ('${RESULT_TAG} ' + (@{ ok = $false; id = $Bid; error = [string]$m } | ConvertTo-Json -Compress)); exit 1 }`,
  "function Robo($src, $dst, $file) { $a = @($src, $dst); if ($file) { $a += $file } else { $a += '/E' }; $a += @('/COPYALL', '/R:1', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/NP'); & robocopy.exe @a | Out-Null; if ($LASTEXITCODE -ge 8) { Fail \"robocopy failed ($LASTEXITCODE) for $src\" } }",
];

export function windowsTakeScript(e) {
  checkIds(e.session, e.id);
  const s = e.spec || {};
  const paths = s.paths || [];
  const keys = s.keys || [];
  const L = [...WIN_PRELUDE(e, "take"), "try {",
    "  if (-not (Test-Path -LiteralPath $Root)) { New-Item -ItemType Directory -Force -Path $Root | Out-Null }",
    "  & icacls.exe $Root '/inheritance:r' '/grant:r' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' | Out-Null",
    "  if (Test-Path -LiteralPath $Dir) { Fail 'backup dir already exists' }",
    "  New-Item -ItemType Directory -Force -Path $Dir | Out-Null; $Clean = $true",
    `  $Paths = @(${paths.map(psq).join(", ")})`,
    `  $Keys = @(${keys.map(psq).join(", ")})`,
    "  $est = 0; foreach ($p in $Paths) { if (Test-Path -LiteralPath $p) { $est += [int64](Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum } }",
    "  $free = ([System.IO.DriveInfo]::new((Split-Path -Qualifier $Root))).AvailableFreeSpace",
    `  if (${e.kind === "dump" ? `$free -lt ${MIN_FREE_UNKNOWN}` : "$est -gt 0 -and ($est * 5) -gt $free"}) { Fail \"estimate $est bytes is more than 20% of the $free bytes free (or too little free space)\" }`,
    "  $map = @(); $missing = @()"];
  if (e.kind === "dump") {
    L.push(`  $cmd = ${psq(s.command)}`,
      "  $out = Join-Path $Dir 'dump.out'; $err = Join-Path $Dir 'dump.err'",
      "  & cmd.exe /d /c ($cmd + ' > \"' + $out + '\" 2> \"' + $err + '\"')",
      "  if ($LASTEXITCODE -ne 0) { Fail \"dump command failed ($LASTEXITCODE)\" }");
  } else {
    L.push("  $i = 0",
      "  foreach ($p in $Paths) {",
      "    $i++; $dst = Join-Path (Join-Path $Dir 'files') ([string]$i)",
      "    if (-not (Test-Path -LiteralPath $p)) { $missing += $p; continue }",
      "    $it = Get-Item -LiteralPath $p -Force",
      "    if ($it.PSIsContainer) { Robo $p $dst $null; $map += @{ n = $i; path = $p; type = 'dir' } }",
      "    else { Robo (Split-Path -Parent $p) $dst (Split-Path -Leaf $p); $map += @{ n = $i; path = $p; type = 'file' } }",
      "  }",
      "  $j = 0",
      "  foreach ($k in $Keys) {",
      "    $j++; $rd = Join-Path $Dir 'reg'; New-Item -ItemType Directory -Force -Path $rd | Out-Null",
      "    $f = Join-Path $rd ([string]$j + '.reg')",
      "    & reg.exe export $k $f /y | Out-Null",
      "    if ($LASTEXITCODE -ne 0) { $missing += $k } else { $map += @{ n = $j; key = $k; type = 'reg' } }",
      "  }",
      "  if ($map.Count -eq 0) { Fail 'none of the paths/keys exist' }");
  }
  L.push("  ConvertTo-Json -InputObject @($map) -Depth 4 | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $Dir 'map.json')",
    "  Set-Content -Encoding UTF8 -LiteralPath (Join-Path $Dir 'missing.txt') -Value ($missing -join \"`r`n\")",
    "  $files = Get-ChildItem -LiteralPath $Dir -Recurse -File -Force | Where-Object { $_.Name -ne 'manifest.json' } | Sort-Object FullName",
    "  $bytes = [int64]($files | Measure-Object -Property Length -Sum).Sum",
    "  $joined = ($files | ForEach-Object { (Get-FileHash -Algorithm SHA256 -LiteralPath $_.FullName).Hash.ToLower() }) -join \"`n\"",
    "  $sha = -join ([System.Security.Cryptography.SHA256]::Create().ComputeHash([System.Text.Encoding]::UTF8.GetBytes($joined)) | ForEach-Object { $_.ToString('x2') })",
    `  $m0 = ${psq(manifestHead(e))}`,
    "  Set-Content -Encoding UTF8 -LiteralPath (Join-Path $Dir 'manifest.json') -Value ($m0 + ',\"bytes\":' + $bytes + ',\"sha256\":\"' + $sha + '\"}')",
    `  Write-Output ('${RESULT_TAG} ' + (@{ ok = $true; id = $Bid; location = $Dir; bytes = $bytes; sha256 = $sha; missing = $missing.Count } | ConvertTo-Json -Compress))`,
    "} catch { Fail $_.Exception.Message }");
  return L.join("\n") + "\n";
}

const WIN_VERIFY = [
  "  $full = [System.IO.Path]::GetFullPath($Dir)",
  "  if ($full -ne $Dir) { Fail 'backup path does not resolve to itself' }",
  "  $man = Join-Path $Dir 'manifest.json'",
  "  if (-not (Test-Path -LiteralPath $man)) { Fail 'no manifest.json' }",
  "  $mj = Get-Content -Raw -LiteralPath $man | ConvertFrom-Json",
  "  if ($mj.session -ne $Ses -or $mj.id -ne $Bid) { Fail 'manifest does not match this session/backup' }",
];

export function windowsRestoreScript(e) {
  checkIds(e.session, e.id);
  if (!canRestore(e)) throw new Error(`${e.id} (${e.kind}) has no generated restore: manual restore needed from ${locationFor(e.os, e.session, e.id)}`);
  const L = [...WIN_PRELUDE(e, "restore"), "try {", ...WIN_VERIFY,
    "  $map = Get-Content -Raw -LiteralPath (Join-Path $Dir 'map.json') | ConvertFrom-Json",
      "  foreach ($m in @($map)) {",
      "    if ($m.type -eq 'reg') { & reg.exe import (Join-Path (Join-Path $Dir 'reg') ([string]$m.n + '.reg')) | Out-Null; if ($LASTEXITCODE -ne 0) { Fail \"reg import failed for $($m.key)\" } }",
      "    elseif ($m.type -eq 'dir') { Robo (Join-Path (Join-Path $Dir 'files') ([string]$m.n)) $m.path $null }",
      "    else { Robo (Join-Path (Join-Path $Dir 'files') ([string]$m.n)) (Split-Path -Parent $m.path) (Split-Path -Leaf $m.path) }",
      "  }"];
  L.push(`  Write-Output ('${RESULT_TAG} ' + (@{ ok = $true; id = $Bid; restored = $true } | ConvertTo-Json -Compress))`,
    "} catch { Fail $_.Exception.Message }");
  return L.join("\n") + "\n";
}

// ------------------------------------------------------------------ purge (prefix + manifest checks)
/**
 * Entries to purge, checked in JS before any script is built: same session as the ledger, safe
 * ids, and a location that is exactly <root>/<session>/<id>. Throws on the first violation.
 */
export function checkPurge(ledger, entries) {
  const out = [];
  for (const e of entries) {
    if (!e || e.session !== ledger.session) throw new Error(`refusing to purge ${e?.id || "?"}: it belongs to session ${e?.session || "?"}, not ${ledger.session}`);
    checkIds(e.session, e.id);
    const want = locationFor(e.os, e.session, e.id);
    if (e.location && e.location !== want) throw new Error(`refusing to purge ${e.id}: location ${clip(e.location, 120)} is not ${want}`);
    out.push(e);
  }
  return out;
}

export function linuxPurgeScript(ledger, entries) {
  const es = checkPurge(ledger, entries).filter((e) => e.os !== "windows");
  const L = ["#!/bin/bash", `# ${SCRIPT_MARK} purge`, "set -u",
    `ROOT=${shq(ROOTS.linux)}`, `SES=${shq(ledger.session)}`,
    'out(){ printf \'' + RESULT_TAG + ' {"ok":%s,"id":"%s","purged":%s,"error":"%s"}\\n\' "$1" "$2" "$3" "$4"; }',
    'purge_one(){ local BID="$1" D="$ROOT/$SES/$1"',
    '  [ -e "$D" ] || { out true "$BID" false "already gone"; return; }',
    '  [ "$(readlink -f -- "$D")" = "$D" ] || { out false "$BID" false "path does not resolve to itself"; return; }',
    '  case "$D" in "$ROOT/$SES/"?*) ;; *) out false "$BID" false "path outside the session dir"; return;; esac',
    '  [ -f "$D/manifest.json" ] || { out false "$BID" false "no manifest.json"; return; }',
    '  grep -qF "\\"session\\":\\"$SES\\"" "$D/manifest.json" && grep -qF "\\"id\\":\\"$BID\\"" "$D/manifest.json" || { out false "$BID" false "manifest does not match"; return; }',
    '  rm -rf --one-file-system -- "$D" && out true "$BID" true "" || out false "$BID" false "rm failed"',
    "}",
    ...es.map((e) => `purge_one ${shq(e.id)}`),
    'rmdir "$ROOT/$SES" 2>/dev/null; true'];
  return L.join("\n") + "\n";
}

export function windowsPurgeScript(ledger, entries) {
  const es = checkPurge(ledger, entries).filter((e) => e.os === "windows");
  const L = [`# ${SCRIPT_MARK} purge`, "$ErrorActionPreference = 'Stop'",
    `$Root = ${psq(ROOTS.windows)}`, `$Ses = ${psq(ledger.session)}`,
    "$SesDir = Join-Path $Root $Ses",
    `function Out1($ok, $id, $p, $err) { Write-Output ('${RESULT_TAG} ' + (@{ ok = $ok; id = $id; purged = $p; error = $err } | ConvertTo-Json -Compress)) }`,
    "function Purge1($Bid) {",
    "  $D = Join-Path $SesDir $Bid",
    "  if (-not (Test-Path -LiteralPath $D)) { Out1 $true $Bid $false 'already gone'; return }",
    "  if ([System.IO.Path]::GetFullPath($D) -ne $D -or -not $D.StartsWith($SesDir + '\\')) { Out1 $false $Bid $false 'path outside the session dir'; return }",
    "  $man = Join-Path $D 'manifest.json'",
    "  if (-not (Test-Path -LiteralPath $man)) { Out1 $false $Bid $false 'no manifest.json'; return }",
    "  try { $mj = Get-Content -Raw -LiteralPath $man | ConvertFrom-Json } catch { Out1 $false $Bid $false 'unreadable manifest'; return }",
    "  if ($mj.session -ne $Ses -or $mj.id -ne $Bid) { Out1 $false $Bid $false 'manifest does not match'; return }",
    "  try { Remove-Item -LiteralPath $D -Recurse -Force; Out1 $true $Bid $true '' } catch { Out1 $false $Bid $false $_.Exception.Message }",
    "}",
    ...es.map((e) => `Purge1 ${psq(e.id)}`),
    "if ((Test-Path -LiteralPath $SesDir) -and -not (Get-ChildItem -LiteralPath $SesDir -Force)) { Remove-Item -LiteralPath $SesDir -Force }"];
  return L.join("\n") + "\n";
}

export const takeScript = (e) => (e.os === "windows" ? windowsTakeScript(e) : linuxTakeScript(e));
export const restoreScript = (e) => (e.os === "windows" ? windowsRestoreScript(e) : linuxRestoreScript(e));
export const purgeScript = (ledger, es) => (es[0]?.os === "windows" ? windowsPurgeScript(ledger, es) : linuxPurgeScript(ledger, es));

/** Every PI_AUTO_BACKUP_RESULT line in a command's output, parsed. */
export function parseResults(text) {
  const out = [];
  for (const m of String(text || "").matchAll(new RegExp(`${RESULT_TAG}\\s+(\\{[^\\n]*\\})`, "g"))) {
    try { out.push(JSON.parse(m[1])); } catch { /* a truncated line */ }
  }
  return out;
}

/**
 * Revert plan: the BASELINE of each target (or the one target / backup id asked for), newest first.
 * A baseline already restored is still restorable (the checkpoint taken before it is the undo).
 */
export function revertPlan(ledger, arg = "") {
  const es = (ledger?.entries || []).filter(live);
  const a = lc(arg);
  if (a) {
    const byId = es.find((e) => lc(e.id) === a);
    if (byId) return [byId];
  }
  const base = es.filter((e) => e.baseline && (!a || namesOf(e).has(a) || namesOf(e).has(`trmm:${a}`)));
  return base.sort((x, y) => String(y.created_at).localeCompare(String(x.created_at)));
}

/** The policy the relay serves to the local kit: one list, one set of preset scripts. */
export function backupPolicy() {
  const tmpl = (os, kind, spec) => {
    const e = { id: "PI__BACKUP__", session: "PI__SESSION__", target: "PI__TARGET__", os, kind, spec, label: "", created_at: "PI__CREATED__", baseline: true };
    return { take: takeScript(e), restore: restoreScript(e) };
  };
  return {
    v: 1,
    roots: ROOTS, grace_ms: GRACE_MS, sweep_ms: SWEEP_MS, stale_ms: STALE_MS,
    result_tag: RESULT_TAG, script_mark: SCRIPT_MARK,
    placeholders: { session: "PI__SESSION__", backup_id: "PI__BACKUP__", target: "PI__TARGET__", created_at: "PI__CREATED__" },
    heuristics: MUTATION_HEURISTICS.map((h) => ({ id: h.id, os: h.os, pattern: h.pattern, flags: h.flags || "", always: !!h.always, strip_quotes: !!h.strip_quotes })),
    readonly_heads: READONLY_HEADS,
    presets: {
      fusionpbx: { linux: tmpl("linux", "preset", { preset: "fusionpbx", paths: ["/etc/freeswitch", "/etc/fusionpbx"] }) },
      "linux-etc": { linux: tmpl("linux", "preset", { preset: "linux-etc", paths: ["/etc"] }) },
      "docker-compose": { linux: tmpl("linux", "preset", { preset: "docker-compose", dir: "/PI__DIR__", paths: ["/PI__DIR__"] }) },
      "windows-config": { windows: tmpl("windows", "preset", { preset: "windows-config", keys: ["HKLM\\PI__KEY__"], paths: ["C:\\PI__PATH__"] }) },
    },
    secret_fields: "password|secret|token|key|payload",
  };
}

// ------------------------------------------------------------------ manager (wiring-free)
const txt = (s) => ({ content: [{ type: "text", text: String(s) }], details: {} });

/**
 * One per chat session.
 *   sessionId()            the chat session id (ledger session)
 *   ticket()               "TICKET/n" or null
 *   group()                the chat's agent group (auto = has a supervisor)
 *   persist(ledger)        appendCustomEntry("auto-backups", ledger)
 *   restore()              the last persisted ledger, or null
 *   resolve(params)        -> { target, agent_id, host, os, machine } for the tool's machine/agent_id
 *   runTool(t, script)     run through the device tool (approvals, read-only, audit) -> output text
 *   runDirect(t, script)   human-authorised run (release/sweep/revert command) -> output text
 *   note(text)             system note in the chat
 *   ticketNote(text)       internal ticket note (optional)
 *   canMutate()            Write mode on (a human /auto revert needs it)
 */
export function makeBackupManager({
  sessionId, ticket = () => null, group, persist = () => {}, restore = () => null,
  resolve, runTool, runDirect = null, note = () => {}, ticketNote = null, canMutate = () => true,
  log = () => {}, now = () => Date.now(), setTimer = (f, ms) => { const t = setTimeout(f, ms); t.unref?.(); return t; },
  clearTimer = (t) => clearTimeout(t), graceMs = GRACE_MS,
}) {
  let ledger = null;
  let releaseTimer = null;
  let releaseReason = "";
  let looksClosedNoted = "";
  // Every script this manager built (sha256). Only these are exempt from the guard and only these may
  // go through runDirect: a marker comment or an `auto-backup` prefix in a model command proves nothing.
  const generated = new Set();
  const gen = (script) => { generated.add(scriptHash(script)); return script; };
  const exec = async (via, t, script) => {
    if (!generated.has(scriptHash(script))) throw new Error("refusing to run a script auto-backup.js did not generate");
    const run = via === "direct" && runDirect ? runDirect : runTool;
    return run(t, script);
  };
  const L = () => {
    if (ledger && ledger.session === String(sessionId())) return ledger;
    let prior = null;
    try { prior = restore(); } catch { prior = null; }
    ledger = normaliseLedger(prior, String(sessionId()), ticket());
    return ledger;
  };
  const save = () => { try { persist(JSON.parse(JSON.stringify(L()))); } catch (e) { log("auto_backup_persist_error", clip(e?.message || e, 200)); } };
  const postTicket = async (title) => {
    const t = L().ticket || ticket();
    if (!t || !ticketNote) return;
    const es = L().entries;
    const body = redactCommand(`${title}\n` + es.map((e) => `- ${e.id} ${e.target} ${e.kind}${e.spec?.preset ? `:${e.spec.preset}` : ""} (${clip(describeSpec(e), 100)}) at ${e.location || "-"} [${e.status}${e.baseline ? ", baseline" : ""}]`).join("\n") +
      `\nRestore: /auto revert <target|backup-id> in the AI chat for session ${L().session}.`);
    try { await ticketNote(body); } catch (e) { log("auto_backup_note_error", clip(e?.message || e, 200)); }
  };

  /** Take a backup. `via`: "tool" (approvals) or "direct". Returns { entry } or { error }. */
  async function take(t, req, via = "tool", label = "") {
    let norm;
    try { norm = normaliseSpec({ ...req, os: t.os }); } catch (e) { return { error: e.message }; }
    const es = L().entries;
    const key = specKey(norm.kind, norm.spec);
    const prior = es.filter(live).filter((e) => covers([e], t) && e.spec_key === key);
    const e = {
      id: newBackupId(new Date(now())), session: L().session, ticket: L().ticket || ticket() || null,
      target: t.target, agent_id: t.agent_id || "", host: t.host || "", machine: t.machine || "", os: t.os,
      kind: norm.kind, spec: norm.spec, spec_key: key, location: "", bytes: 0, sha256: "",
      created_at: new Date(now()).toISOString(), label: clip(redactCommand(label || req.label || ""), 200),
      baseline: prior.length === 0, restore: "", status: "kept",
    };
    e.location = locationFor(e.os, e.session, e.id);
    e.restore = canRestore(e) ? `session_backup restore backup_id=${e.id} (or /auto revert ${e.id})` : `manual restore needed: the dump is in ${e.location} (not restored automatically)`;
    let out;
    try { out = await exec(via, t, gen(takeScript(e))); } catch (err) { return { error: `backup failed to run: ${clip(err?.message || err, 300)}` }; }
    const r = parseResults(out).find((x) => x.id === e.id);
    if (!r || !r.ok) return { error: r?.error ? `backup refused on the target: ${r.error}` : `the backup did not report a result (output: ${clip(String(out || "").slice(-400), 400)})` };
    e.bytes = Number(r.bytes) || 0;
    e.sha256 = String(r.sha256 || "");
    e.missing = Number(r.missing) || 0;
    es.push(e);
    save();
    log("auto_backup_taken", e.id, e.target, e.kind, e.spec?.preset || "", `${e.bytes}B`);
    postTicket(`Pi.dev AI - session backup taken (${e.id} on ${e.target}).`).catch(() => {});
    return { entry: e };
  }

  /** Restore one entry: checkpoint the current state first, then restore. */
  async function restoreOne(e, via = "tool") {
    // The restore is GENERATED from the entry's kind/spec/location; a kind with no generated restore
    // (dump) is never executed - it is reported for a human to restore by hand.
    if (!canRestore(e)) {
      const where = locationFor(e.os, e.session, e.id);
      return { manual: true, error: `manual restore needed: ${e.id} is a ${e.kind} backup with no generated restore - nothing was run. The data is in ${where} on ${e.target}${e.kind === "dump" ? " (dump.out)" : ""}.` };
    }
    let script;
    try { script = gen(restoreScript(e)); } catch (err) { return { manual: true, error: `manual restore needed: ${clip(err?.message || err, 300)}` }; }
    const t = { target: e.target, agent_id: e.agent_id, host: e.host, os: e.os, machine: e.machine };
    const cp = await take(t, { kind: e.kind, preset: e.spec?.preset, paths: e.spec?.paths, command: e.spec?.command, dir: e.spec?.dir, name: e.spec?.name, keys: e.spec?.keys }, via, `checkpoint before restoring ${e.id}`);
    if (cp.error) return { error: `checkpoint before restore failed, nothing restored: ${cp.error}` };
    let out;
    try { out = await exec(via, t, script); } catch (err) { return { error: `restore failed to run: ${clip(err?.message || err, 300)}`, checkpoint: cp.entry }; }
    const r = parseResults(out).find((x) => x.id === e.id);
    if (!r || !r.ok) return { error: `restore of ${e.id} failed: ${r?.error || clip(String(out || "").slice(-300), 300)}`, checkpoint: cp.entry };
    e.status = "restored";
    e.restored_at = new Date(now()).toISOString();
    save();
    log("auto_backup_restored", e.id, e.target);
    postTicket(`Pi.dev AI - session backup ${e.id} RESTORED on ${e.target} (checkpoint ${cp.entry.id} taken first).`).catch(() => {});
    return { entry: e, checkpoint: cp.entry, output: out };
  }

  /**
   * Delete the AI's backups of this session. Only release (human) and the ticket-close sweep call it.
   * `ids`: only these entries (release fixes its list when the human signs off); null = all live.
   */
  async function purge(reason, ids = null) {
    const only = ids ? new Set(ids) : null;
    const es = L().entries.filter((e) => e.status !== "purged" && (!only || only.has(e.id)));
    if (!es.length) return { purged: 0, failed: [] };
    const groups = new Map();
    for (const e of es) { const k = `${e.agent_id || e.target}|${e.os}`; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(e); }
    let purged = 0;
    const failed = [];
    for (const list of groups.values()) {
      let script;
      try { script = gen(purgeScript(L(), list)); } catch (err) { failed.push(clip(err.message, 200)); continue; }
      const t = { target: list[0].target, agent_id: list[0].agent_id, host: list[0].host, os: list[0].os, machine: list[0].machine };
      let out;
      try { out = await exec("direct", t, script); } catch (err) { failed.push(`${t.target}: ${clip(err?.message || err, 200)}`); continue; }
      const res = parseResults(out);
      for (const e of list) {
        const r = res.find((x) => x.id === e.id);
        if (r?.ok) { e.status = "purged"; e.purged_at = new Date(now()).toISOString(); e.purge_reason = clip(reason, 200); purged++; }
        else failed.push(`${e.id}: ${r?.error || "no result"}`);
      }
    }
    save();
    log("auto_backup_purged", purged, clip(reason, 120), failed.length ? `failed=${failed.length}` : "");
    postTicket(`Pi.dev AI - session backups purged (${reason}): ${purged} deleted${failed.length ? `, ${failed.length} NOT deleted` : ""}.`).catch(() => {});
    return { purged, failed };
  }

  function keptEntries() { return L().entries.filter((e) => e.status === "kept" || e.status === "restored"); }
  const targetsOf = (es) => [...new Set(es.map((e) => e.target))].join(", ");

  const api = {
    get ledger() { return L(); },
    entries: () => L().entries,
    covers: (t) => covers(L().entries, t),
    summary: () => ledgerSummary(L()),
    take, restoreOne, purge,
    get releasePending() { return !!releaseTimer; },
    /** Is this exactly a script this manager generated? (runDirect runs nothing else.) */
    isGenerated: (script) => generated.has(scriptHash(script)),

    listText() {
      const es = L().entries;
      if (!es.length) return "Session backups: none in this session.";
      const old = es.filter((e) => e.status === "kept" && now() - Date.parse(e.created_at) > STALE_MS);
      return [`Session backups (session ${L().session}${L().ticket ? `, ${L().ticket}` : ""}):`,
        ...es.map((e) => `  ${e.id}  ${e.target}  ${e.kind}${e.spec?.preset ? `:${e.spec.preset}` : ""}  ${clip(describeSpec(e), 80)}  ${e.baseline ? "baseline" : "checkpoint"}  ${e.status}  ${e.bytes}B  ${e.location}${canRestore(e) ? "" : "  (manual restore)"}`),
        old.length ? `${old.length} kept backup(s) are older than 30 days.` : "",
        releaseTimer ? "A release is pending: /auto keep cancels it." : "",
        "/auto revert [target|backup-id] · /auto release · /auto keep"].filter(Boolean).join("\n");
    },

    /**
     * Human sign-off: purge after the grace period unless /auto keep. The list is FIXED now: backups
     * taken during the grace period are not part of this release and are kept.
     */
    scheduleRelease(reason = "/auto release") {
      const es = L().entries.filter((e) => e.status !== "purged");
      if (!es.length) return "No session backups to delete.";
      if (releaseTimer) return "A release is already pending; /auto keep cancels it.";
      releaseReason = clip(reason, 200);
      const ids = es.map((e) => e.id);
      releaseTimer = setTimer(async () => {
        releaseTimer = null;
        try {
          const r = await purge(`released: ${releaseReason}`, ids);
          note(`\u{1F5D1}\uFE0F Session backups deleted: ${r.purged}${r.failed.length ? `; NOT deleted: ${r.failed.join("; ")}` : ""}.`);
        } catch (err) {
          log("auto_backup_release_error", clip(err?.message || err, 200));
          try { note(`Session backups NOT deleted: ${clip(err?.message || err, 200)}`); } catch { /* window gone */ }
        }
      }, graceMs);
      const msg = `Deleting ${es.length} session backup(s) on ${targetsOf(es)} in ${Math.round(graceMs / 60000)} minutes \u2014 /auto keep to cancel.`;
      note(msg);
      return msg;
    },
    keep() {
      if (!releaseTimer) return "Nothing to cancel: no release is pending. Session backups are kept.";
      clearTimer(releaseTimer);
      releaseTimer = null;
      return "Release cancelled: the session backups are kept.";
    },

    /** /auto revert [target|backup-id]: human command, so it runs directly (Write mode must be on). */
    async revert(arg = "") {
      if (!canMutate()) return "Revert needs Write mode on (it changes the device).";
      const plan = revertPlan(L(), arg);
      if (!plan.length) return arg ? `No baseline or backup matches "${arg}". /auto backups lists them.` : "No session backups to revert to.";
      const lines = [];
      for (const e of plan) {
        const r = await restoreOne(e, "direct");
        lines.push(r.manual ? `\u26A0\uFE0F ${e.id} on ${e.target}: ${r.error}` : r.error ? `\u274C ${e.id} on ${e.target}: ${r.error}` : `\u2705 ${e.target} restored to ${e.id}${e.baseline ? " (baseline)" : ""}; checkpoint ${r.checkpoint.id} holds the state before the revert.`);
      }
      return lines.join("\n");
    },

    /**
     * Ticket-close sweep: purge ONLY when the stage carries an explicit is_close/fold true (and is not
     * a cancel stage). A stage that merely LOOKS closed by its name is reported, never purged.
     */
    async sweep(stageOf) {
      const t = L().ticket || ticket();
      if (!t || !keptEntries().length || typeof stageOf !== "function") return { skipped: true };
      let st;
      try { st = await stageOf(t); } catch { return { skipped: true }; }
      if (!isClosedStage(st)) {
        if (!looksClosed(st)) return { closed: false };
        const name = clip(stageName(st), 60);
        if (looksClosedNoted !== name) {
          looksClosedNoted = name;
          note(`${t} looks closed (stage "${name}"), but the stage did not say is_close/fold - nothing deleted. Run /auto release to delete the session backups.`);
        }
        return { closed: false, looks_closed: true };
      }
      const r = await purge(`ticket ${t} closed (${clip(stageName(st), 60)})`);
      note(`\u{1F5D1}\uFE0F ${t} is closed: ${r.purged} session backup(s) deleted${r.failed.length ? `; NOT deleted: ${r.failed.join("; ")}` : ""}.`);
      return { closed: true, ...r };
    },

    /** The AI tool, for auto-group chats only. */
    tool({ multi = false, ticketChat = false, labels = [] } = {}) {
      const where = ticketChat
        ? { agent_id: Type.Optional(Type.String({ description: "Device agent_id (from find_devices). Required for take." })), os: Type.Optional(Type.String({ description: "linux | windows (the device's OS). Required for take." })), hostname: Type.Optional(Type.String({ description: "The device's hostname, for the ledger." })) }
        : multi ? { machine: Type.Optional(Type.String({ description: `Target machine. One of: ${labels.join(", ")}` })) } : {};
      return {
        name: "session_backup",
        label: "Session backup",
        description:
          "Coding-auto SESSION BACKUPS. Before ANY change on a device (config edit, restart, package, DB write, " +
          "registry, service), take a backup of what you will change: action=take. The first backup of a target is " +
          "its BASELINE (the state before this session); take another (a checkpoint) before each later change. " +
          "Linux kinds: path (paths=[...]), dump (command=... that only READS, whose stdout is saved; never put a " +
          "password/token in it - read credentials on the target; a dump is restored by hand, not automatically), preset (fusionpbx = DB dump with FusionPBX's own login + /etc/freeswitch + /etc/fusionpbx; " +
          "linux-etc; docker-compose with dir; nginx; systemd-unit with name). Windows: path, dump, preset " +
          "windows-config (keys=[registry keys] + paths). action=list shows the ledger. action=restore backup_id=... " +
          "restores one backup (a checkpoint is taken first) - only to roll back a failed change of the CURRENT item. " +
          "Backups are deleted only when the technician signs off or the ticket closes - never by you.",
        parameters: Type.Object({
          action: Type.String({ description: "take | list | restore" }),
          ...where,
          kind: Type.Optional(Type.String({ description: "path | dump | preset" })),
          preset: Type.Optional(Type.String({ description: "fusionpbx | linux-etc | docker-compose | nginx | systemd-unit | windows-config" })),
          paths: Type.Optional(Type.Array(Type.String(), { description: "Absolute paths (files or dirs)" })),
          keys: Type.Optional(Type.Array(Type.String(), { description: "Registry keys (windows-config), e.g. HKLM\\SOFTWARE\\Vendor" })),
          dir: Type.Optional(Type.String({ description: "docker-compose project directory" })),
          name: Type.Optional(Type.String({ description: "systemd unit name" })),
          command: Type.Optional(Type.String({ description: "dump: command whose stdout is saved" })),
          label: Type.Optional(Type.String({ description: "What this backup protects (which item/change)" })),
          backup_id: Type.Optional(Type.String({ description: "restore: the backup id" })),
        }),
        execute: async (_id, p) => {
          if (!isAutoGroup(group())) return txt("session_backup only works in a coding-auto chat.");
          const action = String(p.action || "").toLowerCase();
          if (action === "list") return txt(api.listText());
          if (action === "restore") {
            const e = L().entries.find((x) => x.id === String(p.backup_id || "").trim() && live(x));
            if (!e) return txt(`No live backup "${p.backup_id || ""}" in this session. action=list shows them.`);
            const r = await restoreOne(e, "tool");
            return txt(r.manual ? `NOT RESTORED - ${r.error} Tell the technician.` : r.error ? `RESTORE FAILED: ${r.error}` : `Restored ${e.id} on ${e.target}. Checkpoint ${r.checkpoint.id} holds the state before the restore.`);
          }
          if (action !== "take") return txt("action must be take, list or restore.");
          let t;
          try { t = resolve(p); } catch (e) { return txt(`session_backup: ${e.message}`); }
          const r = await take(t, p, "tool");
          if (r.error) return txt(`BACKUP NOT TAKEN: ${r.error}`);
          const e = r.entry;
          return txt(redactCommand(`Backup ${e.id} of ${e.target} taken (${e.baseline ? "BASELINE" : "checkpoint"}, ${e.bytes} bytes, sha256 ${e.sha256.slice(0, 16)}...) at ${e.location}.` +
            (e.missing ? ` ${e.missing} path(s) did not exist and were recorded as missing.` : "") + ` Restore: ${e.restore}.`));
        },
      };
    },

    /**
     * Wrap the device run tools: in an auto group, a mutating command on a target with no backup
     * in this session is BLOCKED with the exact session_backup call to make. Call AFTER every other
     * wrapper (so the block is outermost). Returns the tools array.
     */
    guard(tools, { machines = [], ticketChat = false } = {}) {
      for (const tool of tools) {
        if (!GUARDED_TOOLS.includes(tool?.name)) continue;
        if (typeof tool.execute !== "function" || tool.execute.__backupGuard) continue;
        const original = tool.execute.bind(tool);
        const wrapped = async (id, params, ...rest) => {
          const reason = api.blockReason({ name: tool.name, args: params }, { machines, ticketChat });
          if (reason) { log("auto_backup_blocked", tool.name, clip(params?.command, 120)); return txt(reason); }
          return original(id, params, ...rest);
        };
        wrapped.__backupGuard = true;
        tool.execute = wrapped;
      }
      return tools;
    },

    /** The block text for a tool call, or "" when it may run. */
    blockReason(call, { machines = [], ticketChat = false } = {}) {
      if (!isAutoGroup(group())) return "";
      const t = targetOf(call, { machines });
      if (!t || t.target === "local") return "";
      if (!t.always && isBackupTool(t.command, generated)) return "";
      const hit = t.always ? { rule: t.always, match: clip(t.command, 120) } : isMutating(t.command, t.os);
      if (!hit) return "";
      if (covers(L().entries, t)) return "";
      const preset = t.always ? (t.os === "windows" ? "windows-config" : "linux-etc") : suggestPreset(t.command, t.os);
      const where = ticketChat || !machines.length ? `"agent_id":"${t.agent_id}","os":"${t.os || "<linux|windows>"}",` : t.machine && machines.length > 1 ? `"machine":"${t.machine}",` : "";
      const what = preset === "path"
        ? `"kind":"path","paths":["<every file/dir this change touches>"]`
        : preset === "docker-compose" ? `"kind":"preset","preset":"docker-compose","dir":"<the compose project dir>"`
          : preset === "windows-config" ? `"kind":"preset","preset":"windows-config","keys":["<registry keys this changes>"],"paths":["<files/dirs this changes>"]`
            : `"kind":"preset","preset":"${preset}"`;
      return `BLOCKED (coding-auto session backups): this command changes ${t.target} (matched "${hit.match}", rule ${hit.rule}) ` +
        `and this session has NO backup of ${t.target} yet. Take a session backup of ${t.target} first:\n` +
        `session_backup {"action":"take",${where}${what},"label":"<the item and change>"}\n` +
        `then run the command again. Do not work around this.`;
    },
  };
  return api;
}

const stageName = (st) => String((st && typeof st === "object" ? st.stage || st.name : st) || "");
const CANCEL_STAGE = /\bcancel/i;

/**
 * A helpdesk stage answer -> closed, so the session backups may be purged? ONLY an explicit
 * is_close/fold true says so, and never for a cancel stage. A bare name never purges.
 */
export function isClosedStage(st) {
  if (!st || typeof st !== "object") return false;
  if (CANCEL_STAGE.test(stageName(st))) return false;
  return st.is_close === true || st.fold === true;
}

/** The stage NAME looks closed but no is_close/fold flag came with it: report, never purge. */
export function looksClosed(st) {
  if (!st) return false;
  if (typeof st === "object" && (st.is_close === false || st.fold === false)) return false;
  const n = stageName(st);
  return !CANCEL_STAGE.test(n) && /\b(closed?|done|solved|resolved|completed?)\b/i.test(n);
}

/** The text of a tool result ({content:[{type:"text",text}]}) or a plain string. */
export function toolText(res) {
  if (typeof res === "string") return res;
  return (Array.isArray(res?.content) ? res.content : []).map((p) => (typeof p?.text === "string" ? p.text : "")).join("\n");
}

/** The raw execute of a device run tool, captured BEFORE any wrapper (coder routing, authorizer, guard). */
export function rawRunner(tools, name) {
  const t = (tools || []).find((x) => x?.name === name);
  if (!t || typeof t.execute !== "function") return null;
  const f = t.execute;
  return (...a) => f.apply(t, a);
}
