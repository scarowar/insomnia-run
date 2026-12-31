import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  buildCacheKey,
  compressZstdStream,
  decompressZstdStream,
  downloadWithAllowlist,
  ensureInso,
  extractInsoBinary,
  resolveAssetInfo,
  restoreInsoFromCache,
  saveInsoToCache,
  sha256Buffer,
} from "../inso.mjs";
import { runPost } from "../post.mjs";
import { buildZipBuffer, extractZipSingleEntry } from "../zip.mjs";

function makeCorruptZip(name, extAttr = 0) {
  const nameBuf = Buffer.from(name, "utf8");
  const local = Buffer.alloc(30);
  local.writeUInt32LE(0x04034b50, 0);
  local.writeUInt16LE(20, 4);
  local.writeUInt16LE(nameBuf.length, 26);

  const central = Buffer.alloc(46);
  central.writeUInt32LE(0x02014b50, 0);
  central.writeUInt16LE(20, 4);
  central.writeUInt16LE(20, 6);
  central.writeUInt16LE(nameBuf.length, 28);
  central.writeUInt32LE(extAttr >>> 0, 38);

  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(1, 8);
  eocd.writeUInt16LE(1, 10);
  eocd.writeUInt32LE(central.length + nameBuf.length, 12);
  eocd.writeUInt32LE(local.length + nameBuf.length, 16);
  return Buffer.concat([local, nameBuf, central, nameBuf, eocd]);
}

test("resolveAssetInfo maps Linux, macOS, and Windows x64", () => {
  assert.equal(resolveAssetInfo("13.3.1", "linux", "x64").asset, "inso-linux-x64-13.3.1.tar.xz");
  assert.equal(resolveAssetInfo("13.3.1", "darwin", "arm64").asset, "inso-macos-13.3.1.zip");
  assert.equal(resolveAssetInfo("13.3.1", "win32", "x64").exeName, "inso.exe");
  assert.throws(() => resolveAssetInfo("13.3.1", "linux", "arm64"));
});

test("zstd stream round-trips with 1 MiB chunkSize", async () => {
  const payload = Buffer.from("insomnia-run-zstd-payload-".repeat(20_000), "utf8");
  const compressed = await compressZstdStream(payload);
  assert.ok(compressed.length < payload.length);
  const restored = await decompressZstdStream(compressed);
  assert.deepEqual(restored, payload);
});

test("pure-Node ZIP extractor verifies CRC and rejects zip-slip and symlinks", () => {
  const data = Buffer.from("#!/bin/sh\necho ok\n", "utf8");
  const zip = buildZipBuffer([{ name: "bin/inso", data }]);
  const extracted = extractZipSingleEntry(zip, (name) => name.endsWith("/inso"));
  assert.deepEqual(extracted.data, data);

  assert.throws(() => extractZipSingleEntry(makeCorruptZip("../evil/inso"), () => true), /Unsafe ZIP/);
  assert.throws(
    () => extractZipSingleEntry(makeCorruptZip("inso", 0xa0000000), () => true),
    /symlink/
  );
  assert.throws(
    () => extractZipSingleEntry(makeCorruptZip("inso", 0x10000000), () => true),
    /special/
  );
  assert.throws(
    () => extractZipSingleEntry(makeCorruptZip("."), () => true),
    /Unsafe ZIP/
  );
  const mismatchedLfh = Buffer.from(zip);
  const nameIdx = mismatchedLfh.indexOf(Buffer.from("bin/inso", "utf8"));
  mismatchedLfh.write("bin/evil", nameIdx, "utf8");
  assert.throws(
    () => extractZipSingleEntry(mismatchedLfh, () => true),
    /does not match/
  );
  const fakeComment = Buffer.alloc(22);
  fakeComment.writeUInt32LE(0x06054b50, 0);
  const withComment = Buffer.concat([zip, fakeComment]);
  withComment.writeUInt16LE(fakeComment.length, zip.length - 2);
  assert.deepEqual(extractZipSingleEntry(withComment, (name) => name.endsWith("/inso")).data, data);
  const extractedInso = extractInsoBinary(zip, { kind: "zip", exeName: "inso" });
  assert.deepEqual(extractedInso, data);
});

test("Cache v2 Twirp save and restore round-trip over loopback HTTP", async () => {
  const store = new Map();
  let server;
  let baseUrl = "";
  server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const body = Buffer.concat(chunks);
      if (req.url === "/twirp/github.actions.results.api.v1.CacheService/CreateCacheEntry") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, signed_upload_url: `${baseUrl}/blob/item` }));
        return;
      }
      if (req.url === "/blob/item" && req.method === "PUT") {
        store.set("item", body);
        res.writeHead(201);
        res.end();
        return;
      }
      if (req.url === "/twirp/github.actions.results.api.v1.CacheService/FinalizeCacheEntryUpload") {
        const parsed = JSON.parse(body.toString("utf8"));
        assert.equal(typeof parsed.size_bytes, "string");
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true }));
        return;
      }
      if (req.url === "/twirp/github.actions.results.api.v1.CacheService/GetCacheEntryDownloadURL") {
        if (!store.has("item")) {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ ok: false }));
          return;
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, signed_download_url: `${baseUrl}/blob/item` }));
        return;
      }
      if (req.url === "/blob/item" && req.method === "GET") {
        const blob = store.get("item");
        const range = req.headers.range;
        if (range) {
          const match = /bytes=([0-9]+)-([0-9]+)/.exec(range);
          const start = Number(match[1]);
          const end = Math.min(blob.length - 1, Number(match[2]));
          res.writeHead(206, {
            "Content-Range": `bytes ${start}-${end}/${blob.length}`,
            "Content-Length": String(end - start + 1),
          });
          res.end(blob.subarray(start, end + 1));
          return;
        }
        res.writeHead(200);
        res.end(blob);
        return;
      }
      res.writeHead(404);
      res.end();
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "insomnia-run-cache-"));
  try {
    const binPath = path.join(dir, "inso");
    const rawBin = Buffer.from("fake-inso-binary-content-".repeat(1000), "utf8");
    const expectedSha = sha256Buffer(rawBin);
    fs.writeFileSync(binPath, rawBin);

    const key = buildCacheKey("inso-linux-x64-13.3.1.tar.xz", expectedSha);
    const saved = await saveInsoToCache({
      key,
      binaryPath: binPath,
      resultsUrl: baseUrl,
      runtimeToken: "tok",
    });
    assert.equal(saved, true);

    const restored = await restoreInsoFromCache({
      key,
      resultsUrl: baseUrl,
      runtimeToken: "tok",
      expectedBinSha256: expectedSha,
    });
    assert.deepEqual(restored, rawBin);

    const mismatch = await restoreInsoFromCache({
      key,
      resultsUrl: baseUrl,
      runtimeToken: "tok",
      expectedBinSha256: "0".repeat(64),
    });
    assert.equal(mismatch, null);

    const postRes = await runPost({
      env: {
        "STATE_inso-cache-key": key,
        "STATE_inso-cache-binary": binPath,
        ACTIONS_RESULTS_URL: baseUrl,
        ACTIONS_RUNTIME_TOKEN: "tok",
      },
    });
    assert.equal(postRes.saved, true);

    const missingSave = await saveInsoToCache({
      key,
      binaryPath: path.join(dir, "does-not-exist"),
      resultsUrl: baseUrl,
      runtimeToken: "tok",
    });
    assert.equal(missingSave, false);

    const dangling = path.join(dir, "dangling");
    fs.symlinkSync(path.join(dir, "missing-target"), dangling);
    await assert.rejects(
      () =>
        saveInsoToCache({
          key,
          binaryPath: dangling,
          resultsUrl: baseUrl,
          runtimeToken: "tok",
        }),
      /ELOOP/
    );
  } finally {
    server.closeAllConnections();
    await new Promise((r) => server.close(r));
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("downloadWithAllowlist enforces origin allowlist and ensureInso checks SHA-256", async () => {
  await assert.rejects(
    () =>
      downloadWithAllowlist({
        url: "https://evil.example/inso.zip",
        allowedOrigins: new Set(["https://github.com"]),
      }),
    /not allowed/
  );
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "insomnia-run-dl-"));
  try {
    const manifestPath = path.join(dir, "checksums.json");
    fs.writeFileSync(manifestPath, "{}", "utf8");
    const archivePath = path.join(dir, "inso.zip");
    const fakeData = Buffer.from("not-the-right-hash", "utf8");
    fs.writeFileSync(archivePath, fakeData);
    await assert.rejects(
      () =>
        ensureInso({
          manifestPath,
          env: { RUNNER_TEMP: dir },
          config: {
            insoVersion: "13.3.1",
            insoArchive: archivePath,
            insoSha256: "a".repeat(64),
            cacheInso: false,
            offline: true,
          },
        }),
      /SHA-256 verification failed/
    );
    const customZip = buildZipBuffer([{ name: "inso", data: Buffer.from("custom-bin", "utf8") }]);
    const customZipPath = path.join(dir, "custom.zip");
    fs.writeFileSync(customZipPath, customZip);
    const symlinkPath = path.join(dir, "sym.zip");
    fs.symlinkSync(customZipPath, symlinkPath);
    await assert.rejects(() =>
      ensureInso({
        manifestPath,
        env: { RUNNER_TEMP: dir },
        config: {
          insoVersion: "13.3.1",
          insoArchive: symlinkPath,
          insoSha256: sha256Buffer(customZip),
          cacheInso: false,
          offline: true,
        },
      })
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
