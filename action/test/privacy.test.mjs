import assert from "node:assert/strict";
import test from "node:test";
import { createRedactor } from "../privacy.mjs";

test("redactor strips explicit secrets including URL and base64 variants", () => {
  const secret = "s3cr3t/value+1";
  const b64 = Buffer.from(secret, "utf8").toString("base64");
  const redactor = createRedactor([secret]);
  const text = `raw=${secret} enc=${encodeURIComponent(secret)} b64=${b64}`;
  const out = redactor.redactText(text);
  assert.equal(out.includes(secret), false);
  assert.equal(out.includes(encodeURIComponent(secret)), false);
  assert.equal(out.includes(b64), false);
});

test("redactor scrubs headers, assignments, URL userinfo, query params, and JWTs", () => {
  const redactor = createRedactor([]);
  const jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456";
  const text = [
    "Authorization: Bearer topsecret123",
    'api_key="mykey999"',
    "https://alice:hunter2@api.example.com/v1?access_token=tok123&ok=1",
    `jwt=${jwt}`,
  ].join("\n");
  const out = redactor.redactText(text);
  assert.equal(out.includes("topsecret123"), false);
  assert.equal(out.includes("mykey999"), false);
  assert.equal(out.includes("hunter2"), false);
  assert.equal(out.includes("tok123"), false);
  assert.equal(out.includes(jwt), false);
  assert.match(out, /ok=1/);
});

test("redactReport preserves literal fields without mutating input", () => {
  const redactor = createRedactor(["tokenvalue"]);
  const report = {
    command: "collection",
    source: "native",
    results: [{ status: "failed", description: "used tokenvalue", message: "Authorization: Bearer xyz" }],
    run_error: { kind: "execution", message: "tokenvalue failed" },
  };
  const clean = redactor.redactReport(report);
  assert.equal(clean.command, "collection");
  assert.equal(clean.source, "native");
  assert.equal(clean.results[0].status, "failed");
  assert.equal(clean.run_error.kind, "execution");
  assert.match(clean.results[0].description, /\[REDACTED\]/);
  assert.equal(report.results[0].description, "used tokenvalue");
});

test("redactor catches JSON-escaped, camelCase, @-in-password URL, and execution status secrets", () => {
  const redactor = createRedactor(["SECRETVAL"]);
  const escaped = redactor.redactText('{\\"password\\":\\"topsecret999\\",\\"other\\":1}');
  assert.equal(escaped.includes("topsecret999"), false);
  const innerQuote = redactor.redactText('{\\"password\\":\\"top\\\\\\"secret999\\"}');
  assert.equal(innerQuote.includes("secret999"), false);

  const camel = redactor.redactText("authToken=myAuthTok123 dbPassword=myDbPass123");
  assert.equal(camel.includes("myAuthTok123"), false);
  assert.equal(camel.includes("myDbPass123"), false);

  const urlAt = redactor.redactText("https://user:p@ssword123@example.com/path");
  assert.equal(urlAt.includes("ssword123"), false);

  const report = redactor.redactReport({
    command: "collection",
    source: "native",
    executions: [{ status: "Bearer SECRETVAL" }],
    results: [{ status: "passed", meta: { status: "password=nested_secret_tok" } }],
    run_error: { kind: "execution", message: "SECRETVAL" },
  });
  assert.equal(report.executions[0].status.includes("SECRETVAL"), false);
  assert.equal(report.results[0].status, "passed");
  assert.equal(report.results[0].meta.status.includes("nested_secret_tok"), false);
  assert.equal(report.run_error.kind, "execution");
});
