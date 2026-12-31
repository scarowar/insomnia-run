import { spawn } from "node:child_process";

const STRIPPED_EXACT = new Set([
  "INPUT_GITHUB-TOKEN",
  "INPUT_GITHUB_TOKEN",
  "INPUT_REDACT-VALUES",
  "INPUT_REDACT_VALUES",
  "GITHUB_TOKEN",
  "GH_TOKEN",
  "GH_ENTERPRISE_TOKEN",
  "GITHUB_ENTERPRISE_TOKEN",
  "ACTIONS_RUNTIME_TOKEN",
  "ACTIONS_RESULTS_URL",
  "ACTIONS_RUNTIME_URL",
  "ACTIONS_CACHE_URL",
  "ACTIONS_CACHE_SERVICE_V2",
]);

const DEFAULT_HEAD_BYTES = 512 * 1024;
const DEFAULT_TAIL_BYTES = 512 * 1024;
const MAX_TIMER_MS = 2_147_483_647;

export function sanitizeChildEnv(env = process.env) {
  const clean = {};
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) {
      continue;
    }
    const upper = key.toUpperCase();
    if (STRIPPED_EXACT.has(upper) || upper.startsWith("ACTIONS_ID_TOKEN_")) {
      continue;
    }
    clean[key] = value;
  }
  return clean;
}

function appendTail(state, rest, tailLimit) {
  if (tailLimit <= 0) {
    state.truncated = true;
    return;
  }
  if (rest.length >= tailLimit) {
    state.truncated = true;
    state.tailBuf = Buffer.from(rest.subarray(rest.length - tailLimit));
    return;
  }
  const combined = Buffer.concat([state.tailBuf, rest]);
  if (combined.length > tailLimit) {
    state.truncated = true;
    state.tailBuf = combined.subarray(combined.length - tailLimit);
  } else {
    state.tailBuf = combined;
  }
}

export function createHeadTailBuffer(headLimit = DEFAULT_HEAD_BYTES, tailLimit = DEFAULT_TAIL_BYTES) {
  const state = {
    headChunks: [],
    headBytes: 0,
    tailBuf: Buffer.alloc(0),
    truncated: false,
    totalBytes: 0,
  };

  return {
    push(chunk) {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      if (buf.length === 0) {
        return;
      }
      state.totalBytes += buf.length;
      if (state.headBytes >= headLimit) {
        appendTail(state, buf, tailLimit);
        return;
      }
      const take = Math.min(headLimit - state.headBytes, buf.length);
      state.headChunks.push(buf.subarray(0, take));
      state.headBytes += take;
      if (take < buf.length) {
        appendTail(state, buf.subarray(take), tailLimit);
      }
    },
    toString() {
      const head = Buffer.concat(state.headChunks);
      if (!state.truncated) {
        return Buffer.concat([head, state.tailBuf]).toString("utf8");
      }
      const marker = Buffer.from("\n... (output truncated) ...\n", "utf8");
      return Buffer.concat([head, marker, state.tailBuf]).toString("utf8");
    },
    get truncated() {
      return state.truncated;
    },
    get totalBytes() {
      return state.totalBytes;
    },
  };
}

export function buildInsoArgs(cfg) {
  const args = [
    "run",
    cfg.command,
    "--reporter",
    cfg.command === "collection" ? "json" : "tap",
    "--workingDir",
    cfg.workingDirectory,
  ];
  if (cfg.identifier) {
    args.push(cfg.identifier);
  }
  if (cfg.environment) {
    args.push("--env", cfg.environment);
  }
  if (cfg.args && cfg.args.length > 0) {
    args.push(...cfg.args);
  }
  return args;
}

function signalChild(child, isWindows, signal) {
  if (!child.pid) {
    return;
  }
  if (isWindows) {
    child.kill(signal);
    return;
  }
  try {
    process.kill(-child.pid, signal);
  } catch {
    child.kill(signal);
  }
}

export function runInso({
  binaryPath,
  args,
  timeoutSeconds = 300,
  env = process.env,
  cwd = process.cwd(),
  headLimit = DEFAULT_HEAD_BYTES,
  tailLimit = DEFAULT_TAIL_BYTES,
  killGraceMs = 2000,
}) {
  const isWindows = process.platform === "win32";
  const childEnv = sanitizeChildEnv(env);
  const stdoutBuf = createHeadTailBuffer(headLimit, tailLimit);
  const stderrBuf = createHeadTailBuffer(headLimit, tailLimit);
  const deadlineMs = Date.now() + timeoutSeconds * 1000;

  return new Promise((resolve) => {
    let timedOut = false;
    let settled = false;
    let timeoutTimer = null;
    let killTimer = null;

    const child = spawn(binaryPath, args, {
      cwd,
      env: childEnv,
      shell: false,
      stdio: ["ignore", "pipe", "pipe"],
      detached: !isWindows,
    });

    const scheduleTimeout = () => {
      if (settled) {
        return;
      }
      const remaining = deadlineMs - Date.now();
      if (remaining <= 0) {
        timedOut = true;
        signalChild(child, isWindows, "SIGTERM");
        killTimer = setTimeout(() => signalChild(child, isWindows, "SIGKILL"), killGraceMs);
        killTimer.unref();
        return;
      }
      timeoutTimer = setTimeout(scheduleTimeout, Math.min(MAX_TIMER_MS, remaining));
      timeoutTimer.unref();
    };
    scheduleTimeout();

    child.stdout.on("data", (chunk) => stdoutBuf.push(chunk));
    child.stderr.on("data", (chunk) => stderrBuf.push(chunk));

    const finish = (exitCode, signal, spawnError) => {
      if (settled) {
        return;
      }
      settled = true;
      if (timeoutTimer) {
        clearTimeout(timeoutTimer);
      }
      if (killTimer) {
        clearTimeout(killTimer);
      }
      resolve({
        exitCode,
        signal,
        timedOut,
        spawnError: spawnError ? spawnError.message : null,
        stdout: stdoutBuf.toString(),
        stderr: stderrBuf.toString(),
        stdoutTruncated: stdoutBuf.truncated,
        stderrTruncated: stderrBuf.truncated,
      });
    };

    child.on("error", (err) => finish(null, null, err));
    child.on("close", (code, signal) => finish(code, signal, null));
  });
}
