const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const ts = require("typescript");

const filename = path.resolve(__dirname, "../lib/report/compactReport.ts");
const code = ts.transpileModule(fs.readFileSync(filename, "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS },
}).outputText;
const compiled = new Module(filename, module);
compiled.filename = filename;
compiled._compile(code, filename);
const { parseCompactReport } = compiled.exports;

test("parses the MacBook fixture and preserves citations and source URLs", () => {
  const report = fs.readFileSync(path.resolve(__dirname,
    "../docs/research-comparison/macbook-air-m3-light-fixture-after.md"), "utf8");
  const parsed = parseCompactReport(report);
  assert.equal(parsed.score, 70);
  assert.equal(parsed.confidence, "Medium");
  assert.equal(parsed.recommendation, "Generally Decent");
  assert.equal(Object.keys(parsed.sections).length, 6);
  assert.match(parsed.sections["Warning Signs"][0], /\[5\]/);
  assert.equal(parsed.sources.length, 5);
  assert.match(parsed.sources[0].url, /^https:\/\//);
  assert.equal(parsed.details.length, 3);
});

test("legacy reports and unavailable scores remain distinguishable", () => {
  assert.equal(parseCompactReport("# Overall Verdict"), null);
  const parsed = parseCompactReport("# Verdict Snapshot\n\n**Verdict Score: Unavailable**\n**Recommendation: Inconclusive**\n**Confidence: Low**");
  assert.equal(parsed.score, null);
  assert.equal(parsed.recommendation, "Inconclusive");
});
