import assert from "node:assert/strict";
import test from "node:test";
import { buildInsoArgs, createHeadTailBuffer, runInso, sanitizeChildEnv } from "../runner.mjs";

test("sanitizeChildEnv strips all action tokens and URLs", () => {
  const clean = sanitizeChildEnv({
    PATH: "/usr/bin",
    "INPUT_GITHUB-TOKEN": "secret1",
    GITHUB_TOKEN: "secret2",
    GH_TOKEN: "secret3",
    ACTIONS_RUNTIME_TOKEN: "secret4",
    ACTIONS_RESULTS_URL: "https://results.example",
    ACTIONS_ID_TOKEN_REQUEST_TOKEN: "secret5",
    ACTIONS_ID_TOKEN_REQUEST_URL: "https://oidc.example",
    "INPUT_REDACT-VALUES": "redact-secret",
    INPUT_GITHUB_TOKEN: "underscore-secret",
    GH_ENTERPRISE_TOKEN: "ghe-secret",
    GITHUB_ENTERPRISE_TOKEN: "ghe-secret-2",
    CUSTOM_KEEP: "ok",
  });
  assert.equal(clean.PATH, "/usr/bin");
  assert.equal(clean.CUSTOM_KEEP, "ok");
  for (const forbidden of [
    "INPUT_GITHUB-TOKEN",
    "INPUT_GITHUB_TOKEN",
    "INPUT_REDACT-VALUES",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_RESULTS_URL",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
  ]) {
    assert.equal(forbidden in clean, false);
  }
});

test("createHeadTailBuffer keeps head and tail when truncating", () => {
  const buf = createHeadTailBuffer(5, 5);
  buf.push("HELLO-MIDDLE-WORLD");
  assert.equal(buf.truncated, true);
  const out = buf.toString();
  assert.ok(out.startsWith("HELLO"));
  assert.ok(out.endsWith("WORLD"));
  assert.match(out, /truncated/);
});

test("runInso isolates child env and enforces timeout", async () => {
  const envResult = await runInso({
    binaryPath: process.execPath,
    args: ["-e", "console.log(JSON.stringify({tok:process.env.GITHUB_TOKEN||'',rt:process.env.ACTIONS_RUNTIME_TOKEN||'',ok:process.env.KEEP_ME||''}))"],
    env: {
      PATH: process.env.PATH,
      GITHUB_TOKEN: "must-strip",
      ACTIONS_RUNTIME_TOKEN: "must-strip-2",
      KEEP_ME: "visible",
    },
  });
  assert.equal(envResult.exitCode, 0);
  assert.deepEqual(JSON.parse(envResult.stdout), { tok: "", rt: "", ok: "visible" });

  const timed = await runInso({
    binaryPath: process.execPath,
    args: ["-e", "setTimeout(()=>{}, 10000)"],
    timeoutSeconds: 0.15,
    killGraceMs: 100,
  });
  assert.equal(timed.timedOut, true);

  const largeTimeout = await runInso({
    binaryPath: process.execPath,
    args: ["-e", "console.log('ok')"],
    timeoutSeconds: 31_536_000,
  });
  assert.equal(largeTimeout.timedOut, false);
  assert.equal(largeTimeout.exitCode, 0);
});

test("buildInsoArgs constructs collection and test invocations", () => {
  assert.deepEqual(
    buildInsoArgs({
      command: "collection",
      workingDirectory: "./api",
      identifier: "My Col",
      environment: "ci",
      args: ["--bail"],
    }),
    ["run", "collection", "--reporter", "json", "--workingDir", "./api", "My Col", "--env", "ci", "--bail"]
  );
  assert.deepEqual(
    buildInsoArgs({
      command: "test",
      workingDirectory: "./tests",
      identifier: "",
      environment: "",
      args: [],
    }),
    ["run", "test", "--reporter", "tap", "--workingDir", "./tests"]
  );
});
