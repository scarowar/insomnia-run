import fs from "node:fs";
import path from "node:path";

const XML_CTRL_RE =
  /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\ufffe\uffff]|(?<![\ud800-\udbff])[\udc00-\udfff]|[\ud800-\udbff](?![\udc00-\udfff])/g;
const MAX_MARKDOWN_BYTES = 60_000;
const MAX_ANNOTATIONS = 10;

export function escapeXml(value) {
  return String(value ?? "")
    .replace(XML_CTRL_RE, "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

export function escapeWorkflowCommand(value) {
  return String(value ?? "")
    .replace(/%/g, "%25")
    .replace(/\r/g, "%0D")
    .replace(/\n/g, "%0A");
}

function sanitizeMarkdownInline(value) {
  return String(value ?? "")
    .replace(/\r?\n|\r/g, " ")
    .replace(/<!--/g, "<\\!--");
}

function truncateUtf8(text, maxBytes) {
  const buf = Buffer.from(text, "utf8");
  if (buf.length <= maxBytes) {
    return text;
  }
  const suffix = "\n\n... (report truncated to stay within comment limit)\n";
  const budget = Math.max(0, maxBytes - Buffer.byteLength(suffix, "utf8"));
  let end = budget;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) {
    end -= 1;
  }
  return buf.subarray(0, end).toString("utf8") + suffix;
}

export function writeRegularFileSafe(filePath, content) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const constants = fs.constants;
  const flags =
    constants.O_WRONLY |
    constants.O_CREAT |
    (constants.O_NOFOLLOW || 0) |
    (constants.O_NONBLOCK || 0);
  const fd = fs.openSync(filePath, flags, 0o600);
  try {
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      throw new Error(`Refusing to write to non-regular file: ${filePath}`);
    }
    fs.ftruncateSync(fd, 0);
    fs.writeFileSync(fd, content, "utf8");
  } finally {
    fs.closeSync(fd);
  }
}

export function appendRegularFileSafe(filePath, content) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const constants = fs.constants;
  const flags =
    constants.O_WRONLY |
    constants.O_CREAT |
    constants.O_APPEND |
    (constants.O_NOFOLLOW || 0) |
    (constants.O_NONBLOCK || 0);
  const fd = fs.openSync(filePath, flags, 0o600);
  try {
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      throw new Error(`Refusing to append to non-regular file: ${filePath}`);
    }
    fs.writeFileSync(fd, content, "utf8");
  } finally {
    fs.closeSync(fd);
  }
}

export function renderMarkdown(report, { workflowUrl = "" } = {}) {
  const { summary } = report;
  const ok = !report.run_error && report.complete && summary.failed === 0;
  const heading = ok ? "Insomnia Run Passed" : "Insomnia Run Failed";
  const lines = [
    `## ${heading}`,
    "",
    "| Total | Passed | Failed | Skipped | Requests | Complete |",
    "| ---: | ---: | ---: | ---: | ---: | :---: |",
    `| ${summary.total} | ${summary.passed} | ${summary.failed} | ${summary.skipped} | ${summary.requests ?? "n/a"} | ${report.complete ? "yes" : "no"} |`,
    "",
  ];
  if (report.run_error) {
    lines.push(
      `**Error (${sanitizeMarkdownInline(report.run_error.kind)}):** ${sanitizeMarkdownInline(report.run_error.message)}`,
      ""
    );
  }
  const failures = report.results.filter((item) => item.status === "failed");
  if (failures.length > 0) {
    lines.push("### Failures", "");
    for (const item of failures.slice(0, 50)) {
      lines.push(`- **${sanitizeMarkdownInline(item.description)}**`);
      if (item.message) {
        lines.push(`  - \`${sanitizeMarkdownInline(item.message).replace(/`/g, "'")}\``);
      }
    }
    if (failures.length > 50) {
      lines.push(`- ... and ${failures.length - 50} more failures`);
    }
    lines.push("");
  }
  if (workflowUrl) {
    const safeUrl = workflowUrl.replace(/[()<>[\]\s]/g, (ch) => encodeURIComponent(ch));
    lines.push(`[View workflow run](${safeUrl})`, "");
  }
  return truncateUtf8(lines.join("\n"), MAX_MARKDOWN_BYTES);
}

export function renderJUnit(report) {
  const { summary } = report;
  const errors = report.run_error ? 1 : 0;
  const lines = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    `<testsuite name="insomnia-run" tests="${summary.total + errors}" failures="${summary.failed}" errors="${errors}" skipped="${summary.skipped}">`,
  ];
  for (const item of report.results) {
    const name = escapeXml(item.description || `result-${item.id}`);
    const timeAttr =
      typeof item.duration_seconds === "number"
        ? ` time="${item.duration_seconds.toFixed(6)}"`
        : "";
    if (item.status === "passed") {
      lines.push(`  <testcase classname="insomnia-run" name="${name}"${timeAttr} />`);
    } else if (item.status === "skipped") {
      lines.push(
        `  <testcase classname="insomnia-run" name="${name}"${timeAttr}><skipped /></testcase>`
      );
    } else {
      const msg = escapeXml(item.message || "Assertion failed");
      lines.push(
        `  <testcase classname="insomnia-run" name="${name}"${timeAttr}><failure message="${msg}">${msg}</failure></testcase>`
      );
    }
  }
  if (report.run_error) {
    const msg = escapeXml(report.run_error.message);
    lines.push(
      `  <testcase classname="insomnia-run" name="run-error"><error type="${escapeXml(report.run_error.kind)}" message="${msg}">${msg}</error></testcase>`
    );
  }
  lines.push("</testsuite>", "");
  return lines.join("\n");
}

export function formatAnnotations(report) {
  const out = [];
  if (report.run_error) {
    out.push(`::error title=Insomnia Run Error::${escapeWorkflowCommand(report.run_error.message)}`);
  }
  for (const item of report.results) {
    if (out.length >= MAX_ANNOTATIONS) {
      break;
    }
    if (item.status === "failed") {
      const msg = item.message ? `${item.description}: ${item.message}` : item.description;
      out.push(`::error title=Insomnia Run Failure::${escapeWorkflowCommand(msg)}`);
    }
  }
  return out;
}

export function writeReportBundle(reportDir, report, { workflowUrl = "", env = process.env } = {}) {
  const jsonFile = path.join(reportDir, "report.json");
  const junitFile = path.join(reportDir, "junit.xml");
  const mdFile = path.join(reportDir, "report.md");
  const jsonText = `${JSON.stringify(report, null, 2)}\n`;
  const junitText = renderJUnit(report);
  const markdown = renderMarkdown(report, { workflowUrl });
  writeRegularFileSafe(jsonFile, jsonText);
  writeRegularFileSafe(junitFile, junitText);
  writeRegularFileSafe(mdFile, markdown);
  if (env.GITHUB_STEP_SUMMARY) {
    appendRegularFileSafe(env.GITHUB_STEP_SUMMARY, `${markdown}\n`);
  }
  return {
    reportDirectory: reportDir,
    jsonFile,
    junitFile,
    markdownFile: mdFile,
    markdown,
    annotations: formatAnnotations(report),
  };
}
