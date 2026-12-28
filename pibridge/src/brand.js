// Brand identity is DEPLOYMENT CONFIG, not source code.
//
// This file used to hard-code one company's name, legal entity, phone number, postal
// address, support mailbox and logo URL. That is wrong twice over: this repository is a
// fork of an open-source product and is public, so the identity of whoever runs it does
// not belong in it; and an operator who wants their own branding should not have to edit
// JavaScript to get it.
//
// So the defaults below are deliberately generic and obviously-placeholder. Real values
// are read at startup from a JSON file that is NOT in git:
//
//     PI_BRAND_FILE=/etc/pi-trmm-brand.json    (default path)
//
// Anything absent from that file falls back to the placeholder, so a fresh clone runs
// without carrying anyone's identity, and a configured deployment looks exactly as it did.

import fs from "node:fs";

const BRAND_DEFAULTS = {
  name: "Example IT",
  legalName: "Example IT Services, LLC",
  tagline: "IT Solutions, Simplified.",
  phone: "555-0100",
  phoneTel: "+15550100",
  supportEmail: "support@example.com",
  infoEmail: "info@example.com",
  web: "https://www.example.com",
  address: "1 Example Street, Example City, EX 00000",
  // Logo shown in outbound HTML. Empty means "no logo image" and the templates degrade
  // to the company name, which is why it must not be a broken URL.
  logoUrl: "",
  // Tokens
  primary: "#0F62FE",
  primaryDark: "#0043CE",
  primaryHover: "#4589FF",
  text: "#212529",
  dark: "#1B1319",
  muted: "#495057",
  light: "#F6F5F4",
  white: "#FFFFFF",
  border: "#dee2e6",
  page: "#F0F2F5",
  warnBg: "#fff8e6",
  warnBorder: "#e6c200",
};

function loadBrand() {
  const file = process.env.PI_BRAND_FILE || "/etc/pi-trmm-brand.json";
  try {
    const raw = fs.readFileSync(file, "utf8");
    const cfg = JSON.parse(raw);
    // Only known keys, and only non-empty values: a typo in the config file must not
    // silently blank out a colour the templates depend on.
    const out = { ...BRAND_DEFAULTS };
    for (const k of Object.keys(BRAND_DEFAULTS)) {
      if (cfg[k] !== undefined && cfg[k] !== null && String(cfg[k]).trim() !== "") out[k] = cfg[k];
    }
    return out;
  } catch (e) {
    if (e?.code !== "ENOENT") {
      console.log(`${new Date().toISOString()} brand config unreadable (${file}): ${e?.message || e} - using defaults`);
    }
    return { ...BRAND_DEFAULTS };
  }
}

export const BRAND = loadBrand();

/** IS THE CONFIGURED LOGO ACTUALLY A PICTURE? Asked once at startup.
 *
 *  An image URL can answer 200 and still be a placeholder. Odoo does exactly that: a /web/image/
 *  URL for a missing attachment id returns its bundled placeholder.png (256x256, grey) WITH
 *  status 200 and content-type image/png, so nothing logs an error and every AI-branded email
 *  goes out with a grey box in the header. That is how `…/web/image/1330-24f164ad/…` survived in
 *  this deployment and in the send_email prompt (owner, 2026-11-23: "why is the logo never there?").
 *
 *  On any doubt the logo is DROPPED from BRAND, which is the degradation the templates already
 *  know: the company name is used as text instead. A wrong logo is worse than no logo, and this
 *  way a dead URL can never be pasted into an email template again. */
export async function verifyLogo({ fetchImpl = globalThis.fetch, timeoutMs = 8000, minBytes = 500 } = {}) {
  const url = String(BRAND.logoUrl || "").trim();
  if (!url) return { ok: false, reason: "no logoUrl configured" };
  if (typeof fetchImpl !== "function") return { ok: false, reason: "no fetch available to check the logo" };
  const drop = (reason) => {
    BRAND.logoUrl = "";
    console.log(`${new Date().toISOString()} brand_logo_invalid ${url} - ${reason}. ` +
      `Emails and quotation notes will use the company name as text instead of a logo.`);
    return { ok: false, reason };
  };
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetchImpl(url, { signal: ctrl.signal, redirect: "follow" });
    const h = res?.headers;
    const type = String(h?.get?.("content-type") || "");
    const len = Number(h?.get?.("content-length") || 0);
    const disp = String(h?.get?.("content-disposition") || "");
    if (!res?.ok) return drop(`HTTP ${res?.status}`);
    if (!type.toLowerCase().startsWith("image/")) return drop(`content-type "${type || "(none)"}" is not an image`);
    if (/placeholder/i.test(disp) || /placeholder\.png/i.test(url))
      return drop("the server answered with its placeholder image - the URL points at a picture that does not exist");
    if (len && len < minBytes) return drop(`only ${len} bytes - too small to be a logo`);
    return { ok: true, url, bytes: len || null, type };
  } catch (e) {
    return drop(String(e?.message || e).slice(0, 200));
  } finally {
    clearTimeout(timer);
  }
}

/** One-block policy text injected into AI system prompts. */
export function brandEmailPolicy() {
  const b = BRAND;
  return (
    `${b.name.toUpperCase()} BRAND HTML (mandatory for every send_email html and every quotation note_html):\n` +
    `- Primary accent: ${b.primary} (cyan). Deeper accent/links: ${b.primaryDark}.\n` +
    `- Body text: ${b.text} or ${b.dark} on light backgrounds ${b.white} / ${b.light} / ${b.page}.\n` +
    `- NEVER white/light text on navy, black, or gradient headers. Prefer white header band + logo + ${b.primary} bottom border.\n` +
    // No logo configured must not become <img src="">, which renders as a broken image in
    // every mail client. Say the company name instead - that is what the logo was for.
    (b.logoUrl
      ? `- Logo (light bg): <img src="${b.logoUrl}" alt="${b.name}" width="140" style="display:block;border:0;max-width:140px;height:auto;" />\n`
      : `- No logo image is configured: use the company name "${b.name}" as text in the header, never an <img> with an empty src.\n`) +
    `- Table headers: background ${b.primary}; color ${b.text} (dark on cyan — readable if bg strips). Border ${b.primaryDark}.\n` +
    `- Section titles: ${b.dark} weight 700 with left border 4px solid ${b.primary}.\n` +
    `- Option/highlight cards: border 2px solid ${b.primary}; recommended option header may use bg ${b.primary} with color ${b.text} (NOT white).\n` +
    `- Footer strip: bg ${b.light}, logo + ${b.legalName}, ${b.address}, ${b.phone}, ${b.supportEmail}, ${b.web}.\n` +
    `- Tagline: "${b.tagline}". Company: ${b.legalName}.\n` +
    `- Outer page bg ${b.page}; content card white with subtle border ${b.border}.\n` +
    `- Inline styles only; table-based layout; no <style> blocks; no scripts.\n`
  );
}

/** Shared inline style snippets for deterministic JS templates (sales.js can mirror these hex values). */
export function brandStyles() {
  const b = BRAND;
  return {
    th: `padding:9px 11px;border:1px solid ${b.primaryDark};background-color:${b.primary};color:${b.text};text-align:left;font-size:13px;font-weight:700;`,
    td: `padding:8px 11px;border:1px solid ${b.border};background-color:${b.white};color:${b.text};font-size:13px;vertical-align:top;`,
    tdAlt: `padding:8px 11px;border:1px solid ${b.border};background-color:${b.light};color:${b.text};font-size:13px;vertical-align:top;`,
    hSec: `font-size:16px;font-weight:700;color:${b.dark};margin:18px 0 8px;border-left:4px solid ${b.primary};padding-left:10px;`,
    muted: `color:${b.muted};font-size:13px;`,
    body: `margin:0;padding:0;background:${b.page};font-family:Segoe UI,Arial,Helvetica,sans-serif;color:${b.text};`,
  };
}
