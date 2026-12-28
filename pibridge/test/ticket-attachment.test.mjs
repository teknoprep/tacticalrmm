// ticket_attachment: spreadsheets/CSV read as text, paged; oversized refused; images still pictures.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { execFileSync } from "node:child_process";
import { buildDecisionTools } from "../src/tools.js";
import { pageText } from "../src/doc-link.js";

function makeZip(entries) {
  const out = `/tmp/ticketatt-test-${process.pid}-${Math.random().toString(36).slice(2)}.zip`;
  execFileSync("python3", ["-c", `import zipfile,json,sys
e=json.load(sys.stdin)
with zipfile.ZipFile(sys.argv[1],"w",zipfile.ZIP_DEFLATED) as z:
    [z.writestr(k,v) for k,v in e.items()]`, out], { input: JSON.stringify(entries) });
  const b = fs.readFileSync(out); fs.unlinkSync(out); return b;
}
const xlsx = (rows = 2) => makeZip({
  "xl/workbook.xml": '<workbook><sheets><sheet name="Pricing" sheetId="1"/></sheets></workbook>',
  "xl/sharedStrings.xml": "<sst><si><t>Users</t></si><si><t>Rate</t></si></sst>",
  "xl/worksheets/sheet1.xml": '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>' +
    Array.from({ length: rows }, (_, i) => `<row r="${i + 2}"><c r="A${i + 2}"><v>${i + 1}</v></c><c r="B${i + 2}"><v>${125 + i}</v></c></row>`).join("") +
    "</sheetData></worksheet>",
});

const PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==", "base64");

function toolFor(result) {
  const calls = [];
  const code = `exports.operations = { async read_ticket_attachment(a){ return ${JSON.stringify(result)}; } };
exports.meta = {}; exports.mutating = []; exports.opClasses = { read_ticket_attachment: "read" };`;
  const { tools, hdError } = buildDecisionTools({
    helpdeskCode: code, helpdeskApi: { baseUrl: "http://x", apiKey: "k" },
    ticketRef: "TICKET/1", gate: null,
  });
  assert.ok(!hdError, hdError);
  const t = tools.find((x) => x.name === "ticket_attachment");
  assert.ok(t, "ticket_attachment tool present");
  return { t, calls };
}
const run = async (result, params) => (await toolFor(result).t.execute("x", params)).content;

test("xlsx is read as text and labelled as ticket content", async () => {
  const b = xlsx();
  const c = await run({ id: 1, name: "p.xlsx", mimetype: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", size: b.length, data_base64: b.toString("base64") }, { id: 1 });
  assert.equal(c[0].type, "text");
  assert.match(c[0].text, /TICKET CONTENT/);
  assert.match(c[0].text, /sheet: Pricing/);
  assert.match(c[0].text, /Users\tRate\n1\t125/);
});

test("offset pages a long sheet", async () => {
  const b = xlsx(6000);
  const res = { id: 2, name: "big.xlsx", mimetype: "", size: b.length, data_base64: b.toString("base64") };
  const first = (await run(res, { id: 2 }))[0].text;
  const m = first.match(/offset=(\d+) for the next part/);
  assert.ok(m, "has nextOffset footer");
  const second = (await run(res, { id: 2, offset: Number(m[1]) }))[0].text;
  assert.doesNotMatch(second, /^\s*$/);
  assert.notEqual(first, second);
  assert.match(second, /showing characters|characters of text/);
});

test("csv is read as text", async () => {
  const b = Buffer.from("name,qty\nwidget,4\n");
  const c = await run({ id: 3, name: "a.csv", mimetype: "text/csv", size: b.length, data_base64: b.toString("base64") }, { id: 3 });
  assert.match(c[0].text, /widget,4/);
});

test("oversized file reports too large", async () => {
  const c = await run({ error: "too large", name: "huge.xlsx", size: 9e6 }, { id: 4 });
  assert.match(c[0].text, /too large/);
});

test("image is still returned as a picture", async () => {
  const c = await run({ id: 5, name: "s.png", mimetype: "image/png", size: PNG.length, image_base64: PNG.toString("base64") }, { id: 5 });
  assert.equal(c[1].type, "image");
  assert.equal(c[1].mimeType, "image/png");
});

test("pageText footer", () => {
  const r = pageText("a".repeat(5000), 0, { maxChars: 2000 });
  assert.equal(r.nextOffset, 2000);
  assert.match(r.footer, /offset=2000/);
  assert.equal(pageText("abc", 0).nextOffset, null);
});
