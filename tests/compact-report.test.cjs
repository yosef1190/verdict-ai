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

test("keeps audited claim evidence separate from the evidence summary", () => {
  const report = parseCompactReport(`# Verdict Snapshot
**Verdict Score: Unavailable**
**Recommendation: Inconclusive**
**Confidence: Low**

### Score explanation
Evidence strength · 24/100.
### Scoring details
- Performance · Unknown · weight 40
## Evidence Check
- Retrieved 2 · usable 1.
### Claim evidence
- C1 · A reported observation.
  - [7] community · customer_experience · supports
## Sources
7. [Discussion](<https://reddit.com/r/example/123>) — community · C1
`);
  assert.equal(report.sections["Evidence Check"].length, 1);
  assert.equal(report.claimDetails.length, 2);
  assert.match(report.claimDetails[1], /\[7\]/);
  assert.equal(report.sources[0].number, 7);
  assert.equal(report.details.length, 1);
});

test("renders the versioned judgment without deriving a score or recommendation", () => {
  const markdown = `# Verdict Snapshot
**Verdict Score: 78/100**
**Recommendation: Recommended with Reservations**
**Confidence: Medium**
The direct test is useful. [1]
### Score explanation
Product quality and research confidence are assessed separately.
### Assessment rationale
- The direct test measured 800 lux. [1]
## Sources
1. [Review](<https://rtings.com/review/l300>) — expert
`;
  const assessment = { version: 2, score: 78, recommendation: "Recommended with Reservations",
    confidence: "Medium", rationale: [], limitations: [], confidence_reason: "Direct test" };
  const parsed = parseCompactReport(markdown, assessment);
  assert.equal(parsed.score, 78);
  assert.equal(parsed.recommendation, "Recommended with Reservations");
  assert.equal(parsed.judgmentStyle, true);
  assert.match(parsed.details[0], /\[1\]/);
  assert.equal(parseCompactReport(markdown, { ...assessment, score: 101 }).score, 78);
});
