import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import os from "node:os";
import path from "node:path";
import { Readable, Writable } from "node:stream";
import { pipeline } from "node:stream/promises";
import zlib from "node:zlib";
import { httpRequest } from "./github.mjs";
import { sanitizeChildEnv } from "./runner.mjs";
import { extractZipSingleEntry } from "./zip.mjs";

const MAX_ARCHIVE_BYTES = 256 * 1024 * 1024;
const MAX_BINARY_BYTES = 512 * 1024 * 1024;
const ZSTD_CHUNK_SIZE = 1024 * 1024;
const CACHE_RANGE_SIZE = 8 * 1024 * 1024;
const CACHE_TWIRP_PREFIX = "/twirp/github.actions.results.api.v1.CacheService";
const CACHE_USER_AGENT = "@actions/cache-6.3.0";

const OFFICIAL_RELEASE_ORIGINS = new Set([
  "https://github.com",
  "https://objects.githubusercontent.com",
  "https://release-assets.githubusercontent.com",
]);

export function resolveAssetInfo(version, platform = process.platform, arch = process.arch) {
  if (platform === "linux" && arch === "x64") {
    return {
      asset: `inso-linux-x64-${version}.tar.xz`,
      binKey: `inso-linux-x64-${version}.bin`,
      exeName: "inso",
      kind: "tar.xz",
    };
  }
  if (platform === "darwin" && (arch === "x64" || arch === "arm64")) {
    return {
      asset: `inso-macos-${version}.zip`,
      binKey: `inso-macos-${version}.bin`,
      exeName: "inso",
      kind: "zip",
    };
  }
  if (platform === "win32" && arch === "x64") {
    return {
      asset: `inso-windows-${version}.zip`,
      binKey: `inso-windows-${version}.bin`,
      exeName: "inso.exe",
      kind: "zip",
    };
  }
  throw new Error(`Automatic Inso installation does not support ${platform}-${arch}.`);
}

function readRegularFileBounded(filePath, maxBytes) {
  const flags =
    fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0) | (fs.constants.O_NONBLOCK || 0);
  const fd = fs.openSync(filePath, flags);
  try {
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      throw new Error(`Expected regular file: ${filePath}`);
    }
    if (stat.size > maxBytes) {
      throw new Error(`File exceeds maximum allowed size (${maxBytes} bytes): ${filePath}`);
    }
    return fs.readFileSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}

export function loadChecksums(manifestPath) {
  if (!fs.existsSync(manifestPath)) {
    return {};
  }
  return JSON.parse(readRegularFileBounded(manifestPath, 1024 * 1024).toString("utf8"));
}

export function sha256Buffer(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex");
}

export function sha256FileSync(filePath) {
  const hash = crypto.createHash("sha256");
  const fd = fs.openSync(
    filePath,
    fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0) | (fs.constants.O_NONBLOCK || 0)
  );
  try {
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      throw new Error(`Expected regular file: ${filePath}`);
    }
    const buf = Buffer.alloc(1024 * 1024);
    while (true) {
      const read = fs.readSync(fd, buf, 0, buf.length, null);
      if (read === 0) {
        break;
      }
      hash.update(buf.subarray(0, read));
    }
    return hash.digest("hex");
  } finally {
    fs.closeSync(fd);
  }
}

export function buildCacheKey(asset, expectedSha256) {
  const digestPrefix = expectedSha256 ? expectedSha256.slice(0, 16) : "unpinned";
  return `insomnia-run-inso-zstd-v1-${asset}-${digestPrefix}`;
}

function getPreinstalledVersion(expectedVersion, env = process.env) {
  const res = spawnSync("inso", ["--version"], {
    shell: false,
    encoding: "utf8",
    timeout: 15_000,
    env: sanitizeChildEnv(env),
  });
  if (res.error || res.status !== 0) {
    return null;
  }
  const lines = `${res.stdout || ""}\n${res.stderr || ""}`
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  const last = lines[lines.length - 1] || "";
  const match = /^(?:inso\s+)?v?([0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?)$/.exec(last);
  if (match && match[1] === expectedVersion) {
    return "inso";
  }
  return null;
}

function writeExecutableAtomic(destPath, data) {
  fs.mkdirSync(path.dirname(destPath), { recursive: true });
  const tmpPath = `${destPath}.tmp-${process.pid}-${crypto.randomBytes(6).toString("hex")}`;
  const flags =
    fs.constants.O_WRONLY |
    fs.constants.O_CREAT |
    fs.constants.O_EXCL |
    (fs.constants.O_NOFOLLOW || 0);
  const fd = fs.openSync(tmpPath, flags, 0o755);
  try {
    fs.writeFileSync(fd, data);
    fs.closeSync(fd);
    fs.renameSync(tmpPath, destPath);
  } catch (err) {
    try {
      fs.closeSync(fd);
    } catch {
      // Already closed.
    }
    fs.rmSync(tmpPath, { force: true });
    throw err;
  }
}

function validateDownloadUrl(current, allowedOrigins, allowHttp) {
  const schemeOk = allowHttp
    ? current.protocol === "https:" || current.protocol === "http:"
    : current.protocol === "https:";
  if (!schemeOk) {
    throw new Error(`Refusing non-HTTPS download URL: ${current.protocol}`);
  }
  if (current.username || current.password) {
    throw new Error("Refusing download URL containing userinfo.");
  }
  if (!allowedOrigins.has(current.origin)) {
    throw new Error(`Download origin not allowed: ${current.origin}`);
  }
}

export async function downloadWithAllowlist({
  url,
  allowedOrigins,
  maxBytes = MAX_ARCHIVE_BYTES,
  allowHttp = false,
  maxRedirects = 5,
}) {
  let current = new URL(url);
  for (let hop = 0; hop <= maxRedirects; hop += 1) {
    validateDownloadUrl(current, allowedOrigins, allowHttp);
    const res = await httpRequest({
      url: current.toString(),
      method: "GET",
      maxBytes,
      timeoutMs: 60_000,
      headers: { "User-Agent": "insomnia-run/1.0" },
    });
    if (res.status >= 300 && res.status < 400 && res.headers.location) {
      current = new URL(res.headers.location, current);
      continue;
    }
    if (res.status !== 200) {
      throw new Error(`Download failed with HTTP ${res.status}.`);
    }
    return res.body;
  }
  throw new Error("Too many redirects while downloading Inso.");
}

function collectTarMatches(dir, exeName, state) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isSymbolicLink()) {
      throw new Error(`Refusing symlink in tar.xz archive: ${entry.name}`);
    }
    if (entry.isDirectory()) {
      collectTarMatches(full, exeName, state);
      continue;
    }
    const stat = fs.lstatSync(full);
    if (!stat.isFile()) {
      throw new Error(`Refusing non-regular entry in tar.xz archive: ${entry.name}`);
    }
    if (stat.nlink > 1) {
      throw new Error(`Refusing hardlink in tar.xz archive: ${entry.name}`);
    }
    state.totalBytes += stat.size;
    if (state.totalBytes > MAX_BINARY_BYTES) {
      throw new Error("Extracted tar.xz archive exceeds size limit.");
    }
    if (entry.name === exeName) {
      state.found.push(full);
    }
  }
}

function extractTarXzSingleBinary(archiveBuf, exeName) {
  const workDir = fs.mkdtempSync(path.join(os.tmpdir(), "insomnia-run-tar-"));
  try {
    const archivePath = path.join(workDir, "archive.tar.xz");
    const outDir = path.join(workDir, "out");
    fs.writeFileSync(archivePath, archiveBuf, { mode: 0o600 });
    fs.mkdirSync(outDir, { mode: 0o700 });
    const res = spawnSync("tar", ["-xJf", archivePath, "-C", outDir], {
      shell: false,
      encoding: "utf8",
      timeout: 60_000,
    });
    if (res.error || res.status !== 0) {
      throw new Error(`Failed to extract tar.xz archive: ${res.stderr || res.error?.message || res.status}`);
    }
    const state = { found: [], totalBytes: 0 };
    collectTarMatches(outDir, exeName, state);
    if (state.found.length !== 1) {
      throw new Error(`Expected exactly 1 ${exeName} binary in tar.xz archive, found ${state.found.length}.`);
    }
    return readRegularFileBounded(state.found[0], MAX_BINARY_BYTES);
  } finally {
    fs.rmSync(workDir, { recursive: true, force: true });
  }
}

export function extractInsoBinary(archiveBuf, assetInfo) {
  if (assetInfo.kind === "zip") {
    const { data } = extractZipSingleEntry(
      archiveBuf,
      (name) => path.posix.basename(name.replace(/\\/g, "/")) === assetInfo.exeName,
      { maxBytes: MAX_BINARY_BYTES }
    );
    return data;
  }
  return extractTarXzSingleBinary(archiveBuf, assetInfo.exeName);
}

async function cacheTwirp(resultsUrl, method, runtimeToken, payload) {
  const url = `${resultsUrl.replace(/\/+$/, "")}${CACHE_TWIRP_PREFIX}/${method}`;
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  const res = await httpRequest({
    url,
    method: "POST",
    body,
    timeoutMs: 15_000,
    headers: {
      Authorization: `Bearer ${runtimeToken}`,
      "Content-Type": "application/json",
      "Content-Length": String(body.length),
      "User-Agent": CACHE_USER_AGENT,
    },
  });
  if (res.status < 200 || res.status >= 300) {
    throw new Error(`Cache v2 ${method} failed with HTTP ${res.status}.`);
  }
  return res.body.length > 0 ? JSON.parse(res.body.toString("utf8")) : {};
}

async function downloadRangeBuffer(url, totalSize, concurrency = 8) {
  const ranges = [];
  for (let start = 0; start < totalSize; start += CACHE_RANGE_SIZE) {
    ranges.push({ start, end: Math.min(totalSize - 1, start + CACHE_RANGE_SIZE - 1) });
  }
  const results = new Array(ranges.length);
  let nextIdx = 0;
  const worker = async () => {
    while (nextIdx < ranges.length) {
      const idx = nextIdx;
      nextIdx += 1;
      const { start, end } = ranges[idx];
      const expectedLen = end - start + 1;
      const res = await httpRequest({
        url,
        method: "GET",
        timeoutMs: 60_000,
        maxBytes: expectedLen + 1024,
        headers: { Range: `bytes=${start}-${end}`, "User-Agent": CACHE_USER_AGENT },
      });
      if (res.status !== 206 || res.body.length !== expectedLen) {
        throw new Error(`Cache range GET failed with HTTP ${res.status} (got ${res.body.length} bytes).`);
      }
      results[idx] = res.body;
    }
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, ranges.length) }, worker));
  return Buffer.concat(results);
}

export async function decompressZstdStream(compressedBuf, maxBytes = MAX_BINARY_BYTES) {
  const chunks = [];
  let total = 0;
  const decompressor = zlib.createZstdDecompress({ chunkSize: ZSTD_CHUNK_SIZE });
  const sink = new Writable({
    write(chunk, _enc, cb) {
      total += chunk.length;
      if (total > maxBytes) {
        cb(new Error("Decompressed cache entry exceeds size limit."));
        return;
      }
      chunks.push(chunk);
      cb();
    },
  });
  await pipeline(Readable.from([compressedBuf]), decompressor, sink);
  return Buffer.concat(chunks);
}

export async function compressZstdStream(rawBuf) {
  const chunks = [];
  const compressor = zlib.createZstdCompress({
    chunkSize: ZSTD_CHUNK_SIZE,
    params: { [zlib.constants.ZSTD_c_compressionLevel]: 3 },
  });
  const sink = new Writable({
    write(chunk, _enc, cb) {
      chunks.push(chunk);
      cb();
    },
  });
  await pipeline(Readable.from([rawBuf]), compressor, sink);
  return Buffer.concat(chunks);
}

export async function restoreInsoFromCache({ key, resultsUrl, runtimeToken, expectedBinSha256 }) {
  if (!resultsUrl || !runtimeToken) {
    return null;
  }
  const resp = await cacheTwirp(resultsUrl, "GetCacheEntryDownloadURL", runtimeToken, {
    key,
    restore_keys: [],
    version: "zstd-v1",
  });
  if (!resp.ok || !resp.signed_download_url) {
    return null;
  }
  const probe = await httpRequest({
    url: resp.signed_download_url,
    method: "GET",
    timeoutMs: 60_000,
    maxBytes: MAX_ARCHIVE_BYTES,
    headers: { Range: "bytes=0-0", "User-Agent": CACHE_USER_AGENT },
  });
  const contentRange = String(probe.headers["content-range"] || "");
  const sizeMatch = /\/([0-9]+)$/.exec(contentRange);
  let compressed;
  if (probe.status === 206 && sizeMatch) {
    const totalSize = Number(sizeMatch[1]);
    if (totalSize > MAX_ARCHIVE_BYTES) {
      return null;
    }
    compressed = await downloadRangeBuffer(resp.signed_download_url, totalSize);
  } else if (probe.status === 200) {
    compressed = probe.body;
  } else {
    return null;
  }
  const binary = await decompressZstdStream(compressed);
  if (expectedBinSha256 && sha256Buffer(binary) !== expectedBinSha256) {
    return null;
  }
  return binary;
}

export async function saveInsoToCache({ key, binaryPath, resultsUrl, runtimeToken }) {
  if (!resultsUrl || !runtimeToken) {
    return false;
  }
  let raw;
  try {
    raw = readRegularFileBounded(binaryPath, MAX_BINARY_BYTES);
  } catch (err) {
    if (err && err.code === "ENOENT") {
      return false;
    }
    throw err;
  }
  const compressed = await compressZstdStream(raw);
  const created = await cacheTwirp(resultsUrl, "CreateCacheEntry", runtimeToken, {
    key,
    version: "zstd-v1",
  });
  if (!created.ok || !created.signed_upload_url) {
    return false;
  }
  const parsed = new URL(created.signed_upload_url);
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    throw new Error(`Unsupported cache upload URL scheme: ${parsed.protocol}`);
  }
  const mod = parsed.protocol === "http:" ? http : https;
  const uploadStatus = await new Promise((resolve, reject) => {
    const req = mod.request(
      parsed,
      {
        method: "PUT",
        timeout: 60_000,
        headers: {
          "Content-Type": "application/octet-stream",
          "Content-Length": String(compressed.length),
          "x-ms-blob-type": "BlockBlob",
        },
      },
      (res) => {
        res.resume();
        res.on("end", () => resolve(res.statusCode ?? 0));
      }
    );
    req.on("timeout", () => req.destroy(new Error("Cache upload timed out.")));
    req.on("error", reject);
    req.end(compressed);
  });
  if (uploadStatus < 200 || uploadStatus >= 300) {
    return false;
  }
  const finalized = await cacheTwirp(resultsUrl, "FinalizeCacheEntryUpload", runtimeToken, {
    key,
    version: "zstd-v1",
    size_bytes: String(compressed.length),
  });
  return Boolean(finalized.ok);
}

function tryReuseExistingBinary({ config, installPath, expectedBinSha, env }) {
  if (!config.insoArchive && !config.insoSha256) {
    const preinstalled = getPreinstalledVersion(config.insoVersion, env);
    if (preinstalled) {
      return { binaryPath: preinstalled, source: "preinstalled", cacheState: null };
    }
  }
  if (expectedBinSha && fs.existsSync(installPath)) {
    try {
      if (sha256FileSync(installPath) === expectedBinSha) {
        return { binaryPath: installPath, source: "reused", cacheState: null };
      }
    } catch {
      return null;
    }
  }
  return null;
}

async function fetchArchiveBuffer({ config, assetInfo, expectedArchiveSha, allowHttp }) {
  if (config.insoArchive && !/^https?:\/\//i.test(config.insoArchive)) {
    return readRegularFileBounded(config.insoArchive, MAX_ARCHIVE_BYTES);
  }
  if (config.offline) {
    throw new Error("Offline mode requires a preinstalled Inso binary or local inso-archive.");
  }
  if (!expectedArchiveSha) {
    throw new Error(`No trusted SHA-256 pinned for ${assetInfo.asset}. Pass inso-sha256.`);
  }
  const url = config.insoArchive
    ? config.insoArchive
    : `https://github.com/Kong/insomnia/releases/download/core@${config.insoVersion}/${assetInfo.asset}`;
  const allowedOrigins = config.insoArchive
    ? new Set([new URL(config.insoArchive).origin])
    : OFFICIAL_RELEASE_ORIGINS;
  return downloadWithAllowlist({ url, allowedOrigins, allowHttp });
}

async function tryRestoreCachedBinary({ config, cacheKey, installPath, expectedBinSha, env }) {
  const canUseCache =
    config.cacheInso &&
    !config.offline &&
    Boolean(expectedBinSha) &&
    Boolean(env.ACTIONS_RESULTS_URL) &&
    Boolean(env.ACTIONS_RUNTIME_TOKEN);
  if (!canUseCache) {
    return null;
  }
  try {
    const cachedBinary = await restoreInsoFromCache({
      key: cacheKey,
      resultsUrl: env.ACTIONS_RESULTS_URL,
      runtimeToken: env.ACTIONS_RUNTIME_TOKEN,
      expectedBinSha256: expectedBinSha,
    });
    if (cachedBinary) {
      writeExecutableAtomic(installPath, cachedBinary);
      return { binaryPath: installPath, source: "cache", cacheState: null };
    }
  } catch {
    return null;
  }
  return null;
}

export async function ensureInso({
  config,
  manifestPath,
  env = process.env,
  allowHttp = false,
}) {
  const assetInfo = resolveAssetInfo(config.insoVersion);
  const checksums = loadChecksums(manifestPath);
  const bundledArchiveSha = checksums[assetInfo.asset] || "";
  const bundledBinSha = checksums[assetInfo.binKey] || "";

  if (!config.insoArchive && config.insoSha256 && bundledArchiveSha && config.insoSha256 !== bundledArchiveSha) {
    throw new Error("inso-sha256 does not match the bundled checksum for this release.");
  }
  const expectedArchiveSha = config.insoSha256 || bundledArchiveSha;
  const expectedBinSha = config.insoArchive ? "" : bundledBinSha;

  const runnerTemp = env.RUNNER_TEMP || os.tmpdir();
  const installPath = path.join(runnerTemp, "insomnia-run-inso", "bin", assetInfo.exeName);
  const reused = tryReuseExistingBinary({ config, installPath, expectedBinSha, env });
  if (reused) {
    return reused;
  }

  const cacheKey = buildCacheKey(assetInfo.asset, expectedArchiveSha || expectedBinSha);
  const cached = await tryRestoreCachedBinary({ config, cacheKey, installPath, expectedBinSha, env });
  if (cached) {
    return cached;
  }

  const archiveBuf = await fetchArchiveBuffer({ config, assetInfo, expectedArchiveSha, allowHttp });
  if (expectedArchiveSha && sha256Buffer(archiveBuf) !== expectedArchiveSha) {
    throw new Error("Downloaded Inso archive SHA-256 verification failed.");
  }
  const binary = extractInsoBinary(archiveBuf, assetInfo);
  if (expectedBinSha && sha256Buffer(binary) !== expectedBinSha) {
    throw new Error("Extracted Inso binary SHA-256 verification failed.");
  }
  writeExecutableAtomic(installPath, binary);

  const shouldSave =
    config.cacheInso &&
    !config.offline &&
    Boolean(expectedBinSha) &&
    env.GITHUB_EVENT_NAME !== "issue_comment" &&
    env.GITHUB_EVENT_NAME !== "pull_request_target";

  return {
    binaryPath: installPath,
    source: "download",
    cacheState: shouldSave ? { key: cacheKey, binaryPath: installPath } : null,
  };
}
