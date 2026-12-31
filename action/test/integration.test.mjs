import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { runAction } from "../main.mjs";

function makeFakeJwt() {
  const h = Buffer.from(JSON.stringify({ alg: "none" })).toString("base64url");
  const p = Buffer.from(JSON.stringify({ scp: "Actions.Results:r1:j1" })).toString("base64url");
  return `${h}.${p}.s`;
}

function writeFakeInso(dir, body) {
  const script = path.join(dir, "fake-inso.sh");
  fs.writeFileSync(script, `#!/bin/sh\n${body}\n`, { mode: 0o755 });
  return script;
}

test("runAction writes 6 outputs, overlaps artifact and comment, and strips token", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "insomnia-run-e2e-"));
  const hits = [];
  let baseUrl = "";
  const server = http.createServer((req, res) => {
    hits.push(`${req.method} ${req.url}`);
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      if (req.url.startsWith("/repos/o/r/issues/9/comments") && req.method === "GET") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end("[]");
        return;
      }
      if (req.url.endsWith("/comments") && req.method === "POST") {
        res.writeHead(201, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ id: 42 }));
        return;
      }
      if (req.url.endsWith("/CreateArtifact")) {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, signed_upload_url: `${baseUrl}/blob` }));
        return;
      }
      if (req.url === "/blob" && req.method === "PUT") {
        res.writeHead(201);
        res.end();
        return;
      }
      if (req.url.endsWith("/FinalizeArtifact")) {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true }));
        return;
      }
      res.writeHead(404);
      res.end();
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
  try {
    const outFile = path.join(dir, "gh_output");
    const eventFile = path.join(dir, "event.json");
    fs.writeFileSync(eventFile, JSON.stringify({ pull_request: { number: 9 } }), "utf8");
    const reportJson = JSON.stringify({
      executions: [
        {
          iteration: 1,
          request: { _id: "req1", name: "Ping" },
          response: { status: "OK", code: 200, responseTime: 10 },
          tests: [{ testCase: "ok", status: "passed", executionTime: 1 }],
        },
      ],
    });
    const fakeInso = writeFakeInso(
      dir,
      `if [ -n "$GITHUB_TOKEN" ] || [ -n "$ACTIONS_RUNTIME_TOKEN" ]; then exit 9; fi\nprintf '%s\\n' '${reportJson}'`
    );

    const result = await runAction({
      binaryPath: fakeInso,
      allowHttp: true,
      env: {
        PATH: process.env.PATH,
        RUNNER_TEMP: dir,
        GITHUB_OUTPUT: outFile,
        GITHUB_EVENT_PATH: eventFile,
        GITHUB_REPOSITORY: "o/r",
        GITHUB_SERVER_URL: baseUrl,
        GITHUB_API_URL: baseUrl,
        GITHUB_WORKFLOW: "CI",
        GITHUB_JOB: "test",
        GITHUB_TOKEN: "must-not-leak",
        ACTIONS_RESULTS_URL: baseUrl,
        ACTIONS_RUNTIME_TOKEN: makeFakeJwt(),
        "INPUT_WORKING-DIRECTORY": "./api",
        "INPUT_GITHUB-TOKEN": "gh-comment-tok",
        "INPUT_UPLOAD-ARTIFACT": "true",
      },
    });
    assert.equal(result.exitCode, 0);
    assert.equal(result.processExitCode, 0);
    const kv = fs.readFileSync(outFile, "utf8");
    for (const key of ["report-directory=", "json-file=", "junit-file=", "passed=1", "failed=0", "exit-code=0"]) {
      assert.ok(kv.includes(key), `Missing ${key} in GITHUB_OUTPUT`);
    }
    assert.ok(hits.some((h) => h.startsWith("POST /repos/o/r/issues/9/comments")));
    assert.ok(hits.some((h) => h.startsWith("PUT /blob")));
  } finally {
    server.closeAllConnections();
    await new Promise((r) => server.close(r));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("runAction maps assertion failure (1) with fail-on-error false and config error (2)", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "insomnia-run-exit-"));
  try {
    const failedInso = writeFakeInso(
      dir,
      `printf '%s\\n' '{"executions":[{"iteration":1,"request":{"_id":"r","name":"n"},"response":{"status":"ERR","code":500,"responseTime":5},"tests":[{"testCase":"is 200","status":"failed","executionTime":1,"errorMessage":"got 500"}]}]}'`
    );
    const res = await runAction({
      binaryPath: failedInso,
      log: () => {},
      env: {
        PATH: process.env.PATH,
        RUNNER_TEMP: dir,
        "INPUT_WORKING-DIRECTORY": "./api",
        "INPUT_FAIL-ON-ERROR": "false",
        "INPUT_PR-COMMENT": "false",
      },
    });
    assert.equal(res.exitCode, 1);
    assert.equal(res.processExitCode, 0);

    const bad = await runAction({
      log: () => {},
      env: { PATH: process.env.PATH, RUNNER_TEMP: dir },
    });
    assert.equal(bad.exitCode, 2);
    assert.equal(bad.processExitCode, 2);

    const outExit = path.join(dir, "out_exit");
    const exit2Inso = writeFakeInso(dir, `printf '%s\\n' '{"executions":[]}'\nexit 2`);
    const exit2Res = await runAction({
      binaryPath: exit2Inso,
      log: () => {},
      env: {
        PATH: process.env.PATH,
        RUNNER_TEMP: dir,
        GITHUB_OUTPUT: outExit,
        "INPUT_WORKING-DIRECTORY": "./api",
        "INPUT_PR-COMMENT": "false",
      },
    });
    assert.equal(exit2Res.exitCode, 3);
    assert.equal(exit2Res.processExitCode, 1);

    const outMissing = path.join(dir, "out_missing");
    const missingLogs = [];
    const missingRes = await runAction({
      log: (line) => missingLogs.push(line),
      env: {
        PATH: "/nonexistent",
        RUNNER_TEMP: dir,
        GITHUB_OUTPUT: outMissing,
        "INPUT_WORKING-DIRECTORY": "./api",
        "INPUT_OFFLINE": "true",
        "INPUT_INSO-VERSION": "99.99.99",
      },
    });
    assert.equal(missingRes.exitCode, 3);
    assert.ok(fs.readFileSync(outMissing, "utf8").includes("exit-code=3"));
    assert.ok(missingLogs.length > 0);

    const secretTok = "ghp_BOUNDARYSECRETTOKEN9876543210";
    const boundaryInso = writeFakeInso(
      dir,
      `printf '%s%s\\n' '${"x".repeat(990)}' '${secretTok}' >&2\nprintf 'not-json\\n'`
    );
    const boundaryRes = await runAction({
      binaryPath: boundaryInso,
      log: () => {},
      env: {
        PATH: process.env.PATH,
        RUNNER_TEMP: dir,
        "INPUT_WORKING-DIRECTORY": "./api",
        "INPUT_GITHUB-TOKEN": secretTok,
        "INPUT_PR-COMMENT": "false",
      },
    });
    assert.equal(boundaryRes.exitCode, 3);
    assert.equal(boundaryRes.report.run_error.message.includes("ghp_BOUNDA"), false);

    let offlineHits = 0;
    const offlineServer = http.createServer((_req, res) => {
      offlineHits += 1;
      res.writeHead(500);
      res.end();
    });
    await new Promise((r) => offlineServer.listen(0, "127.0.0.1", r));
    const offlineUrl = `http://127.0.0.1:${offlineServer.address().port}`;
    try {
      const eventFile = path.join(dir, "offline_event.json");
      fs.writeFileSync(eventFile, JSON.stringify({ pull_request: { number: 3 } }), "utf8");
      const okInso = writeFakeInso(dir, `printf '%s\\n' '{"executions":[]}'`);
      const offRes = await runAction({
        binaryPath: okInso,
        allowHttp: true,
        log: () => {},
        env: {
          PATH: process.env.PATH,
          RUNNER_TEMP: dir,
          GITHUB_EVENT_PATH: eventFile,
          GITHUB_REPOSITORY: "o/r",
          GITHUB_SERVER_URL: offlineUrl,
          GITHUB_API_URL: offlineUrl,
          ACTIONS_RESULTS_URL: offlineUrl,
          ACTIONS_RUNTIME_TOKEN: makeFakeJwt(),
          "INPUT_WORKING-DIRECTORY": "./api",
          "INPUT_OFFLINE": "true",
          "INPUT_GITHUB-TOKEN": "tok",
          "INPUT_PR-COMMENT": "true",
          "INPUT_UPLOAD-ARTIFACT": "true",
        },
      });
      assert.equal(offRes.exitCode, 0);
      assert.equal(offlineHits, 0);
    } finally {
      offlineServer.closeAllConnections();
      await new Promise((r) => offlineServer.close(r));
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
