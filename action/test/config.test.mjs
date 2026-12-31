import assert from "node:assert/strict";
import test from "node:test";
import {
  ConfigError,
  DEFAULT_INSO_VERSION,
  parseActionInputs,
  parseCliArgs,
  tokenizeArgs,
} from "../config.mjs";

test("parseActionInputs applies minimal v1 defaults", () => {
  const cfg = parseActionInputs({
    "INPUT_WORKING-DIRECTORY": "./api",
  });
  assert.equal(cfg.workingDirectory, "./api");
  assert.equal(cfg.command, "collection");
  assert.equal(cfg.executionTimeout, 300);
  assert.equal(cfg.insoVersion, DEFAULT_INSO_VERSION);
  assert.equal(cfg.cacheInso, true);
  assert.equal(cfg.offline, false);
  assert.equal(cfg.prComment, true);
  assert.equal(cfg.githubToken, "");
  assert.equal(cfg.uploadArtifact, false);
  assert.equal(cfg.artifactName, "insomnia-run-reports");
  assert.equal(cfg.failOnError, true);
  assert.deepEqual(cfg.args, []);
});

test("tokenizeArgs handles quotes, escapes, and rejects unterminated quotes", () => {
  assert.deepEqual(tokenizeArgs('--bail --env-var "a=hello world" \'b=two\\ words\''), [
    "--bail",
    "--env-var",
    "a=hello world",
    "b=two\\ words",
  ]);
  assert.throws(() => tokenizeArgs('--env-var "unterminated'), ConfigError);
  assert.throws(() => tokenizeArgs("bad\u0000arg"), ConfigError);
});

test("parseActionInputs rejects blocked override flags and invalid fields", () => {
  assert.throws(
    () =>
      parseActionInputs({
        "INPUT_WORKING-DIRECTORY": "./api",
        INPUT_ARGS: "--reporter=tap",
      }),
    ConfigError
  );
  assert.throws(
    () =>
      parseActionInputs({
        "INPUT_WORKING-DIRECTORY": "./api",
        INPUT_ARGS: "-w /tmp",
      }),
    ConfigError
  );
  assert.throws(
    () => parseActionInputs({ "INPUT_WORKING-DIRECTORY": "" }),
    ConfigError
  );
  assert.throws(
    () =>
      parseActionInputs({
        "INPUT_WORKING-DIRECTORY": "./api",
        "INPUT_INSO-ARCHIVE": "https://example.com/inso.zip",
      }),
    ConfigError
  );
  assert.throws(
    () =>
      parseActionInputs({
        "INPUT_WORKING-DIRECTORY": "./api",
        "INPUT_EXECUTION-TIMEOUT": "0",
      }),
    ConfigError
  );
});

test("parseCliArgs supports flags, --no- toggles, and passthrough after --", () => {
  const cfg = parseCliArgs([
    "--working-directory",
    "./col",
    "--command",
    "test",
    "--no-fail-on-error",
    "--offline",
    "--redact-value",
    "supersecret",
    "--",
    "--bail",
  ]);
  assert.equal(cfg.workingDirectory, "./col");
  assert.equal(cfg.command, "test");
  assert.equal(cfg.failOnError, false);
  assert.equal(cfg.offline, true);
  assert.deepEqual(cfg.redactValues, ["supersecret"]);
  assert.deepEqual(cfg.args, ["--bail"]);
  assert.deepEqual(parseCliArgs(["--help"]), { help: true });
});

test("parseActionInputs blocks short/case/identifier bypasses and invalid semver", () => {
  for (const args of ["-rjson", "-w/tmp", "--REPORTER=tap", "--workingdir /tmp", "-vr"]) {
    assert.throws(
      () => parseActionInputs({ "INPUT_WORKING-DIRECTORY": "./api", INPUT_ARGS: args }),
      ConfigError,
      `expected ${args} to be blocked`
    );
  }
  assert.throws(
    () => parseActionInputs({ "INPUT_WORKING-DIRECTORY": "./api", INPUT_IDENTIFIER: "-rtap" }),
    ConfigError
  );
  for (const badVer of ["1.2.3-", "1.2.3-..", "1.2.3-a..b", "01.02.03", "1.2.3-01"]) {
    assert.throws(
      () => parseActionInputs({ "INPUT_WORKING-DIRECTORY": "./api", "INPUT_INSO-VERSION": badVer }),
      ConfigError,
      `expected ${badVer} to be rejected`
    );
  }
});
