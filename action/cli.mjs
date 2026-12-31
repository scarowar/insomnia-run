#!/usr/bin/env node
import { CLI_USAGE, ConfigError, parseCliArgs } from "./config.mjs";
import { runAction } from "./main.mjs";

async function main() {
  let parsed;
  try {
    parsed = parseCliArgs(process.argv.slice(2), process.env);
  } catch (err) {
    if (err instanceof ConfigError) {
      process.stderr.write(`${err.message}\n\n${CLI_USAGE}\n`);
      process.exitCode = 2;
      return;
    }
    throw err;
  }
  if (parsed.help) {
    process.stdout.write(`${CLI_USAGE}\n`);
    return;
  }
  const result = await runAction({
    config: parsed,
    env: process.env,
    log: (line) => process.stderr.write(`${line}\n`),
  });
  process.stdout.write(`${JSON.stringify(result.outputs, null, 2)}\n`);
  process.exitCode = result.processExitCode;
}

main().catch((err) => {
  process.stderr.write(`${err instanceof Error ? err.message : String(err)}\n`);
  process.exitCode = 1;
});
