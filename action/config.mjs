const SEMVER_RE =
  /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?$/;
const HEX64_RE = /^[0-9a-fA-F]{64}$/;
const CTRL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const COMMENT_TAG_RE = /^[A-Za-z0-9._-]{1,64}$/;
const ARTIFACT_NAME_RE = /^[A-Za-z0-9._-]{1,128}$/;

export const BLOCKED_ARG_FLAGS = new Set([
  "--reporter",
  "-r",
  "--workingdir",
  "--working-dir",
  "-w",
  "--src",
]);

export const DEFAULT_INSO_VERSION = "13.3.1";
export const DEFAULT_TIMEOUT_SECONDS = 300;
export const MAX_TIMEOUT_SECONDS = 31_536_000;

export class ConfigError extends Error {
  constructor(message) {
    super(message);
    this.name = "ConfigError";
  }
}

function parseBool(raw, defaultValue, name) {
  if (raw === undefined || raw === null || raw === "") {
    return defaultValue;
  }
  const normalized = String(raw).trim().toLowerCase();
  if (normalized === "true") {
    return true;
  }
  if (normalized === "false") {
    return false;
  }
  throw new ConfigError(`${name} must be true or false.`);
}

function parseTimeout(raw) {
  if (raw === undefined || raw === null || String(raw).trim() === "") {
    return DEFAULT_TIMEOUT_SECONDS;
  }
  const text = String(raw).trim();
  if (!/^[0-9]+$/.test(text)) {
    throw new ConfigError(
      `execution-timeout must be an integer between 1 and ${MAX_TIMEOUT_SECONDS}.`
    );
  }
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value < 1 || value > MAX_TIMEOUT_SECONDS) {
    throw new ConfigError(
      `execution-timeout must be between 1 and ${MAX_TIMEOUT_SECONDS}.`
    );
  }
  return value;
}

function optionalText(raw) {
  if (raw === undefined || raw === null) {
    return "";
  }
  return String(raw).trim();
}

function validateSafeText(value, name) {
  if (CTRL_CHAR_RE.test(value)) {
    throw new ConfigError(`${name} must not contain control characters.`);
  }
  return value;
}

function advanceQuoted(input, index, quote) {
  const ch = input[index];
  if (ch === "\\" && index + 1 < input.length && (input[index + 1] === quote || input[index + 1] === "\\")) {
    return { text: input[index + 1], nextIndex: index + 2, quote };
  }
  if (ch === quote) {
    return { text: "", nextIndex: index + 1, quote: "" };
  }
  return { text: ch, nextIndex: index + 1, quote };
}

function readNextToken(input, start) {
  let current = "";
  let quote = "";
  let i = start;
  while (i < input.length) {
    if (quote) {
      const step = advanceQuoted(input, i, quote);
      current += step.text;
      i = step.nextIndex;
      quote = step.quote;
      continue;
    }
    const ch = input[i];
    if (ch === "'" || ch === '"') {
      quote = ch;
      i += 1;
      continue;
    }
    if (ch === "\\" && i + 1 < input.length) {
      current += input[i + 1];
      i += 2;
      continue;
    }
    if (/\s/.test(ch)) {
      break;
    }
    current += ch;
    i += 1;
  }
  if (quote) {
    throw new ConfigError("args contains an unterminated quote.");
  }
  return { token: current, nextIndex: i };
}

export function tokenizeArgs(raw) {
  if (!raw || !String(raw).trim()) {
    return [];
  }
  const input = String(raw);
  if (CTRL_CHAR_RE.test(input.replace(/[\r\n\t]/g, " "))) {
    throw new ConfigError("args must not contain control characters.");
  }
  const tokens = [];
  let i = 0;
  while (i < input.length) {
    while (i < input.length && /\s/.test(input[i])) {
      i += 1;
    }
    if (i >= input.length) {
      break;
    }
    const { token, nextIndex } = readNextToken(input, i);
    tokens.push(token);
    i = nextIndex;
  }
  return tokens;
}

function isBlockedArg(token) {
  const lowered = token.split("=", 1)[0].toLowerCase();
  if (BLOCKED_ARG_FLAGS.has(lowered)) {
    return lowered;
  }
  if (lowered.startsWith("-") && !lowered.startsWith("--") && lowered.length > 1) {
    const shortBody = lowered.slice(1);
    if (shortBody.includes("r")) {
      return "-r";
    }
    if (shortBody.includes("w")) {
      return "-w";
    }
  }
  return null;
}

export function validateExtraArgs(tokens) {
  for (const token of tokens) {
    if (CTRL_CHAR_RE.test(token)) {
      throw new ConfigError("args must not contain control characters.");
    }
    const blocked = isBlockedArg(token);
    if (blocked) {
      throw new ConfigError(
        `args cannot override protected option "${blocked}". Use dedicated inputs instead.`
      );
    }
  }
  return tokens;
}

function parseRedactValues(raw) {
  if (!raw) {
    return [];
  }
  return String(raw)
    .split(/\r?\n|\r/)
    .filter((line) => line.length > 0);
}

function validateConfig(cfg) {
  if (!cfg.workingDirectory) {
    throw new ConfigError("working-directory is required.");
  }
  validateSafeText(cfg.workingDirectory, "working-directory");
  if (cfg.command !== "collection" && cfg.command !== "test") {
    throw new ConfigError('command must be "collection" or "test".');
  }
  if (cfg.identifier) {
    validateSafeText(cfg.identifier, "identifier");
    if (cfg.identifier.startsWith("-")) {
      throw new ConfigError("identifier must not start with '-'.");
    }
  }
  if (cfg.environment) {
    validateSafeText(cfg.environment, "environment");
  }
  if (!SEMVER_RE.test(cfg.insoVersion)) {
    throw new ConfigError("inso-version must be a valid semantic version.");
  }
  if (cfg.insoSha256 && !HEX64_RE.test(cfg.insoSha256)) {
    throw new ConfigError("inso-sha256 must be a 64-character hex SHA-256 digest.");
  }
  if (cfg.insoArchive && !cfg.insoSha256) {
    throw new ConfigError("inso-archive requires inso-sha256.");
  }
  if (cfg.insoArchive) {
    validateSafeText(cfg.insoArchive, "inso-archive");
  }
  if (!COMMENT_TAG_RE.test(cfg.commentTag)) {
    throw new ConfigError(
      "comment-tag must contain only alphanumeric, dot, underscore, or hyphen characters (1-64)."
    );
  }
  if (!ARTIFACT_NAME_RE.test(cfg.artifactName)) {
    throw new ConfigError(
      "artifact-name must contain only alphanumeric, dot, underscore, or hyphen characters (1-128)."
    );
  }
  validateExtraArgs(cfg.args);
  return cfg;
}

function readInput(env, name) {
  return env[`INPUT_${name.toUpperCase()}`];
}

export function parseActionInputs(env = process.env) {
  const cfg = {
    workingDirectory: optionalText(readInput(env, "working-directory")),
    command: optionalText(readInput(env, "command")) || "collection",
    identifier: optionalText(readInput(env, "identifier")),
    environment: optionalText(readInput(env, "environment")),
    args: tokenizeArgs(readInput(env, "args") ?? ""),
    executionTimeout: parseTimeout(readInput(env, "execution-timeout")),
    insoVersion: optionalText(readInput(env, "inso-version")) || DEFAULT_INSO_VERSION,
    insoSha256: optionalText(readInput(env, "inso-sha256")).toLowerCase(),
    insoArchive: optionalText(readInput(env, "inso-archive")),
    cacheInso: parseBool(readInput(env, "cache-inso"), true, "cache-inso"),
    offline: parseBool(readInput(env, "offline"), false, "offline"),
    redactValues: parseRedactValues(readInput(env, "redact-values")),
    githubToken: optionalText(readInput(env, "github-token")),
    prComment: parseBool(readInput(env, "pr-comment"), true, "pr-comment"),
    commentTag: optionalText(readInput(env, "comment-tag")) || "default",
    uploadArtifact: parseBool(readInput(env, "upload-artifact"), false, "upload-artifact"),
    artifactName: optionalText(readInput(env, "artifact-name")) || "insomnia-run-reports",
    failOnError: parseBool(readInput(env, "fail-on-error"), true, "fail-on-error"),
  };
  return validateConfig(cfg);
}

const CLI_VALUE_FLAGS = new Map([
  ["--working-directory", "workingDirectory"],
  ["--command", "command"],
  ["--identifier", "identifier"],
  ["--environment", "environment"],
  ["--execution-timeout", "executionTimeout"],
  ["--inso-version", "insoVersion"],
  ["--inso-sha256", "insoSha256"],
  ["--inso-archive", "insoArchive"],
  ["--comment-tag", "commentTag"],
  ["--artifact-name", "artifactName"],
  ["--redact-value", "redactValue"],
  ["--args", "args"],
]);

const CLI_BOOL_FLAGS = new Map([
  ["--cache-inso", "cacheInso"],
  ["--offline", "offline"],
  ["--pr-comment", "prComment"],
  ["--upload-artifact", "uploadArtifact"],
  ["--fail-on-error", "failOnError"],
]);

function applyCliFlag(cfg, flag, value) {
  if (flag === "redactValue") {
    cfg.redactValues.push(value);
  } else if (flag === "executionTimeout") {
    cfg.executionTimeout = parseTimeout(value);
  } else if (flag === "args") {
    cfg.args.push(...tokenizeArgs(value));
  } else if (flag === "insoSha256") {
    cfg.insoSha256 = value.trim().toLowerCase();
  } else {
    cfg[flag] = value.trim();
  }
}

function handleCliToken(cfg, argv, index) {
  const token = argv[index];
  if (CLI_VALUE_FLAGS.has(token)) {
    const next = argv[index + 1];
    if (next === undefined) {
      throw new ConfigError(`Missing value for ${token}.`);
    }
    applyCliFlag(cfg, CLI_VALUE_FLAGS.get(token), next);
    return index + 2;
  }
  if (token.startsWith("--no-") && CLI_BOOL_FLAGS.has(`--${token.slice(5)}`)) {
    cfg[CLI_BOOL_FLAGS.get(`--${token.slice(5)}`)] = false;
    return index + 1;
  }
  if (CLI_BOOL_FLAGS.has(token)) {
    cfg[CLI_BOOL_FLAGS.get(token)] = true;
    return index + 1;
  }
  throw new ConfigError(`Unknown CLI option: ${token}`);
}

export function parseCliArgs(argv, env = process.env) {
  const cfg = {
    workingDirectory: "",
    command: "collection",
    identifier: "",
    environment: "",
    args: [],
    executionTimeout: DEFAULT_TIMEOUT_SECONDS,
    insoVersion: DEFAULT_INSO_VERSION,
    insoSha256: "",
    insoArchive: "",
    cacheInso: true,
    offline: false,
    redactValues: [],
    githubToken: optionalText(env.GITHUB_TOKEN),
    prComment: false,
    commentTag: "default",
    uploadArtifact: false,
    artifactName: "insomnia-run-reports",
    failOnError: true,
  };
  let i = 0;
  while (i < argv.length) {
    const token = argv[i];
    if (token === "--") {
      cfg.args.push(...argv.slice(i + 1));
      break;
    }
    if (token === "--help" || token === "-h") {
      return { help: true };
    }
    i = handleCliToken(cfg, argv, i);
  }
  return validateConfig(cfg);
}

export const CLI_USAGE = [
  "Usage: insomnia-run --working-directory <path> [options] [-- <inso args>]",
  "",
  "Options:",
  "  --command <collection|test>      Command to run (default: collection)",
  "  --identifier <name|id>           Collection, test suite, or workspace ID",
  "  --environment <name>             Insomnia environment name",
  "  --execution-timeout <seconds>    Timeout in seconds (default: 300)",
  "  --inso-version <semver>          Inso CLI version (default: 13.3.1)",
  "  --inso-sha256 <hex>              Trusted SHA-256 for unbundled/custom Inso",
  "  --inso-archive <path|https-url>  Custom Inso archive (requires --inso-sha256)",
  "  --offline                        Disable network downloads and cache access",
  "  --redact-value <secret>          Additional value to redact (repeatable)",
  "  --no-fail-on-error               Exit 0 even when assertions fail",
  "  --args <string>                  Extra arguments passed to inso",
  "  -h, --help                       Show this help text",
].join("\n");
