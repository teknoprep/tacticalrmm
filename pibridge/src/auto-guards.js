// auto-guards.js - small pure code guards for auto mode (loop-fix 2026-12-08, TICKET/65108).
//   oneQuestion(text)       a message with several questions -> the single most important one
//   isExplicitYes(text)     the human's whole message is a plain yes
//   deletesLiveNetwork(t)   text deletes/replaces an existing tunnel, VPN or firewall rule
// Code, not prompt: the models were told to ask one thing and did not.

const clipText = (s, n) => { const t = String(s ?? "").trim(); return t.length > n ? t.slice(0, n - 3) + "..." : t; };

// ---- live tunnels / VPNs / firewall rules: delete or replace is always a human decision, go mode or not
const NET = String.raw`(?:ipsec|ike(?:v[12])?|tunnels?|vpns?|wire ?guard|open ?vpn|site[- ]to[- ]site|s2s|firewall(?:\s+(?:rules?|polic(?:y|ies)|zones?))?|fw\s+rules?|nat\s+rules?|port[- ]forwards?|acls?|phase\s*[12])`;
const DEL = String.raw`(?:delet\w*|remov\w*|drop\w*|destr\w+|tear\w*\s*down|rip\w*\s+out|replac\w*|decommission\w*|wip\w+|purg\w+|flush\w*|rm|get\s+rid\s+of|overwrit\w+|swap\w*\s+out)`;
const DEL_NET = new RegExp(String.raw`\b${DEL}\b[^.\n;]{0,80}?\b${NET}\b`, "i");
const NET_DEL = new RegExp(String.raw`\b${NET}\b[^.\n;]{0,60}?\b${DEL}\b`, "i");
const NEGATED = new RegExp(String.raw`\b(?:do not|don'?t|dont|never|must not|should not|not to|without|instead of)\s+(?:\w+\s+){0,2}${DEL}\b[^.\n;]*`, "gi");
export function deletesLiveNetwork(...texts) {
  const t = texts.map((x) => String(x ?? "")).join("\n").replace(NEGATED, " ");
  return DEL_NET.test(t) || NET_DEL.test(t);
}

// ---- explicit yes
const YES = /^\s*(?:yes|yep|yeah|yup|y|ok|okay|sure|approved?|confirmed?|go ahead|do it|proceed|yes please|please do|yes,? (?:go ahead|do it|proceed|restart now))[\s.!]*(?:please|thanks|thank you)?[\s.!]*$/i;
export const isExplicitYes = (text) => { const t = String(text ?? "").trim(); return t.length <= 40 && YES.test(t); };

// ---- one question at a time
const DANGER = /\b(delet|remov|drop|destroy|wipe|purge|replace|tunnel|vpn|ipsec|firewall|production|live|restart|reboot|irreversib|data loss|credential|password|customer|client|money|licen[cs]e|cost|billing|permanent)\w*/gi;
const score = (s) => ((String(s).match(DANGER) || []).length * 2) + (/\?/.test(s) ? 1 : 0);

/**
 * Collapse a message that asks several questions to the most important one (numbered/bulleted items, or several
 * sentences ending in "?"). One question (or none) is returned unchanged. The pick: most risk words, first wins ties.
 */
export function oneQuestion(text) {
  const raw = String(text ?? "");
  if (!raw.trim()) return raw;
  const lines = raw.split("\n");
  // Numbered items at the left edge: "1. ..." / "2) ..."
  const idx = [];
  lines.forEach((l, i) => { if (/^\s{0,2}\d{1,2}[.)]\s+\S/.test(l)) idx.push(i); });
  if (idx.length >= 2) {
    const pre = lines.slice(0, idx[0]).join("\n").trim();
    const blocks = idx.map((s, k) => lines.slice(s, k + 1 < idx.length ? idx[k + 1] : lines.length).join("\n").trim());
    const best = blocks.reduce((b, x, i) => (score(x) > score(blocks[b]) ? i : b), 0);
    const pick = blocks[best].replace(/^\s{0,2}\d{1,2}[.)]\s+/, "");
    return `${pre && pre.length <= 400 ? pre + "\n\n" : ""}${pick}\n\n(One question at a time - I will ask the rest after this is answered.)`;
  }
  // Several sentences ending in "?" (option lines under a question are not counted: they have no "?").
  const qs = raw.match(/[^.!?\n][^.!?\n]*\?/g) || [];
  if (qs.length >= 2) {
    const cleaned = qs.map((q) => q.replace(/^[\s\-*>\d.)]+/, "").replace(/^(?:also|and|then|second(?:ly)?|finally),?\s+/i, "").trim());
    cleaned.forEach((x, i) => { cleaned[i] = x.charAt(0).toUpperCase() + x.slice(1); });
    const best = cleaned.reduce((b, x, i) => (score(x) > score(cleaned[b]) ? i : b), 0);
    const first = raw.indexOf(qs[0]);
    const pre = raw.slice(0, first).trim();
    return `${pre && pre.length <= 300 ? pre + "\n\n" : ""}${clipText(cleaned[best], 600)}\n\n(One question at a time - I will ask the rest after this is answered.)`;
  }
  return raw;
}
export const questionCount = (text) => {
  const raw = String(text ?? "");
  const n = raw.split("\n").filter((l) => /^\s{0,2}\d{1,2}[.)]\s+\S/.test(l)).length;
  return n >= 2 ? n : (raw.match(/[^.!?\n][^.!?\n]*\?/g) || []).length;
};
