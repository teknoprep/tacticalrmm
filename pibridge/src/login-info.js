// Temporary login info pasted by the technician into a chat (the Login info button).
//
// Values live only in this process and only for this chat's live session. They are NEVER
// put in the model's context, the transcript, the IT Notebook or a log line. The model
// receives a label and uses the brokered command tool, which injects the values server-side
// as $PI_USER / $PI_PASS / $PI_KEY / $PI_URL (hex env vars in the existing TRMM runner script).
//
// The API box takes either an API key (a token) or an API URL (including a URL that carries
// its key in userinfo, the path or a query parameter). Detection is automatic server-side.
//
// This is deliberately separate from the IT Notebook: these credentials are ad-hoc, supplied
// by the technician for this chat, and forgotten when the session ends.
import { SECRETS } from "./secret-store.js";

const API_URL_RE = /^[a-z][a-z0-9+.-]*:\/\/\S+$/i;
const SECRET_QUERY = /^(key|token|access[_-]?token|api[_-]?key|apikey|secret|password|pass|auth|authorization|pat|sig|signature)$/i;

function apiKind(value) {
  return API_URL_RE.test(value) ? "url" : "key";
}

const TOKEN_SHAPE = /^(gh[pousr]_|github_pat_|glpat-|xox[baprs]-|sk[-_]|pat_)/i;

function looksLikeKey(value) {
  const v = String(value || "");
  return v.length >= 12 && (TOKEN_SHAPE.test(v) || /^[A-Za-z0-9._-]{24,}$/.test(v));
}

// A pasted URL can carry its API key in userinfo (github's x-access-token:ghp_... or
// https://ghp_...@github.com) or in a query parameter. Expose that key as $PI_KEY too so
// the AI can send it directly (Authorization: Bearer $PI_KEY) instead of parsing $PI_URL.
function embeddedKey(rawUrl) {
  try {
    const u = new URL(rawUrl);
    const user = decodeURIComponent(u.username || "");
    const pass = decodeURIComponent(u.password || "");
    if (pass && (looksLikeKey(pass) || /^(x-access-token|oauth2|token|git|user)$/i.test(user))) return pass;
    if (user && !pass && looksLikeKey(user)) return user;
    for (const [k, v] of u.searchParams) {
      if (SECRET_QUERY.test(k) && v.length >= 6) return v;
    }
  } catch { /* not a parseable URL */ }
  return "";
}

function registerUrlSecrets(label, rawUrl) {
  try {
    const u = new URL(rawUrl);
    if (u.username) SECRETS.add(`${label} userinfo`, decodeURIComponent(u.username));
    if (u.password) SECRETS.add(`${label} userinfo password`, decodeURIComponent(u.password));
    for (const [k, v] of u.searchParams) {
      if (SECRET_QUERY.test(k) && v.length >= 6) SECRETS.add(`${label} ${k}`, v);
    }
  } catch { /* not a parseable URL; the whole value is already registered */ }
}

function publicRow(row) {
  return {
    id: row.id,
    label: row.label,
    has_user: !!row.user,
    has_pass: !!row.pass,
    has_api: !!row.apiKind,
    has_key: !!row.apiKey,
    api_kind: row.apiKind || "",
  };
}

export function makeLoginStore({ log } = {}) {
  const rows = new Map();
  let seq = 0;

  function add({ user, pass, api, apiKey, apiUrl, label, by } = {}) {
    const username = String(user ?? "").trim().slice(0, 240);
    const password = String(pass ?? "");
    let apiRaw = String(api ?? "").trim();
    if (!apiRaw && apiKey) apiRaw = String(apiKey).trim();
    if (!apiRaw && apiUrl) apiRaw = String(apiUrl).trim();
    if (!username && !password && !apiRaw) {
      return { error: "Enter a username/password or an API key/URL." };
    }
    if (password.length > 4096) return { error: "That password is too long." };
    if (apiRaw.length > 8192) return { error: "That API key or URL is too long." };
    const kind = apiRaw ? apiKind(apiRaw) : "";
    if (password && kind === "key") return { error: "Use either User/Pass or an API key, not both." };
    const key = kind === "key" ? apiRaw : (kind === "url" ? embeddedKey(apiRaw) : "");
    const url = kind === "url" ? apiRaw : "";
    const urlSecret = !!url;
    seq += 1;
    const id = `login-${seq}`;
    const cleanLabel = String(label ?? "").replace(/\s+/g, " ").trim().slice(0, 80) || `Login info ${seq}`;
    if (password) SECRETS.add(`temporary ${id} password`, password);
    if (username && username.length >= 6) SECRETS.add(`temporary ${id} username`, username);
    if (key) SECRETS.add(`temporary ${id} API key`, key);
    if (url) {
      SECRETS.add(`temporary ${id} API URL`, url);
      registerUrlSecrets(`temporary ${id} API URL`, url);
    }
    const row = {
      id,
      label: cleanLabel,
      user: username,
      pass: password,
      apiKind: kind,
      apiKey: key,
      apiUrl: url,
      urlSecret,
      createdAt: Date.now(),
      by: String(by ?? ""),
    };
    rows.set(id, row);
    try { log?.("login_info_added", id, JSON.stringify({ label: cleanLabel, has_user: !!username, has_pass: !!password, has_api: !!kind, api_kind: kind })); } catch { /* logging never fails the action */ }
    return { ok: true, row: publicRow(row) };
  }

  function list() {
    return [...rows.values()].map(publicRow);
  }

  function resolve(ref) {
    const want = String(ref ?? "").trim();
    if (!want) return { error: "login label or id is required" };
    const lower = want.toLowerCase();
    const exactId = rows.get(want);
    if (exactId) return { ...exactId };
    const hits = [...rows.values()].filter((r) => r.label.toLowerCase() === lower);
    if (hits.length === 1) return { ...hits[0] };
    const partial = [...rows.values()].filter((r) => r.label.toLowerCase().includes(lower) || lower.includes(r.label.toLowerCase()));
    if (partial.length === 1) return { ...partial[0] };
    return {
      error: hits.length > 1 || partial.length > 1
        ? `"${want}" matches more than one saved login - use the exact label or id`
        : `no saved login matches "${want}"`,
      labels: list().map((r) => `${r.label} (${r.id})`),
    };
  }

  /** What the model may see: labels and ids only, never values. */
  function promptSection() {
    if (!rows.size) return "";
    const lines = [...rows.values()].map((r) => {
      const parts = [];
      if (r.user) parts.push("username hidden");
      if (r.pass) parts.push("password hidden");
      if (r.apiKind === "key") parts.push("API key hidden");
      if (r.apiKind === "url") parts.push(r.apiKey ? "API URL hidden; embedded API key hidden" : "API URL hidden");
      if (!parts.length) parts.push("no values");
      return `- "${r.label}" (id ${r.id}; ${parts.join("; ")})`;
    });
    return (
      `\nLOGIN INFO SAVED BY THE TECHNICIAN FOR THIS CHAT (temporary, not the IT Notebook):\n` +
      lines.join("\n") + `\n` +
      `The values are hidden from you. Use run_device_command_with_login with the login label or id; ` +
      `the command reads $PI_USER / $PI_PASS / $PI_URL (PowerShell: $env:PI_USER / $env:PI_PASS / $env:PI_URL). ` +
      `For an API key row, $PI_PASS (and its alias $PI_KEY) holds the key; for an API URL row, $PI_URL holds the URL` +
      ` and, when the URL carries the key inside it, $PI_KEY holds that embedded key too. Use $PI_KEY directly as a Bearer/Basic token instead of parsing $PI_URL. ` +
      `Never ask for or print the values. This login exists only in this chat and is forgotten when the session ends.\n`
    );
  }

  function clear() {
    rows.clear();
  }

  return { add, list, resolve, promptSection, clear };
}
