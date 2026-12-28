// The brand logo must be a REAL picture, or emails go out with a grey placeholder.
//
// Odoo serves /web/image/<id> for a missing attachment as status 200 + image/png + its bundled
// placeholder.png. Nothing errors, nothing logs, and every HTML email the AI writes carries the
// grey box. This deployment was pointed at `…/web/image/1330-24f164ad/blue_cloud_logo_A.png`,
// which is exactly that (owner, 2026-11-23: "why is the logo never there?").
//
// verifyLogo() asks once at startup; on any doubt it DROPS the logo so the brand policy falls
// back to the company name as text, which is the degradation the templates already know.
import test from "node:test";
import assert from "node:assert/strict";
import { BRAND, verifyLogo } from "../src/brand.js";

function fakeFetch({ status = 200, type = "image/png", len = 16000, disp = "", throws = null } = {}) {
  return async () => {
    if (throws) throw throws;
    return {
      ok: status >= 200 && status < 300,
      status,
      headers: {
        get: (k) => ({
          "content-type": type,
          "content-length": String(len),
          "content-disposition": disp,
        }[String(k).toLowerCase()] ?? null),
      },
    };
  };
}

async function withLogo(url, fn) {
  const original = BRAND.logoUrl;
  BRAND.logoUrl = url;
  try { return await fn(); } finally { BRAND.logoUrl = original; }
}

test("a real logo passes and stays configured", async () => {
  await withLogo("https://www.blueuc.com/logo.png", async () => {
    const r = await verifyLogo({ fetchImpl: fakeFetch({ len: 12953, disp: 'inline; filename="logo.png"' }) });
    assert.equal(r.ok, true);
    assert.equal(BRAND.logoUrl, "https://www.blueuc.com/logo.png");
  });
});

test("a placeholder image is dropped - the 2026-11-23 outage", async () => {
  await withLogo("https://www.blueuc.com/web/image/1330-24f164ad/blue_cloud_logo_A.png", async () => {
    const r = await verifyLogo({
      fetchImpl: fakeFetch({ len: 6078, disp: "inline; filename=placeholder.png" }),
    });
    assert.equal(r.ok, false);
    assert.match(r.reason, /placeholder/);
    assert.equal(BRAND.logoUrl, "", "the bad URL must not survive");
  });
});

test("a URL that names placeholder.png is dropped even if the server mislabels it", async () => {
  await withLogo("https://example.test/placeholder.png", async () => {
    const r = await verifyLogo({ fetchImpl: fakeFetch({ len: 9000 }) });
    assert.equal(r.ok, false);
    assert.equal(BRAND.logoUrl, "");
  });
});

test("404, wrong content-type, a tiny file and a network error all drop the logo", async () => {
  for (const [opts, why] of [
    [{ status: 404 }, /HTTP 404/],
    [{ type: "text/html" }, /not an image/],
    [{ len: 120 }, /too small/],
    [{ throws: new Error("getaddrinfo ENOTFOUND") }, /ENOTFOUND/],
  ]) {
    await withLogo("https://example.test/logo.png", async () => {
      const r = await verifyLogo({ fetchImpl: fakeFetch(opts) });
      assert.equal(r.ok, false, `should fail: ${why}`);
      assert.match(r.reason, why);
      assert.equal(BRAND.logoUrl, "");
    });
  }
});

test("no configured logo is a no-op, not a failure to shout about", async () => {
  await withLogo("", async () => {
    const r = await verifyLogo({ fetchImpl: fakeFetch() });
    assert.equal(r.ok, false);
    assert.match(r.reason, /no logoUrl/);
  });
});
