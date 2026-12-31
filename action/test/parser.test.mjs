import assert from "node:assert/strict";
import test from "node:test";
import { parseNativeReport, parseTapReport } from "../parser.mjs";

test("parseNativeReport normalizes executions, tests, and errors", () => {
  const payload = JSON.stringify({
    executions: [
      {
        iteration: 1,
        request: { _id: "req_1", name: "Get user" },
        response: { status: "OK", code: 200, responseTime: 125.5 },
        tests: [
          { testCase: "status is 200", status: "passed", executionTime: 2.0 },
          {
            testCase: "has email",
            status: "failed",
            executionTime: 1.5,
            errorMessage: "expected email",
          },
        ],
      },
    ],
  });
  const report = parseNativeReport(payload);
  assert.equal(report.complete, true);
  assert.deepEqual(report.summary, {
    total: 2,
    passed: 1,
    failed: 1,
    skipped: 0,
    requests: 1,
  });
  assert.equal(report.executions[0].duration_seconds, 0.1255);
  assert.equal(report.results[1].message, "expected email");
});

test("parseNativeReport rejects malformed or non-finite values", () => {
  assert.throws(() => parseNativeReport("[]"), /Invalid native Inso report/);
  assert.throws(
    () =>
      parseNativeReport(
        JSON.stringify({
          executions: [
            {
              request: { _id: "r1", name: "n" },
              response: { responseTime: -1 },
              tests: [],
            },
          ],
        })
      ),
    /Invalid native Inso report/
  );
  const errored = parseNativeReport(JSON.stringify({ executions: [], error: "boom" }));
  assert.equal(errored.complete, false);
  assert.equal(errored.run_error.message, "boom");
});

test("parseTapReport parses valid TAP, SKIP, and YAML diagnostics", () => {
  const tap = [
    "TAP version 14",
    "1..3",
    "ok 1 - login works",
    "ok 2 - slow test # SKIP disabled",
    "not ok 3 - returns 200",
    "  ---",
    "  message: expected 200",
    "  ...",
  ].join("\n");
  const report = parseTapReport(tap);
  assert.equal(report.complete, true);
  assert.equal(report.tap_version, 14);
  assert.deepEqual(report.summary, {
    total: 3,
    passed: 1,
    failed: 1,
    skipped: 1,
    requests: null,
  });
  assert.equal(report.results[2].message, "message: expected 200");
});

test("parseTapReport flags bailout and missing plan or id mismatch", () => {
  const bail = parseTapReport("TAP version 13\n1..2\nBail out! crash\n");
  assert.equal(bail.complete, false);
  assert.match(bail.run_error.message, /bailout/i);

  const mismatch = parseTapReport("1..2\nok 1 - a\nok 5 - b\n");
  assert.equal(mismatch.complete, false);

  const noPlan = parseTapReport("ok 1 - orphan\n", { requireTap: true });
  assert.equal(noPlan.complete, false);
});

test("parseTapReport handles unnumbered lines and # TODO directives", () => {
  const unnumbered = parseTapReport("TAP version 13\n1..2\nok - first\nnot ok - second # TODO later\n");
  assert.equal(unnumbered.complete, true);
  assert.deepEqual(unnumbered.summary, {
    total: 2,
    passed: 1,
    failed: 0,
    skipped: 1,
    requests: null,
  });
});
