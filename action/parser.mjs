const VERSION_RE = /^TAP version ([0-9]+)$/;
const PLAN_RE = /^([0-9]+)\.\.([0-9]+)(?:\s+#.*)?$/;
const NUMBERED_TEST_RE = /^(ok|not ok)\s+([0-9]+)(?:\s+(.*))?$/;
const UNNUMBERED_TEST_RE = /^(ok|not ok)(?:\s+(.*))?$/;
const SKIP_OR_TODO_RE = /#\s*(?:SKIP|TODO)(?:\s|$)/i;
const BAILOUT_RE = /^Bail out!/i;
const DIAG_START_RE = /^([ \t]+)---$/;
const MAX_TAP_INT_DIGITS = 15;

const NATIVE_STATUSES = {
  passed: "passed",
  failed: "failed",
  skipped: "skipped",
};

function parseTapInt(text) {
  const stripped = text.replace(/^0+/, "") || "0";
  if (stripped.length > MAX_TAP_INT_DIGITS) {
    return null;
  }
  return Number(stripped);
}

function parseOptionalString(value, field) {
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== "string") {
    throw new TypeError(`${field} must be a string or null`);
  }
  return value;
}

function parseNonNegNumber(value, field) {
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || Object.is(value, -0)) {
    throw new RangeError(`${field} must be finite and non-negative`);
  }
  return value;
}

function parseNonNegInt(value, field) {
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || Object.is(value, -0)) {
    throw new RangeError(`${field} must be a non-negative integer`);
  }
  return value;
}

function buildSummary(results, executions) {
  let passed = 0;
  let failed = 0;
  let skipped = 0;
  for (const item of results) {
    if (item.status === "passed") {
      passed += 1;
    } else if (item.status === "failed") {
      failed += 1;
    } else {
      skipped += 1;
    }
  }
  return {
    total: results.length,
    passed,
    failed,
    skipped,
    requests: executions ? executions.length : null,
  };
}

function makeReport({
  command,
  source,
  complete = true,
  planEnd = 0,
  tapVersion = null,
  executions = [],
  results = [],
  runError = null,
}) {
  return {
    schema_version: 2,
    command,
    source,
    complete,
    plan_end: planEnd,
    tap_version: tapVersion,
    summary: buildSummary(results, source === "native" ? executions : null),
    executions,
    results,
    run_error: runError,
  };
}

function parseNativeTest(raw, resultId, executionId) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new TypeError("test must be an object");
  }
  if (typeof raw.testCase !== "string" || typeof raw.status !== "string") {
    throw new TypeError("testCase and status must be strings");
  }
  const status = NATIVE_STATUSES[raw.status];
  if (!status) {
    throw new RangeError("Unknown test status");
  }
  const durationMs = parseNonNegNumber(raw.executionTime, "executionTime");
  const message = parseOptionalString(raw.errorMessage, "errorMessage");
  return {
    id: resultId,
    status,
    description: raw.testCase,
    message,
    duration_seconds: durationMs === null ? null : durationMs / 1000,
    execution_id: executionId,
  };
}

function parseNativeResponse(raw) {
  if (raw === undefined || raw === null) {
    return { status: null, statusCode: null, durationSeconds: null };
  }
  if (typeof raw !== "object" || Array.isArray(raw)) {
    throw new TypeError("response must be an object or null");
  }
  const status = parseOptionalString(raw.status, "response.status");
  const statusCode = parseNonNegInt(raw.code, "response.code");
  const durationMs = parseNonNegNumber(raw.responseTime, "responseTime");
  return {
    status,
    statusCode,
    durationSeconds: durationMs === null ? null : durationMs / 1000,
  };
}

function parseNativeExecution(rawExec, executionId, results) {
  if (!rawExec || typeof rawExec !== "object" || Array.isArray(rawExec)) {
    throw new TypeError("execution must be an object");
  }
  if (
    !rawExec.request ||
    typeof rawExec.request !== "object" ||
    typeof rawExec.request.name !== "string" ||
    typeof rawExec.request._id !== "string" ||
    !Array.isArray(rawExec.tests)
  ) {
    throw new TypeError("Invalid request execution structure");
  }
  const iteration = parseNonNegInt(rawExec.iteration, "iteration");
  const resp = parseNativeResponse(rawExec.response);
  for (const rawTest of rawExec.tests) {
    results.push(parseNativeTest(rawTest, results.length + 1, executionId));
  }
  return {
    id: executionId,
    request_id: rawExec.request._id,
    name: rawExec.request.name,
    iteration,
    status_code: resp.statusCode,
    status: resp.status,
    duration_seconds: resp.durationSeconds,
  };
}

export function parseNativeReport(payload, command = "collection") {
  try {
    const data = JSON.parse(payload);
    if (!data || typeof data !== "object" || Array.isArray(data) || !Array.isArray(data.executions)) {
      throw new TypeError("native report must be an object with executions array");
    }
    const reportError = parseOptionalString(data.error, "error");
    const executions = [];
    const results = [];
    for (let i = 0; i < data.executions.length; i += 1) {
      executions.push(parseNativeExecution(data.executions[i], i + 1, results));
    }
    const runError = reportError ? { kind: "execution", message: reportError } : null;
    return makeReport({
      command,
      source: "native",
      complete: runError === null,
      planEnd: results.length,
      executions,
      results,
      runError,
    });
  } catch {
    throw new Error("Invalid native Inso report.");
  }
}

function cleanDescription(rawRest) {
  if (!rawRest) {
    return "";
  }
  const stripped = rawRest.trimStart();
  if (stripped.startsWith("-") && stripped.length > 1 && /^\s/.test(stripped[1])) {
    return stripped.slice(1).trimStart();
  }
  return stripped;
}

function parseTestLine(line) {
  const numbered = NUMBERED_TEST_RE.exec(line);
  if (numbered) {
    return {
      directive: numbered[1],
      sourceId: parseTapInt(numbered[2]),
      hasNumber: true,
      description: cleanDescription(numbered[3]),
    };
  }
  const unnumbered = UNNUMBERED_TEST_RE.exec(line);
  if (unnumbered) {
    return {
      directive: unnumbered[1],
      sourceId: null,
      hasNumber: false,
      description: cleanDescription(unnumbered[2]),
    };
  }
  return null;
}

function createTapState() {
  return {
    results: [],
    tapVersion: null,
    plannedTests: 0,
    blockPlan: null,
    blockCount: 0,
    blockActive: false,
    sawPlan: false,
    invalidTap: false,
    prev: null,
    diagLines: null,
    diagIndent: "",
  };
}

function flushDiag(state, stripTrailingEmpty) {
  if (state.prev && state.diagLines) {
    if (stripTrailingEmpty) {
      while (state.diagLines.length > 0 && !state.diagLines[state.diagLines.length - 1].trim()) {
        state.diagLines.pop();
      }
    }
    state.prev.message = state.diagLines.join("\n");
  }
  state.diagLines = null;
  state.prev = null;
}

function finishBlock(state) {
  if (state.blockActive && (state.blockPlan === null || state.blockCount !== state.blockPlan)) {
    state.invalidTap = true;
  }
  state.blockPlan = null;
  state.blockCount = 0;
  state.blockActive = false;
}

function consumeDiagLine(state, rawLine) {
  const trimmed = rawLine.replace(/[ \t]+$/, "");
  if (state.diagLines !== null) {
    if (trimmed === `${state.diagIndent}...`) {
      flushDiag(state, false);
      return true;
    }
    if (rawLine.startsWith(state.diagIndent)) {
      state.diagLines.push(rawLine.slice(state.diagIndent.length));
      return true;
    }
    if (trimmed === "") {
      state.diagLines.push("");
      return true;
    }
    flushDiag(state, true);
  }
  if (state.prev && state.prev.status === "failed" && trimmed.endsWith("---")) {
    const start = DIAG_START_RE.exec(trimmed);
    if (start) {
      state.diagIndent = start[1];
      state.diagLines = [];
      return true;
    }
  }
  state.prev = null;
  return false;
}

function handleTapVersion(state, line) {
  const match = VERSION_RE.exec(line);
  if (!match) {
    return;
  }
  const version = parseTapInt(match[1]);
  if (version === null) {
    state.invalidTap = true;
    return;
  }
  finishBlock(state);
  state.blockActive = true;
  state.tapVersion = version;
}

function handleTapPlan(state, line) {
  const match = PLAN_RE.exec(line);
  if (!match) {
    return;
  }
  const start = parseTapInt(match[1]);
  const end = parseTapInt(match[2]);
  if (start === null || end === null) {
    state.invalidTap = true;
    return;
  }
  if (state.blockPlan !== null) {
    finishBlock(state);
  }
  if (start !== 1) {
    state.invalidTap = true;
  }
  state.blockPlan = Math.max(0, end - start + 1);
  state.plannedTests += state.blockPlan;
  state.blockActive = true;
  state.sawPlan = true;
  if (state.blockCount > 0) {
    finishBlock(state);
  }
}

function handleTapTestLine(state, line) {
  const parsed = parseTestLine(line);
  if (!parsed) {
    return;
  }
  const isDirectiveSkip = parsed.description.includes("#") && SKIP_OR_TODO_RE.test(parsed.description);
  let status = "failed";
  if (isDirectiveSkip) {
    status = "skipped";
  } else if (parsed.directive === "ok") {
    status = "passed";
  }
  const result = {
    id: state.results.length + 1,
    status,
    description: parsed.description,
    message: null,
    duration_seconds: null,
    execution_id: null,
  };
  state.blockActive = true;
  state.blockCount += 1;
  if (parsed.hasNumber && (parsed.sourceId === null || parsed.sourceId !== state.blockCount)) {
    state.invalidTap = true;
  }
  state.results.push(result);
  state.prev = result;
}

function handleTapProtocolLine(state, line) {
  const first = line[0];
  if ((first === "B" || first === "b") && BAILOUT_RE.test(line)) {
    return true;
  }
  if (first === "T") {
    handleTapVersion(state, line);
  } else if (first >= "0" && first <= "9") {
    handleTapPlan(state, line);
  } else if (first === "o" || first === "n") {
    handleTapTestLine(state, line);
  }
  return false;
}

export function parseTapReport(output, { requireTap = true, command = "test" } = {}) {
  const state = createTapState();
  const normalized = output.includes("\r") ? output.replace(/\r\n/g, "\n").replace(/\r/g, "\n") : output;
  let bailedOut = false;
  for (const rawLine of normalized.split("\n")) {
    if (consumeDiagLine(state, rawLine)) {
      continue;
    }
    const line = rawLine.trimEnd();
    if (line && handleTapProtocolLine(state, line)) {
      bailedOut = true;
      break;
    }
  }
  flushDiag(state, true);
  finishBlock(state);
  const failedProtocol = bailedOut || state.invalidTap || (requireTap && !state.sawPlan);
  const runError = failedProtocol
    ? {
        kind: "protocol",
        message: bailedOut
          ? "Inso CLI Error: TAP bailout."
          : "Inso CLI Error: Missing or incomplete TAP output.",
      }
    : null;
  return makeReport({
    command,
    source: "tap",
    complete: !failedProtocol,
    planEnd: Math.max(state.plannedTests, state.results.length),
    tapVersion: state.tapVersion,
    results: state.results,
    runError,
  });
}
