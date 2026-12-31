const REDACTED = "[REDACTED]";
const CREDENTIAL_NAME =
  "(?:authorization|proxy-authorization|cookie|set-cookie|" +
  "x-api-key|api[_-]?key|access[_-]?key|access[_-]?token|refresh[_-]?token|" +
  "client[_-]?secret|password|passwd|secret|token|" +
  "x-amz-signature|x-amz-credential|signature|sig)";

const HEADER_RE = new RegExp(
  `(\\b(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key)\\s*:\\s*)([^\\r\\n]+)`,
  "gi"
);
const ASSIGNMENT_RE = new RegExp(
  `((?:\\\\?["'])?(?<![A-Za-z0-9])(?:[A-Za-z0-9]{1,32}[_-]?){0,4}${CREDENTIAL_NAME}(?:\\\\?["'])?\\s*[:=]\\s*)`,
  "gi"
);
const AUTH_SCHEME_RE = /^(?:bearer|basic|digest|token|apikey|oauth|hawk|aws4-hmac-sha256)$/i;
const URL_USERINFO_RE = /([a-z][a-z0-9+.-]{0,31}:\/\/)([^\s/?#<>"']+)@([^\s/?#<>"'@]+)/gi;
const QUERY_PARAM_RE = new RegExp(
  `([?&])((?:[A-Za-z0-9._-]{0,32})?${CREDENTIAL_NAME})=([^\\s&#<>"']*)`,
  "gi"
);
const JWT_RE = /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g;

const TOP_LITERAL_KEYS = new Set(["command", "source"]);
const RESULT_LITERAL_KEYS = new Set(["status"]);
const ERROR_LITERAL_KEYS = new Set(["kind"]);

function expandSecretVariants(values) {
  const variants = new Set();
  for (const raw of values) {
    if (!raw || raw.length < 3) {
      continue;
    }
    variants.add(raw);
    const encoded = encodeURIComponent(raw);
    if (encoded !== raw) {
      variants.add(encoded);
    }
    const b64 = Buffer.from(raw, "utf8").toString("base64");
    variants.add(b64);
    const b64Unpadded = b64.replace(/=+$/, "");
    if (b64Unpadded.length >= 6) {
      variants.add(b64Unpadded);
    }
    const b64Url = b64Unpadded.replace(/\+/g, "-").replace(/\//g, "_");
    if (b64Url.length >= 6) {
      variants.add(b64Url);
    }
  }
  return Array.from(variants).sort((a, b) => b.length - a.length);
}

function findEscapedQuotedEnd(text, start, quote) {
  const closeToken = `\\${quote}`;
  let pos = start + 2;
  while (pos < text.length) {
    const idx = text.indexOf(closeToken, pos);
    if (idx === -1) {
      return text.length;
    }
    let slashes = 0;
    for (let j = idx - 1; j >= start + 2 && text[j] === "\\"; j -= 1) {
      slashes += 1;
    }
    if (slashes % 4 === 0) {
      return idx + 2;
    }
    pos = idx + 1;
  }
  return text.length;
}

function findPlainQuotedEnd(text, start, quote) {
  for (let i = start + 1; i < text.length; i += 1) {
    if (text[i] === "\\") {
      i += 1;
      continue;
    }
    if (text[i] === quote) {
      return i + 1;
    }
  }
  return text.length;
}

function extendAuthSchemeSpan(text, start, end) {
  if (!AUTH_SCHEME_RE.test(text.slice(start, end))) {
    return { end, delim: "" };
  }
  let ws = end;
  while (ws < text.length && (text[ws] === " " || text[ws] === "\t")) {
    ws += 1;
  }
  if (ws > end && ws < text.length) {
    const next = scanValueSpan(text, ws);
    if (next) {
      return { end: next.end, delim: "" };
    }
  }
  return { end, delim: "" };
}

function scanValueSpan(text, start) {
  if (start >= text.length) {
    return null;
  }
  if (text[start] === "\\" && (text[start + 1] === '"' || text[start + 1] === "'")) {
    const delim = `\\${text[start + 1]}`;
    return { end: findEscapedQuotedEnd(text, start, text[start + 1]), delim };
  }
  if (text[start] === '"' || text[start] === "'") {
    const delim = text[start];
    return { end: findPlainQuotedEnd(text, start, delim), delim };
  }
  let end = start;
  while (end < text.length && !/[\s&,;<>"'\\]/.test(text[end])) {
    end += 1;
  }
  return end === start ? null : extendAuthSchemeSpan(text, start, end);
}

function redactAssignments(text) {
  ASSIGNMENT_RE.lastIndex = 0;
  let out = "";
  let cursor = 0;
  let match;
  while ((match = ASSIGNMENT_RE.exec(text)) !== null) {
    const valStart = match.index + match[0].length;
    const span = scanValueSpan(text, valStart);
    if (!span || span.end <= valStart) {
      continue;
    }
    out += text.slice(cursor, valStart);
    const rawVal = text.slice(valStart, span.end);
    if (span.delim && rawVal.endsWith(span.delim) && rawVal.length >= span.delim.length * 2) {
      out += `${span.delim}${REDACTED}${span.delim}`;
    } else {
      out += REDACTED;
    }
    cursor = span.end;
    ASSIGNMENT_RE.lastIndex = span.end;
  }
  return out + text.slice(cursor);
}

function isLiteralField(key, context) {
  if (context === "root") {
    return TOP_LITERAL_KEYS.has(key);
  }
  if (context === "result") {
    return RESULT_LITERAL_KEYS.has(key);
  }
  if (context === "run_error") {
    return ERROR_LITERAL_KEYS.has(key);
  }
  return false;
}

function redactNode(value, key, context, redactText) {
  if (typeof value === "string") {
    return isLiteralField(key, context) ? value : redactText(value);
  }
  if (Array.isArray(value)) {
    const itemContext = key === "results" ? "result" : "other";
    return value.map((item) => redactNode(item, "", itemContext, redactText));
  }
  if (value && typeof value === "object") {
    let objectContext = "other";
    if (key === "") {
      objectContext = context;
    } else if (context === "root" && key === "run_error") {
      objectContext = "run_error";
    }
    const copy = {};
    for (const [k, v] of Object.entries(value)) {
      copy[k] = redactNode(v, k, objectContext, redactText);
    }
    return copy;
  }
  return value;
}

export function createRedactor(secrets = []) {
  const variants = expandSecretVariants(secrets);

  function redactText(input) {
    if (typeof input !== "string" || input.length === 0) {
      return input;
    }
    let text = input;
    for (const secret of variants) {
      if (text.includes(secret)) {
        text = text.split(secret).join(REDACTED);
      }
    }
    text = text.replace(HEADER_RE, `$1${REDACTED}`);
    text = text.replace(URL_USERINFO_RE, `$1${REDACTED}@$3`);
    text = text.replace(QUERY_PARAM_RE, `$1$2=${REDACTED}`);
    text = text.replace(JWT_RE, REDACTED);
    return redactAssignments(text);
  }

  return {
    redactText,
    redactReport(report) {
      return redactNode(report, "", "root", redactText);
    },
  };
}
