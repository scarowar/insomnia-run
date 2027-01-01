"""Tests for native CTRF JSON report generation across Reporter, CLI, and Action."""

import json
from pathlib import Path
from unittest.mock import patch

from insomnia_run import action_runtime
from insomnia_run.engine import ReportOptions, _redact_report, execute_run
from insomnia_run.models import (
    InsoCollectionOptions,
    InsoResult,
    InsoRunReport,
    InsoStatus,
    RequestExecution,
    RunError,
    RunType,
)
from insomnia_run.privacy import Redactor
from insomnia_run.reporter import Reporter


def _sample_report(*, include_error: bool = False) -> InsoRunReport:
    run_error = (
        RunError(kind="execution", message="Request timed out with tok_secret_123")
        if include_error
        else None
    )
    return InsoRunReport(
        run_type=RunType.COLLECTION,
        target_name="Orders API",
        duration_seconds=1.25,
        plan_start=1,
        plan_end=3,
        executions=[
            RequestExecution(id=1, name="GET /orders", status_code=200),
            RequestExecution(id=2, name="POST /orders", status_code=500),
        ],
        results=[
            InsoResult(
                id=1,
                description="status is 200",
                status=InsoStatus.PASS,
                duration_seconds=0.1234,
                execution_id=1,
            ),
            InsoResult(
                id=2,
                description="token tok_secret_123 rejected",
                status=InsoStatus.FAIL,
                duration_seconds=0.456,
                message="Expected 200, got 500 for tok_secret_123",
                execution_id=2,
            ),
            InsoResult(
                id=3,
                description="skipped check",
                status=InsoStatus.SKIP,
            ),
        ],
        run_error=run_error,
    )


def test_generate_ctrf_maps_statuses_suites_durations_and_redacts_secrets() -> None:
    report = _sample_report(include_error=True)
    redactor = Redactor(values=["tok_secret_123"])
    redacted = _redact_report(report, redactor, in_place=False)
    raw = Reporter().generate_ctrf(redacted)
    data = json.loads(raw)

    assert "tok_secret_123" not in raw
    results = data["results"]
    assert results["tool"]["name"] == "insomnia-run"

    summary = results["summary"]
    assert summary["tests"] == 4
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert summary["pending"] == 0
    assert summary["skipped"] == 1
    assert summary["other"] == 1
    assert summary["start"] > 1_000_000_000_000
    assert summary["stop"] - summary["start"] == 1250

    tests = results["tests"]
    assert tests[0] == {
        "name": "status is 200",
        "status": "passed",
        "duration": 123,
        "suite": "GET /orders",
    }
    assert tests[1]["status"] == "failed"
    assert tests[1]["duration"] == 456
    assert tests[1]["suite"] == "POST /orders"
    assert "tok_secret_123" not in tests[1]["name"]
    assert "tok_secret_123" not in tests[1]["message"]
    assert tests[2] == {
        "name": "skipped check",
        "status": "skipped",
        "duration": 0,
        "suite": "Orders API",
    }
    assert tests[3]["status"] == "other"
    assert "tok_secret_123" not in tests[3]["message"]


def test_execute_run_writes_ctrf_output_file(tmp_path: Path) -> None:
    ctrf_path = tmp_path / "ctrf.json"
    report = _sample_report()

    with patch("insomnia_run.engine.InsoRunner") as runner_cls:
        runner_cls.return_value.run_collection.return_value = report
        outcome = execute_run(
            InsoCollectionOptions(working_dir="suite.yaml"),
            ReportOptions(ctrf_output=str(ctrf_path)),
            emit_markdown=False,
        )

    assert outcome.exit_code == 1
    assert ctrf_path.is_file()
    parsed = json.loads(ctrf_path.read_text(encoding="utf-8"))
    assert parsed["results"]["summary"]["tests"] == 3
    assert parsed["results"]["summary"]["other"] == 0
    assert parsed["results"]["summary"]["start"] > 1_000_000_000_000
    assert parsed["results"]["summary"]["stop"] >= parsed["results"]["summary"]["start"]


def test_action_runtime_emits_ctrf_file_and_empty_on_early_error(
    tmp_path: Path,
) -> None:
    output_file = tmp_path / "github_output"
    summary_file = tmp_path / "summary.md"
    env = {
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "COMMAND": "collection",
        "WORKING_DIR": "suite.yaml",
    }

    with patch("insomnia_run.engine.InsoRunner") as runner_cls:
        runner_cls.return_value.run_collection.return_value = _sample_report()
        code = action_runtime.run_action(env)

    assert code == 0
    raw_out = output_file.read_text(encoding="utf-8")
    assert "ctrf-file<<" in raw_out
    report_dirs = list(tmp_path.glob("insomnia-run-reports.*"))
    assert len(report_dirs) == 1
    ctrf_file = report_dirs[0] / "ctrf.json"
    assert ctrf_file.is_file()
    parsed = json.loads(ctrf_file.read_text(encoding="utf-8"))
    assert parsed["results"]["tool"]["name"] == "insomnia-run"

    assert action_runtime._EMPTY_REPORT_OUTPUTS["ctrf-file"] == ""
