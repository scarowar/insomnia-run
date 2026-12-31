import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  buildCommentMarker,
  resolveApiEndpoint,
  uploadArtifact,
  upsertPrComment,
} from "../github.mjs";
import { extractZipSingleEntry } from "../zip.mjs";

function makeFakeRuntimeJwt(runId, jobId) {
  const header = Buffer.from(JSON.stringify({ alg: "none" })).toString("base64url");
  const payload = Buffer.from(JSON.stringify({ scp: `Actions.Results:${runId}:${jobId}` })).toString(
    "base64url"
  );
  return `${header}.${payload}.sig`;
}

test("resolveApiEndpoint handles GitHub.com, GHEC, GHES, and rejects hostile URLs", () => {
  assert.deepEqual(resolveApiEndpoint("https://github.com", ""), {
    protocol: "https:",
    host: "api.github.com",
    basePath: "",
  });
  assert.deepEqual(resolveApiEndpoint("https://acme.ghe.com", ""), {
    protocol: "https:",
    host: "api.acme.ghe.com",
    basePath: "",
  });
  assert.deepEqual(resolveApiEndpoint("https://ghe.internal.corp", ""), {
    protocol: "https:",
    host: "ghe.internal.corp",
    basePath: "/api/v3",
  });
  assert.throws(() => resolveApiEndpoint("http://github.com", ""));
  assert.throws(() => resolveApiEndpoint("https://user:pass@ghe.internal", ""));
  assert.throws(() => resolveApiEndpoint("https://ghe.internal:0", ""));
  assert.throws(() => resolveApiEndpoint("", "https://api.github.com/%2e%2e/x"));
  assert.throws(() => resolveApiEndpoint("", "https://ghes.example.com/api/v3//"));
  assert.throws(() => resolveApiEndpoint("", "https://@api.github.com"));
  assert.throws(() => resolveApiEndpoint("https://github.com..", ""));
  assert.throws(() => resolveApiEndpoint("", "https://github.com../api/v3"));
  assert.throws(() => resolveApiEndpoint("", `https://api.github.com/${"%25".repeat(7)}2e%2e`));
});

test("upsertPrComment creates, skips unchanged, and updates comment via loopback", async () => {
  const comments = [];
  let patchCount = 0;
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const body = chunks.length > 0 ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : null;
      if (req.method === "GET" && req.url.startsWith("/repos/o/r/issues/7/comments")) {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify(comments));
        return;
      }
      if (req.method === "POST" && req.url === "/repos/o/r/issues/7/comments") {
        const created = { id: 101, body: body.body };
        comments.push(created);
        res.writeHead(201, { "Content-Type": "application/json" });
        res.end(JSON.stringify(created));
        return;
      }
      if (req.method === "PATCH" && req.url === "/repos/o/r/issues/comments/101") {
        patchCount += 1;
        comments[0].body = body.body;
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify(comments[0]));
        return;
      }
      res.writeHead(404);
      res.end();
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const endpoint = { protocol: "http:", host: `127.0.0.1:${server.address().port}`, basePath: "" };
  const marker = buildCommentMarker({ workflow: "CI", job: "test", tag: "default" });
  try {
    const created = await upsertPrComment({
      repo: "o/r",
      issueNumber: 7,
      token: "tok",
      markdown: "pass 1",
      marker,
      endpoint,
    });
    assert.deepEqual(created, { status: "created", commentId: "101" });

    const unchanged = await upsertPrComment({
      repo: "o/r",
      issueNumber: 7,
      token: "tok",
      markdown: "pass 1",
      marker,
      endpoint,
    });
    assert.deepEqual(unchanged, { status: "unchanged", commentId: "101" });
    assert.equal(patchCount, 0);

    const updated = await upsertPrComment({
      repo: "o/r",
      issueNumber: 7,
      token: "tok",
      markdown: "pass 2",
      marker,
      endpoint,
    });
    assert.deepEqual(updated, { status: "updated", commentId: "101" });
    assert.equal(patchCount, 1);
  } finally {
    server.closeAllConnections();
    await new Promise((r) => server.close(r));
  }
});

test("upsertPrComment ignores quoted marker, paginates, and does not retry POST 502", async () => {
  const calls = [];
  let postCount = 0;
  const marker = buildCommentMarker({ workflow: "CI", job: "test", tag: "default" });
  let baseUrl = "";
  const server = http.createServer((req, res) => {
    calls.push(`${req.method} ${req.url}`);
    req.resume();
    req.on("end", () => {
      if (req.method === "GET" && req.url.endsWith("per_page=100")) {
        res.writeHead(200, {
          "Content-Type": "application/json",
          Link: `<${baseUrl}/repos/o/r/issues/7/comments?per_page=100&page=2>; rel="next"`,
        });
        res.end(JSON.stringify([{ id: 42, body: `> quoting:\n> ${marker}\nhuman` }]));
        return;
      }
      if (req.method === "GET" && req.url.includes("page=2")) {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end("[]");
        return;
      }
      if (req.method === "POST") {
        postCount += 1;
        res.writeHead(502);
        res.end();
        return;
      }
      res.writeHead(404);
      res.end();
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
  const endpoint = { protocol: "http:", host: `127.0.0.1:${server.address().port}`, basePath: "" };
  try {
    await assert.rejects(() =>
      upsertPrComment({ repo: "o/r", issueNumber: 7, token: "tok", markdown: "x", marker, endpoint })
    );
    assert.equal(postCount, 1);
    assert.ok(calls.some((c) => c.includes("page=2")));
    assert.equal(calls.some((c) => c.startsWith("PATCH")), false);
  } finally {
    server.closeAllConnections();
    await new Promise((r) => server.close(r));
  }
});

test("uploadArtifact posts pure-Node ZIP and finalizes with sha256", async () => {
  let uploadedZip = null;
  let finalizePayload = null;
  let baseUrl = "";
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const body = Buffer.concat(chunks);
      if (req.url === "/twirp/github.actions.results.api.v1.ArtifactService/CreateArtifact") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, signed_upload_url: `${baseUrl}/upload/art.zip` }));
        return;
      }
      if (req.url === "/upload/art.zip" && req.method === "PUT") {
        assert.equal(req.headers["x-ms-blob-type"], "BlockBlob");
        uploadedZip = body;
        res.writeHead(201);
        res.end();
        return;
      }
      if (req.url === "/twirp/github.actions.results.api.v1.ArtifactService/FinalizeArtifact") {
        finalizePayload = JSON.parse(body.toString("utf8"));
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "insomnia-run-art-"));
  try {
    fs.writeFileSync(path.join(dir, "report.json"), '{"ok":true}\n', "utf8");
    fs.writeFileSync(path.join(dir, "report.md"), "# ok\n", "utf8");
    const result = await uploadArtifact({
      name: "insomnia-run-reports",
      reportDir: dir,
      resultsUrl: baseUrl,
      runtimeToken: makeFakeRuntimeJwt("run-1", "job-2"),
    });
    assert.equal(result.uploaded, true);
    assert.equal(finalizePayload.hash, `sha256:${result.sha256}`);
    assert.equal(finalizePayload.size, String(uploadedZip.length));
    const entry = extractZipSingleEntry(uploadedZip, (n) => n === "report.json");
    assert.equal(entry.data.toString("utf8"), '{"ok":true}\n');
  } finally {
    server.closeAllConnections();
    await new Promise((r) => server.close(r));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
