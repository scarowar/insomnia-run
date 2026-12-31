import crypto from "node:crypto";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ConfigError, parseActionInputs } from "./config.mjs";
import {
  buildCommentMarker,
  extractIssueNumber,
  resolveApiEndpoint,
  uploadArtifact,
  upsertPrComment,
} from "./github.mjs";
import { ensureInso } from "./inso.mjs";
import { parseNativeReport, parseTapReport } from "./parser.mjs";
import { createRedactor } from "./privacy.mjs";
import {
  appendRegularFileSafe,
  escapeWorkflowCommand,
  writeReportBundle,
} from "./reporter.mjs";
import { buildInsoArgs, runInso } from "./runner.mjs";

const DEFAULT_MANIFEST = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "inso-checksums.json");

function writeKeyValues(filePath, entries) {
  if (!filePath) {
    return;
  }
  const lines = [];
  for (const [key, rawValue] of Object.entries(entries)) {
    const value = String(rawValue ?? "");
    if (value.includes("\n") || value.includes("\r")) {
      const delim = `EOF_${crypto.randomBytes(12).toString("hex")}`;
      lines.push(`${key}<<${delim}`, value, delim);
    } else {
      lines.push(`${key}=${value}`);
    }
  }
  appendRegularFileSafe(filePath, `${lines.join("\n")}\n`);
}

function makeErrorReport(command, kind, message) {
  return {
    schema_version: 2,
    command,
    source: command === "collection" ? "native" : "tap",
    complete: false,
    plan_end: 0,
    tap_version: null,
    summary: {
      total: 0,
      passed: 0,
      failed: 0,
      skipped: 0,
      requests: command === "collection" ? 0 : null,
    },
    executions: [],
    results: [],
    run_error: { kind, message },
  };
}

function buildReportFromRun(cfg, runResult, redactor) {
  if (runResult.spawnError) {
    return makeErrorReport(cfg.command, "execution", `Failed to run Inso: ${runResult.spawnError}`);
  }
  if (runResult.timedOut) {
    return makeErrorReport(cfg.command, "timeout", `Inso exceeded timeout of ${cfg.executionTimeout}s.`);
  }
  if (runResult.signal) {
    return makeErrorReport(cfg.command, "execution", `Inso terminated by signal ${runResult.signal}.`);
  }
  let report;
  try {
    report =
      cfg.command === "collection"
        ? parseNativeReport(runResult.stdout, cfg.command)
        : parseTapReport(runResult.stdout, { requireTap: true, command: cfg.command });
  } catch (err) {
    const rawDetail = runResult.stderr || err.message || "Unparseable Inso output.";
    const detail = redactor.redactText(rawDetail).slice(0, 1000);
    return makeErrorReport(cfg.command, "protocol", detail);
  }
  if (runResult.exitCode !== 0 && runResult.exitCode !== 1) {
    return makeErrorReport(
      cfg.command,
      "execution",
      `Inso exited unexpectedly with code ${runResult.exitCode}.`
    );
  }
  if (runResult.exitCode === 1 && !report.run_error && report.complete && report.summary.failed === 0) {
    return makeErrorReport(cfg.command, "execution", "Inso exited with status 1 without test failures.");
  }
  return report;
}

function computeExitCode(report) {
  if (report.run_error) {
    return 3;
  }
  if (!report.complete || report.summary.failed > 0) {
    return 1;
  }
  return 0;
}

function buildPublishTasks({ cfg, env, bundle, allowHttp, log }) {
  if (cfg.offline) {
    return [];
  }
  const tasks = [];
  if (cfg.uploadArtifact) {
    tasks.push(
      uploadArtifact({
        name: cfg.artifactName,
        reportDir: bundle.reportDirectory,
        resultsUrl: env.ACTIONS_RESULTS_URL || "",
        runtimeToken: env.ACTIONS_RUNTIME_TOKEN || "",
      }).catch((err) => log(`::warning::${escapeWorkflowCommand(`Artifact upload failed: ${err.message}`)}`))
    );
  }
  const issueNumber = extractIssueNumber(env);
  if (cfg.prComment && cfg.githubToken && issueNumber) {
    tasks.push(
      (async () => {
        const endpoint = resolveApiEndpoint(env.GITHUB_SERVER_URL, env.GITHUB_API_URL, { allowHttp });
        const marker = buildCommentMarker({
          workflow: env.GITHUB_WORKFLOW,
          job: env.GITHUB_JOB,
          tag: cfg.commentTag,
        });
        await upsertPrComment({
          repo: env.GITHUB_REPOSITORY || "",
          issueNumber,
          token: cfg.githubToken,
          markdown: bundle.markdown,
          marker,
          endpoint,
        });
      })().catch((err) => log(`::warning::${escapeWorkflowCommand(`PR comment update failed: ${err.message}`)}`))
    );
  }
  return tasks;
}

function emitEmptyOutputs(outputPath, exitCode) {
  writeKeyValues(outputPath, {
    "report-directory": "",
    "json-file": "",
    "junit-file": "",
    passed: "0",
    failed: "0",
    "exit-code": String(exitCode),
  });
}

async function resolveOrFailInso({ cfg, binaryPath, manifestPath, env, allowHttp, log }) {
  if (binaryPath) {
    return { binaryPath, error: null };
  }
  try {
    const installed = await ensureInso({ config: cfg, manifestPath, env, allowHttp });
    if (installed.cacheState) {
      writeKeyValues(env.GITHUB_STATE, {
        "inso-cache-key": installed.cacheState.key,
        "inso-cache-binary": installed.cacheState.binaryPath,
      });
    }
    return { binaryPath: installed.binaryPath, error: null };
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    log(`::error::${escapeWorkflowCommand(message)}`);
    emitEmptyOutputs(env.GITHUB_OUTPUT, 3);
    return { binaryPath: "", error: message };
  }
}

function finalizeOutputs({ cfg, env, bundle, safeReport }) {
  const exitCode = computeExitCode(safeReport);
  const outputs = {
    "report-directory": bundle.reportDirectory,
    "json-file": bundle.jsonFile,
    "junit-file": bundle.junitFile,
    passed: String(safeReport.summary.passed),
    failed: String(safeReport.summary.failed),
    "exit-code": String(exitCode),
  };
  writeKeyValues(env.GITHUB_OUTPUT, outputs);
  const processExitCode = exitCode === 1 && !cfg.failOnError ? 0 : exitCode === 0 ? 0 : 1;
  return { exitCode, processExitCode, outputs, report: safeReport };
}

export async function runAction({
  config,
  env = process.env,
  manifestPath = DEFAULT_MANIFEST,
  binaryPath = "",
  allowHttp = false,
  log = (line) => process.stdout.write(`${line}\n`),
} = {}) {
  let cfg;
  try {
    cfg = config ?? parseActionInputs(env);
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    log(`::error::${escapeWorkflowCommand(message)}`);
    emitEmptyOutputs(env.GITHUB_OUTPUT, 2);
    return { exitCode: 2, processExitCode: 2, error: message };
  }

  const resolved = await resolveOrFailInso({ cfg, binaryPath, manifestPath, env, allowHttp, log });
  if (resolved.error) {
    return { exitCode: 3, processExitCode: 1, error: resolved.error };
  }

  const runResult = await runInso({
    binaryPath: resolved.binaryPath,
    args: buildInsoArgs(cfg),
    timeoutSeconds: cfg.executionTimeout,
    env,
  });

  const secrets = cfg.githubToken ? [...cfg.redactValues, cfg.githubToken] : cfg.redactValues;
  const redactor = createRedactor(secrets);
  const safeReport = redactor.redactReport(buildReportFromRun(cfg, runResult, redactor));
  const reportBase = path.join(env.RUNNER_TEMP || os.tmpdir(), `insomnia-run-reports-${Date.now()}-${process.pid}`);
  const workflowUrl =
    env.GITHUB_SERVER_URL && env.GITHUB_REPOSITORY && env.GITHUB_RUN_ID
      ? `${env.GITHUB_SERVER_URL}/${env.GITHUB_REPOSITORY}/actions/runs/${env.GITHUB_RUN_ID}`
      : "";
  const bundle = writeReportBundle(reportBase, safeReport, { workflowUrl, env });
  for (const annotation of bundle.annotations) {
    log(annotation);
  }

  const tasks = buildPublishTasks({ cfg, env, bundle, allowHttp, log });
  if (tasks.length > 0) {
    await Promise.allSettled(tasks);
  }

  return finalizeOutputs({ cfg, env, bundle, safeReport });
}

const isEntrypoint =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isEntrypoint) {
  runAction()
    .then((result) => {
      process.exitCode = result.processExitCode;
    })
    .catch((err) => {
      const code = err instanceof ConfigError ? 2 : 1;
      const msg = err instanceof Error ? err.message : String(err);
      process.stderr.write(`::error::${escapeWorkflowCommand(msg)}\n`);
      process.exitCode = code;
    });
}
