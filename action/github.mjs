import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import path from "node:path";
import { buildZipBuffer } from "./zip.mjs";

const CTRL_OR_SPACE_RE = /[\u0000-\u0020\u007f]/;
const REPO_SLUG_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const MAX_RESPONSE_BYTES = 10 * 1024 * 1024;
const DEFAULT_RETRY_BUDGET_MS = 10_000;
const MAX_COMMENT_PAGES = 10;
const ARTIFACT_TWIRP_PREFIX = "/twirp/github.actions.results.api.v1.ArtifactService";

function validateRepoSlug(repo) {
  if (!REPO_SLUG_RE.test(repo)) {
    throw new Error("Invalid repository slug.");
  }
  const [owner, name] = repo.split("/");
  if (owner === "." || owner === ".." || name === "." || name === "..") {
    throw new Error("Invalid repository slug.");
  }
  return repo;
}

function hasInvalidApiPath(pathname) {
  if (pathname.includes("//")) {
    return true;
  }
  let decoded = pathname;
  for (let i = 0; i < 32; i += 1) {
    let next;
    try {
      next = decodeURIComponent(decoded);
    } catch {
      return true;
    }
    if (next === decoded) {
      break;
    }
    decoded = next;
  }
  if (decoded !== pathname && decoded.includes("%")) {
    return true;
  }
  if (decoded.includes("\\") || decoded.includes("//")) {
    return true;
  }
  const segments = decoded.split("/");
  return segments.includes(".") || segments.includes("..");
}

function rawAuthorityAndPath(raw) {
  const withoutScheme = raw.replace(/^[A-Za-z][A-Za-z0-9+.-]*:\/\//, "");
  const slashIdx = withoutScheme.indexOf("/");
  if (slashIdx === -1) {
    return { authority: withoutScheme, rawPath: "" };
  }
  return { authority: withoutScheme.slice(0, slashIdx), rawPath: withoutScheme.slice(slashIdx) };
}

function validateHttpsOrigin(raw, label, { allowHttp = false } = {}) {
  if (!raw || CTRL_OR_SPACE_RE.test(raw)) {
    throw new Error(`${label} must not be empty or contain control characters.`);
  }
  const { authority } = rawAuthorityAndPath(raw);
  if (authority.includes("@")) {
    throw new Error(`${label} must not contain userinfo.`);
  }
  const parsed = new URL(raw.replace(/\/+$/, ""));
  const allowedScheme = allowHttp
    ? parsed.protocol === "https:" || parsed.protocol === "http:"
    : parsed.protocol === "https:";
  if (!allowedScheme || !parsed.hostname) {
    throw new Error(`${label} must use https.`);
  }
  if (parsed.username || parsed.password) {
    throw new Error(`${label} must not contain userinfo.`);
  }
  if (parsed.search || parsed.hash) {
    throw new Error(`${label} must not contain query or fragment components.`);
  }
  if (/:0+(?:\/|$)/.test(raw)) {
    throw new Error(`${label} must not use port 0.`);
  }
  return parsed;
}

function resolveApiUrlEndpoint(apiUrl, allowHttp) {
  const parsed = validateHttpsOrigin(apiUrl, "GITHUB_API_URL", { allowHttp });
  if (parsed.hostname.toLowerCase().endsWith("..")) {
    throw new Error("GITHUB_API_URL contains an invalid hostname.");
  }
  const { rawPath } = rawAuthorityAndPath(apiUrl);
  const basePath = parsed.pathname.replace(/\/+$/, "");
  if (hasInvalidApiPath(rawPath) || hasInvalidApiPath(basePath)) {
    throw new Error("GITHUB_API_URL path must not contain invalid segments.");
  }
  return { protocol: parsed.protocol, host: parsed.host, basePath };
}

function resolveServerEndpoint(serverUrl, allowHttp) {
  const parsed = validateHttpsOrigin(serverUrl || "https://github.com", "GITHUB_SERVER_URL", { allowHttp });
  if (parsed.pathname.replace(/\/+$/, "")) {
    throw new Error("GITHUB_SERVER_URL must not include a path.");
  }
  const rawHost = parsed.hostname.toLowerCase();
  if (rawHost.endsWith("..")) {
    throw new Error("GITHUB_SERVER_URL contains an invalid hostname.");
  }
  const normalizedHost = rawHost.replace(/\.$/, "");
  if (normalizedHost === "github.com" || normalizedHost === "api.github.com") {
    if (parsed.port && parsed.port !== "443") {
      throw new Error("GITHUB_SERVER_URL for github.com must not override port.");
    }
    return { protocol: parsed.protocol, host: "api.github.com", basePath: "" };
  }
  if (normalizedHost.endsWith(".ghe.com")) {
    if (normalizedHost.startsWith("api.")) {
      throw new Error("GITHUB_SERVER_URL must be the tenant host, not api.*.");
    }
    if (parsed.port && parsed.port !== "443") {
      throw new Error("GITHUB_SERVER_URL for *.ghe.com must not override port.");
    }
    return { protocol: parsed.protocol, host: `api.${normalizedHost}`, basePath: "" };
  }
  return { protocol: parsed.protocol, host: parsed.host, basePath: "/api/v3" };
}

export function resolveApiEndpoint(serverUrl = "", apiUrl = "", { allowHttp = false } = {}) {
  return apiUrl ? resolveApiUrlEndpoint(apiUrl, allowHttp) : resolveServerEndpoint(serverUrl, allowHttp);
}

export function httpRequest({
  url,
  method = "GET",
  headers = {},
  body = null,
  timeoutMs = 15_000,
  maxBytes = MAX_RESPONSE_BYTES,
}) {
  const parsed = new URL(url);
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    return Promise.reject(new Error(`Unsupported URL scheme: ${parsed.protocol}`));
  }
  const mod = parsed.protocol === "http:" ? http : https;
  return new Promise((resolve, reject) => {
    let settled = false;
    let totalTimer = null;
    const done = (fn, value) => {
      if (settled) {
        return;
      }
      settled = true;
      if (totalTimer) {
        clearTimeout(totalTimer);
      }
      fn(value);
    };
    const req = mod.request(parsed, { method, headers }, (res) => {
      const chunks = [];
      let total = 0;
      res.on("data", (chunk) => {
        total += chunk.length;
        if (total > maxBytes) {
          req.destroy(new Error("HTTP response exceeded size limit."));
          return;
        }
        chunks.push(chunk);
      });
      res.on("end", () => {
        done(resolve, {
          status: res.statusCode ?? 0,
          headers: res.headers,
          body: Buffer.concat(chunks),
        });
      });
    });
    totalTimer = setTimeout(() => req.destroy(new Error("HTTP request timed out.")), timeoutMs);
    totalTimer.unref();
    req.on("error", (err) => done(reject, err));
    if (body !== null) {
      req.write(body);
    }
    req.end();
  });
}

function isRetryableStatus(method, status) {
  if (status === 429) {
    return true;
  }
  return status >= 500 && method !== "POST";
}

function buildApiHeaders(token, body) {
  const headers = {
    Accept: "application/vnd.github+json",
    "User-Agent": "insomnia-run/1.0",
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    headers["Content-Length"] = String(body.length);
  }
  return headers;
}

async function fetchOnceWithDeadline({ url, method, headers, body, deadlineMs }) {
  const remaining = deadlineMs - Date.now();
  if (remaining <= 0) {
    throw new Error("GitHub API retry deadline exceeded.");
  }
  const res = await httpRequest({ url, method, headers, body, timeoutMs: Math.min(15_000, remaining) });
  if (res.status >= 300 && res.status < 400) {
    throw new Error(`Refusing HTTP redirect (${res.status}).`);
  }
  return res;
}

async function apiJson({ endpoint, token, method = "GET", path: apiPath, payload = null, deadlineMs }) {
  const url = `${endpoint.protocol}//${endpoint.host}${endpoint.basePath}${apiPath}`;
  const body = payload === null ? null : Buffer.from(JSON.stringify(payload), "utf8");
  const headers = buildApiHeaders(token, body);
  let attempt = 0;
  while (true) {
    const res = await fetchOnceWithDeadline({ url, method, headers, body, deadlineMs });
    if (isRetryableStatus(method, res.status) && attempt < 2 && deadlineMs - Date.now() > 300) {
      attempt += 1;
      await new Promise((r) => setTimeout(r, 150 * attempt));
      continue;
    }
    if (res.status < 200 || res.status >= 300) {
      throw new Error(`GitHub API returned HTTP ${res.status}.`);
    }
    return res.body.length === 0 ? null : { data: JSON.parse(res.body.toString("utf8")), headers: res.headers };
  }
}

export function buildCommentMarker({ workflow = "", job = "", tag = "default" }) {
  const clean = (s) => String(s || "default").replace(/[^A-Za-z0-9._-]/g, "_").slice(0, 48);
  return `<!-- insomnia-run:${clean(workflow)}:${clean(job)}:${clean(tag)} -->`;
}

function parseNextPagePath(linkHeader, endpoint) {
  if (!linkHeader) {
    return null;
  }
  const match = /<([^>]+)>;\s*rel="next"/.exec(String(linkHeader));
  if (!match) {
    return null;
  }
  try {
    const nextUrl = new URL(match[1]);
    if (nextUrl.protocol !== endpoint.protocol || nextUrl.host !== endpoint.host) {
      return null;
    }
    if (endpoint.basePath && !nextUrl.pathname.startsWith(endpoint.basePath)) {
      return null;
    }
    const relPath = nextUrl.pathname.slice(endpoint.basePath.length) + nextUrl.search;
    return relPath.startsWith("/") ? relPath : null;
  } catch {
    return null;
  }
}

async function findExistingComment({ endpoint, token, repo, issueNumber, marker, deadlineMs }) {
  let listPath = `/repos/${repo}/issues/${issueNumber}/comments?per_page=100`;
  for (let page = 0; page < MAX_COMMENT_PAGES && listPath; page += 1) {
    const res = await apiJson({ endpoint, token, method: "GET", path: listPath, deadlineMs });
    if (!res || !Array.isArray(res.data)) {
      return null;
    }
    const hit = res.data.find(
      (item) =>
        typeof item?.body === "string" &&
        (item.body === marker || item.body.startsWith(`${marker}\n`))
    );
    if (hit && typeof hit.id === "number") {
      return hit;
    }
    listPath = parseNextPagePath(res.headers.link, endpoint);
  }
  return null;
}

export async function upsertPrComment({
  repo,
  issueNumber,
  token,
  markdown,
  marker,
  endpoint,
  retryBudgetMs = DEFAULT_RETRY_BUDGET_MS,
}) {
  if (!token || !repo || !issueNumber) {
    return { status: "skipped", commentId: "" };
  }
  validateRepoSlug(repo);
  const fullBody = `${marker}\n${markdown}`;
  const deadlineMs = Date.now() + retryBudgetMs;
  const existing = await findExistingComment({ endpoint, token, repo, issueNumber, marker, deadlineMs });
  if (existing) {
    if (existing.body === fullBody) {
      return { status: "unchanged", commentId: String(existing.id) };
    }
    await apiJson({
      endpoint,
      token,
      method: "PATCH",
      path: `/repos/${repo}/issues/comments/${existing.id}`,
      payload: { body: fullBody },
      deadlineMs,
    });
    return { status: "updated", commentId: String(existing.id) };
  }
  const created = await apiJson({
    endpoint,
    token,
    method: "POST",
    path: `/repos/${repo}/issues/${issueNumber}/comments`,
    payload: { body: fullBody },
    deadlineMs,
  });
  return { status: "created", commentId: created?.data?.id ? String(created.data.id) : "" };
}

function readRegularFileSync(filePath, maxBytes = 64 * 1024 * 1024) {
  const flags =
    fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0) | (fs.constants.O_NONBLOCK || 0);
  const fd = fs.openSync(filePath, flags);
  try {
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      throw new Error(`Expected regular file: ${filePath}`);
    }
    if (stat.size > maxBytes) {
      throw new Error(`File exceeds maximum allowed size: ${filePath}`);
    }
    return fs.readFileSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}

function decodeJwtPayload(token) {
  const parts = String(token || "").split(".");
  if (parts.length < 2) {
    return null;
  }
  try {
    return JSON.parse(Buffer.from(parts[1], "base64url").toString("utf8"));
  } catch {
    return null;
  }
}

function parseArtifactBackendIds(runtimeToken) {
  const payload = decodeJwtPayload(runtimeToken);
  const scopes = String(payload?.scp || "").split(/\s+/);
  for (const scope of scopes) {
    if (scope.startsWith("Actions.Results:")) {
      const parts = scope.split(":");
      if (parts.length >= 3 && parts[1] && parts[2]) {
        return { workflowRunBackendId: parts[1], workflowJobRunBackendId: parts[2] };
      }
    }
  }
  throw new Error("Could not extract Actions.Results backend IDs from ACTIONS_RUNTIME_TOKEN.");
}

async function twirpPost(baseUrl, servicePath, runtimeToken, payload) {
  const url = `${baseUrl.replace(/\/+$/, "")}${servicePath}`;
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  const res = await httpRequest({
    url,
    method: "POST",
    body,
    headers: {
      Authorization: `Bearer ${runtimeToken}`,
      "Content-Type": "application/json",
      "Content-Length": String(body.length),
      "User-Agent": "@actions/artifact-4.0.0",
    },
  });
  if (res.status < 200 || res.status >= 300) {
    throw new Error(`Artifact service returned HTTP ${res.status}.`);
  }
  return res.body.length > 0 ? JSON.parse(res.body.toString("utf8")) : {};
}

export async function uploadArtifact({
  name,
  reportDir,
  resultsUrl,
  runtimeToken,
  retentionDays = 14,
}) {
  if (!resultsUrl || !runtimeToken) {
    throw new Error("ACTIONS_RESULTS_URL and ACTIONS_RUNTIME_TOKEN are required for artifact upload.");
  }
  const backendIds = parseArtifactBackendIds(runtimeToken);
  const fileNames = fs.readdirSync(reportDir).sort();
  const entries = [];
  for (const fileName of fileNames) {
    const full = path.join(reportDir, fileName);
    const stat = fs.lstatSync(full);
    if (stat.isFile()) {
      entries.push({ name: fileName, data: readRegularFileSync(full) });
    }
  }
  if (entries.length === 0) {
    throw new Error("No report files found to upload.");
  }
  const zipBuf = buildZipBuffer(entries);
  const sha256 = crypto.createHash("sha256").update(zipBuf).digest("hex");
  const expiresAt = new Date(Date.now() + retentionDays * 86_400_000).toISOString();

  const created = await twirpPost(resultsUrl, `${ARTIFACT_TWIRP_PREFIX}/CreateArtifact`, runtimeToken, {
    workflow_run_backend_id: backendIds.workflowRunBackendId,
    workflow_job_run_backend_id: backendIds.workflowJobRunBackendId,
    name,
    version: 7,
    mime_type: "application/zip",
    expires_at: expiresAt,
  });
  if (!created.ok || !created.signed_upload_url) {
    throw new Error("Artifact creation failed.");
  }

  const putRes = await httpRequest({
    url: created.signed_upload_url,
    method: "PUT",
    body: zipBuf,
    timeoutMs: 60_000,
    headers: {
      "Content-Type": "application/zip",
      "Content-Length": String(zipBuf.length),
      "x-ms-blob-type": "BlockBlob",
    },
  });
  if (putRes.status < 200 || putRes.status >= 300) {
    throw new Error(`Artifact blob upload failed with HTTP ${putRes.status}.`);
  }

  await twirpPost(resultsUrl, `${ARTIFACT_TWIRP_PREFIX}/FinalizeArtifact`, runtimeToken, {
    workflow_run_backend_id: backendIds.workflowRunBackendId,
    workflow_job_run_backend_id: backendIds.workflowJobRunBackendId,
    name,
    size: String(zipBuf.length),
    hash: `sha256:${sha256}`,
  });
  return { uploaded: true, size: zipBuf.length, sha256 };
}

export function extractIssueNumber(env = process.env) {
  if (env.GITHUB_EVENT_PATH && fs.existsSync(env.GITHUB_EVENT_PATH)) {
    try {
      const event = JSON.parse(readRegularFileSync(env.GITHUB_EVENT_PATH, 10 * 1024 * 1024).toString("utf8"));
      const prNum = event?.pull_request?.number ?? event?.issue?.number;
      if (Number.isInteger(prNum) && prNum > 0) {
        return prNum;
      }
    } catch {
      return null;
    }
  }
  return null;
}
