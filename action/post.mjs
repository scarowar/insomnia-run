import path from "node:path";
import { fileURLToPath } from "node:url";
import { saveInsoToCache } from "./inso.mjs";
import { escapeWorkflowCommand } from "./reporter.mjs";

export async function runPost({
  env = process.env,
  log = (line) => process.stdout.write(`${line}\n`),
} = {}) {
  const key = env["STATE_inso-cache-key"] || "";
  const binaryPath = env["STATE_inso-cache-binary"] || "";
  const resultsUrl = env.ACTIONS_RESULTS_URL || "";
  const runtimeToken = env.ACTIONS_RUNTIME_TOKEN || "";
  if (!key || !binaryPath || !resultsUrl || !runtimeToken) {
    return { saved: false };
  }
  try {
    const saved = await saveInsoToCache({ key, binaryPath, resultsUrl, runtimeToken });
    return { saved };
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    log(`::warning::${escapeWorkflowCommand(`Inso cache save failed: ${msg}`)}`);
    return { saved: false };
  }
}

const isEntrypoint =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isEntrypoint) {
  runPost().catch(() => {
    // Post cache save is strictly best-effort.
  });
}
