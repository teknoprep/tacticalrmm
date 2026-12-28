// guard-bypass.js - "/unguard": a Super Admin lifts the credential-command guard (owner, 2026-12-10).
//
// TICKET/65219: run_device_command_with_credential refused an SSH config pull six times with
// "BLOCKED - the command would print or save the password". The judge and the authorizer had
// both approved it, Chris typed "tell the guard I said it's ok", and nothing in the chat could
// lift it - it is a text check in code, so the AI could only ask for "the bridge owner".
//
// WHAT /unguard LIFTS - exactly one check: the "would print or save the password" text test in
// run_device_command_with_credential (credential-command.js PRINTS_SECRET). For the time given
// (default 30 min, max 240) the command runs even if it writes $PI_PASS to a file, an askpass
// helper or a command line.
//
// WHAT IT DOES NOT LIFT - still enforced while it is on:
//   - the output scrubber: the password is still replaced with [REDACTED] (plain, URL-encoded,
//     JSON-escaped, base64) before the model sees anything, and the bridge-wide secret masking;
//   - the credential-store block (no direct partner_secure_note / TOTP / API-key queries);
//   - USE of the login: the authorizer ruling or the credential gate (Auto-credential / click);
//   - a CHANGE to the device: Write mode, the judge and approval.
//
// WHO: only a Super Admin (user.is_superuser or the Super_Admin role - the blob's is_admin /
// presence isAdmin, the same fact /judge uses), and it follows the SEAT: if a non-admin takes
// over the window the bypass stops applying at once, and it is not persisted anywhere - a new
// session starts guarded. Every use is logged (guard_bypass_used) and announced in the window.

const DEFAULT_MIN = 30;
const MAX_MIN = 240;

const hhmm = (ms) => new Date(ms).toISOString().slice(11, 16);

/**
 * @param {object} o
 * @param {function} o.isAdmin  () => boolean - the person holding the seat is a Super Admin
 * @param {function} [o.who]    () => display name of the driver
 * @param {function} [o.note]   (text) => void - system note in the window
 * @param {function} [o.log]
 * @param {function} [o.now]
 */
export function makeGuardBypass({ isAdmin, who = () => "", note = () => {}, log = () => {}, now = () => Date.now() } = {}) {
  let grant = null; // { by, at, until }

  const live = () => (grant && grant.until > now() ? grant : null);

  const api = {
    /** The grant, if it applies right now (unexpired AND a Super Admin holds the seat). */
    active() {
      const g = live();
      if (!g) return null;
      if (!isAdmin?.()) return null;
      return g;
    },

    describe() {
      const g = live();
      if (!g) return "Credential guard: ON (commands that would print or save a password are refused).";
      const seat = isAdmin?.() ? "" : " It is NOT applying now: the person holding the seat is not a Super Admin.";
      return `Credential guard: LIFTED by ${g.by || "a Super Admin"} until ${hhmm(g.until)} UTC.${seat} ` +
        `The password is still scrubbed from all output, and device changes still need Write mode and approval. "/unguard off" restores it.`;
    },

    /** "/unguard [minutes] | off | status". The caller has already checked the role. */
    command(arg, by = "") {
      const a = String(arg || "").trim().toLowerCase();
      if (/^(status|\?)$/.test(a)) return api.describe();
      if (/^(off|on-guard|stop|end|cancel|restore|guard|no)$/.test(a)) {
        const had = !!live();
        grant = null;
        log("guard_bypass", "off", `by ${by || who() || "?"}`);
        return had ? "Credential guard restored." : "Credential guard was already on.";
      }
      let min = DEFAULT_MIN;
      if (a) {
        const m = /^(\d{1,4})\s*(m|min|mins|minutes)?$/.exec(a) || /^(\d{1,2})\s*(h|hr|hrs|hours?)$/.exec(a);
        if (!m) return `Say "/unguard", "/unguard <minutes>" (max ${MAX_MIN}) or "/unguard off".`;
        min = Number(m[1]) * (/^h/.test(m[2] || "") ? 60 : 1);
      }
      min = Math.max(1, Math.min(MAX_MIN, min));
      grant = { by: by || who() || "", at: now(), until: now() + min * 60000 };
      log("guard_bypass", "on", `${min}min`, `by ${grant.by || "?"}`);
      return `Credential guard LIFTED for ${min} min (until ${hhmm(grant.until)} UTC) by ${grant.by || "you"}: ` +
        `run_device_command_with_credential may now write the stored password to a file, an askpass helper or a ` +
        `command line. Still enforced: the password is scrubbed from every output, the credential store stays closed, ` +
        `using the login and changing the device still need their usual approval. "/unguard off" ends it.`;
    },

    /** A command ran only because of the bypass. */
    used(summary) {
      const g = api.active();
      log("guard_bypass_used", `by ${g?.by || "?"}`, String(summary || "").replace(/\s+/g, " ").slice(0, 200));
      note(`Credential guard bypassed (lifted by ${g?.by || "a Super Admin"}) - running the command; output is still scrubbed.`);
    },
  };
  return api;
}
