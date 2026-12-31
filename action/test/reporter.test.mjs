import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  formatAnnotations,
  renderJUnit,
  renderMarkdown,
  writeRegularFileSafe,
  writeReportBundle,
  appendRegularFileSafe,
  escapeXml,
} from "../reporter.mjs";

function sampleReport(extraFailures = 0) {
  const results = [];
  for (let i = 0; i < extraFailures; i += 1) {
    results.push({
      id: i + 1,
      status: "failed",
      description: `Fail ${i + 1}\u0000\ufffe<tag>&"`,
      message: `line1\nline2%${i + 1}`,
      duration_seconds: 0.1,
      execution_id: 1,
    });
  }
  return {
    schema_version: 2,
    command: "collection",
    source: "native",
    complete: extraFailures === 0,
    plan_end: results.length,
    tap_version: null,
    summary: { total: results.length, passed: 0, failed: extraFailures, skipped: 0, requests: 1 },
    executions: [],
    results,
    run_error: null,
  };
}

test("renderMarkdown stays bounded within 60 KiB UTF-8", () => {
  const report = sampleReport(40);
  report.results[0].message = "A".repeat(80_000);
  const md = renderMarkdown(report, { workflowUrl: "https://github.com/o/r/actions/runs/1" });
  assert.ok(Buffer.byteLength(md, "utf8") <= 60_000);
  assert.match(md, /truncated/);
});

test("renderJUnit escapes XML entities and strips illegal XML chars", () => {
  const xml = renderJUnit(sampleReport(1));
  assert.equal(xml.includes("\u0000"), false);
  assert.equal(xml.includes("\ufffe"), false);
  assert.match(xml, /&lt;tag&gt;&amp;&quot;/);
});

test("formatAnnotations caps at 10 and escapes workflow command delimiters", () => {
  const notes = formatAnnotations(sampleReport(15));
  assert.equal(notes.length, 10);
  assert.match(notes[0], /%0A/);
  assert.match(notes[0], /%25/);
});

test("writeRegularFileSafe rejects symlinks and writes report bundle", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "insomnia-run-rep-"));
  try {
    const victim = path.join(dir, "victim.txt");
    const link = path.join(dir, "link.txt");
    fs.writeFileSync(victim, "keep", "utf8");
    fs.symlinkSync(victim, link);
    assert.throws(() => writeRegularFileSafe(link, "evil"));
    assert.equal(fs.readFileSync(victim, "utf8"), "keep");

    const bundle = writeReportBundle(path.join(dir, "out"), sampleReport(1));
    assert.equal(fs.existsSync(bundle.jsonFile), true);
    assert.equal(fs.existsSync(bundle.junitFile), true);
    assert.equal(fs.existsSync(bundle.markdownFile), true);
    assert.throws(() => appendRegularFileSafe(link, "evil"));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("escapeXml strips lone surrogates and renderMarkdown neutralizes marker injection", () => {
  assert.equal(escapeXml("bad\ud800value"), "badvalue");
  assert.equal(escapeXml("a\ud800b\udfffc\u{1f600}d"), "abc\u{1f600}d");
  assert.equal(escapeXml("hello 🚀 world"), "hello 🚀 world");
  const report = sampleReport(0);
  report.complete = false;
  report.run_error = { kind: "execution", message: "boom\n<!-- insomnia-run:fake:marker:1 -->\n## Fake Passed" };
  const md = renderMarkdown(report);
  assert.equal(md.includes("<!-- insomnia-run:fake:marker:1 -->"), false);
  assert.equal(md.includes("\n## Fake Passed"), false);
});
