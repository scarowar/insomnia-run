"""Contract tests exercising the real Inso binary when installed."""

from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Thread
from typing import cast

import pytest

from insomnia_run.models import InsoCollectionOptions, InsoTestOptions, RunType
from insomnia_run.runner import (
    _COLLECTION_CLI_PREFIX_SPECS,
    _COLLECTION_CLI_SUFFIX_SPECS,
    _COMMON_CLI_SPECS,
    _TEST_CLI_SPECS,
    InsoRunner,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
_HELP_FLAG = "--help"
_REQUIRE_ENV = "INSOMNIA_RUN_REQUIRE_INSO_CONTRACT"
_COLLECTION_CMD = "collection"
_TEST_CMD = "test"
_HOST = "127.0.0.1"


def _find_real_inso() -> str | None:
    configured = os.environ.get("INSOMNIA_RUN_INSO_BINARY", "").strip()
    if configured:
        candidate = Path(configured)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("inso")
    if found:
        return found
    usr_local = Path("/usr/local/bin/inso")
    if usr_local.is_file() and os.access(usr_local, os.X_OK):
        return str(usr_local)
    return None


def _require_inso() -> str:
    binary = _find_real_inso()
    if binary:
        return binary
    if os.environ.get(_REQUIRE_ENV) == "1":
        pytest.fail(
            "Real inso binary is required for contract tests "
            f"({_REQUIRE_ENV}=1), but was not found on PATH or /usr/local/bin/inso."
        )
    pytest.skip("Real inso binary not installed in this environment")


def _load_fixture_handler() -> type[BaseHTTPRequestHandler]:
    spec = importlib.util.spec_from_file_location(
        "e2e_server_contract", FIXTURES / "e2e_server.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(type[BaseHTTPRequestHandler], module.FixtureHandler)


@pytest.fixture
def local_fixture_server() -> Iterator[int]:
    handler = _load_fixture_handler()
    server = ThreadingHTTPServer((_HOST, 0), handler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_help(inso_bin: str, *args: str) -> str:
    proc = subprocess.run(
        [inso_bin, *args, _HELP_FLAG],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout + proc.stderr


def _assert_flags_documented(help_text: str, flags: set[str], label: str) -> None:
    missing = sorted(
        flag
        for flag in flags
        if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text)
    )
    assert not missing, f"Undocumented {label} flag(s): {missing}"


def test_assert_flags_documented_requires_complete_flag_name() -> None:
    with pytest.raises(AssertionError, match="--env"):
        _assert_flags_documented("  --env-var <key=value>", {"--env"}, _COLLECTION_CMD)
    _assert_flags_documented("  -e, --env <identifier>", {"--env"}, _COLLECTION_CMD)


def test_runner_cli_flags_match_real_inso_help() -> None:
    inso_bin = _require_inso()
    top_help = _run_help(inso_bin)
    collection_help = _run_help(inso_bin, "run", _COLLECTION_CMD)
    test_help = _run_help(inso_bin, "run", _TEST_CMD)

    base_collection_cmd = InsoRunner._base_cmd(RunType.COLLECTION, "fixture")
    base_test_cmd = InsoRunner._base_cmd(RunType.TEST, "fixture")
    base_collection_flags = {tok for tok in base_collection_cmd if tok.startswith("-")}
    base_test_flags = {tok for tok in base_test_cmd if tok.startswith("-")}

    common_flags = {flag for _, flag, _ in _COMMON_CLI_SPECS}
    collection_flags = (
        base_collection_flags
        | common_flags
        | {flag for _, flag, _ in _COLLECTION_CLI_PREFIX_SPECS}
        | {flag for _, flag, _ in _COLLECTION_CLI_SUFFIX_SPECS}
        | {"--env-var", "--output"}
    )
    test_flags = (
        base_test_flags | common_flags | {flag for _, flag, _ in _TEST_CLI_SPECS}
    )

    _assert_flags_documented(
        top_help + "\n" + collection_help, collection_flags, _COLLECTION_CMD
    )
    _assert_flags_documented(top_help + "\n" + test_help, test_flags, _TEST_CMD)

    reporter_pattern = re.compile(r"--reporter\b.*\[([^\]]+)\]")
    for label, text in ((_COLLECTION_CMD, collection_help), (_TEST_CMD, test_help)):
        match = reporter_pattern.search(text)
        assert match is not None, f"No --reporter choices found in {label} help"
        choices = {item.strip() for item in match.group(1).split(",")}
        assert "tap" in choices, f"'tap' missing from {label} --reporter choices"


def test_real_inso_collection_and_test_execution_succeeds(
    tmp_path: Path, local_fixture_server: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    inso_bin = _require_inso()
    shim_dir = tmp_path / "inso-shim"
    shim_dir.mkdir()
    (shim_dir / "inso").symlink_to(Path(inso_bin).resolve())
    current_path = os.environ.get("PATH", "")
    new_path = (
        f"{shim_dir}{os.pathsep}{current_path}" if current_path else str(shim_dir)
    )
    monkeypatch.setenv("PATH", new_path)
    base_url = f"{_HOST}:8765"
    target_url = f"{_HOST}:{local_fixture_server}"

    collection_file = tmp_path / "passing_suite.yaml"
    collection_file.write_text(
        (FIXTURES / "passing_suite.yaml")
        .read_text(encoding="utf-8")
        .replace(base_url, target_url),
        encoding="utf-8",
    )
    collection_report = InsoRunner().run_collection(
        InsoCollectionOptions(
            working_dir=str(collection_file),
            identifier="wrk_passing_001",
            no_proxy=_HOST,
        )
    )
    assert collection_report.complete is True
    assert collection_report.source == "native"
    assert len(collection_report.results) == 3
    assert collection_report.passed_count == 3
    assert collection_report.failed_count == 0
    assert collection_report.run_error is None

    test_file = tmp_path / "passing_test_suite.yaml"
    test_file.write_text(
        (FIXTURES / "passing_test_suite.yaml")
        .read_text(encoding="utf-8")
        .replace(base_url, target_url),
        encoding="utf-8",
    )
    test_report = InsoRunner().run_test(
        InsoTestOptions(
            working_dir=str(test_file),
            identifier="wrk_test_passing_001",
            no_proxy=_HOST,
        )
    )
    assert test_report.complete is True
    assert test_report.failed_count == 0
    assert test_report.passed_count > 0
    assert test_report.run_error is None
