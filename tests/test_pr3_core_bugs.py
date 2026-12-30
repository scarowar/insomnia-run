"""Regression tests for PR 3 core parser, model, engine, reporter, and CLI fixes."""

import io
import json
import math
import os
from unittest.mock import patch
from xml.etree import ElementTree

import pytest

from insomnia_run import engine, report_files
from insomnia_run.cli_options import MAX_EXECUTION_TIMEOUT
from insomnia_run.main import run_cli
from insomnia_run.models import (
    InsoCollectionOptions,
    InsoResult,
    InsoRunReport,
    InsoStatus,
    InsoTestOptions,
    RequestExecution,
    ValidationError,
)
from insomnia_run.native import parse_native_report
from insomnia_run.parser import TapParser
from insomnia_run.privacy import Redactor
from insomnia_run.reporter import Reporter

_FIXTURE = "fixture"
_INVALID_NATIVE = "Invalid native"
_FIRST = "First"
_STATUS_200 = "status 200"


def _native_payload(
    *, code: int = 200, response_time: float = 1.0, tests: list[dict] | None = None
) -> str:
    return json.dumps(
        {
            "executions": [
                {
                    "request": {"_id": "r1", "name": "req"},
                    "response": {
                        "code": code,
                        "status": "OK",
                        "responseTime": response_time,
                    },
                    "tests": tests or [],
                }
            ]
        }
    )


def _run_failing_progress() -> None:
    with engine._execution_progress(True, err=True):
        raise RuntimeError("boom")


def test_not_ok_with_skip_text_stays_fail():
    report = TapParser().parse(
        "not ok 1 - GET /items # skip button missing\n"
        "ok 2 - pending # skip reason\n"
        "1..2\n"
    )
    assert report.results[0].status == InsoStatus.FAIL
    assert report.results[1].status == InsoStatus.SKIP
    assert report.exit_code == 1


@pytest.mark.parametrize(
    "tap",
    [
        f"TAP version {'9' * 5000}\nok 1 - check\n1..1\n",
        f"ok 1 - check\n1..{'9' * 5000}\n",
        f"ok {'9' * 5000} - check\n1..1\n",
    ],
)
def test_huge_tap_integers_return_incomplete_protocol_report(tap):
    report = TapParser().parse(tap)
    assert report.complete is False
    assert report.run_error is not None
    assert report.run_error.kind == "protocol"
    assert report.exit_code == 3


def test_tap_leading_zeros_and_ascii_digits():
    leading = TapParser().parse(
        "TAP version 0000000000000000001\n"
        "ok 0000000000000000001 - check\n"
        "1..0000000000000000001\n",
        require_tap=True,
    )
    assert leading.complete is True
    assert leading.tap_version == 1
    assert leading.plan_end == 1

    unicode_tap = TapParser().parse(
        "TAP version \u0661\u0663\nok \u0661 - check\n\u0661..\u0661\n",
        require_tap=True,
    )
    assert unicode_tap.complete is False
    assert unicode_tap.exit_code == 3


def test_tap_diagnostics_preserve_blank_lines_and_trailing_spaces():
    report = TapParser().parse(
        "TAP version 13\nnot ok 1 - fails\n  ---   \n  a: 1\n\n  b: 2\n  ...   \n1..1\n"
    )
    assert report.results[0].message == "a: 1\n\nb: 2"

    truncated = TapParser().parse(
        "TAP version 13\nnot ok 1 - fails\n  ---\n  a: 1\n    \n\n"
    )
    assert truncated.results[0].message == "a: 1"


def test_negative_zero_duration_native_and_model_parity():
    model_result = InsoResult(
        id=1, status=InsoStatus.PASS, description="x", duration_seconds=-0.0
    )
    assert model_result.duration_seconds == 0.0
    assert math.copysign(1.0, model_result.duration_seconds) > 0

    model_exec = RequestExecution(id=1, name="req", duration_seconds=-0.0)
    assert math.copysign(1.0, model_exec.duration_seconds) > 0

    model_report = InsoRunReport(plan_end=0, duration_seconds=-0.0)
    assert math.copysign(1.0, model_report.duration_seconds) > 0

    neg_response = _native_payload(response_time=-0.0)
    with pytest.raises(ValueError, match=_INVALID_NATIVE):
        parse_native_report(neg_response)
    neg_test = _native_payload(
        tests=[{"testCase": "t1", "status": "passed", "executionTime": -0.0}]
    )
    with pytest.raises(ValueError, match=_INVALID_NATIVE):
        parse_native_report(neg_test)


def test_negative_http_status_code_rejected_in_native_and_matches_v1_schema():
    assert RequestExecution(id=1, name="req", status_code=-1).status_code == -1
    assert RequestExecution(id=1, name="req", status_code=0).status_code == 0
    assert RequestExecution(id=1, name="req", status_code=200).status_code == 200

    neg_code = _native_payload(code=-1)
    with pytest.raises(ValueError, match=_INVALID_NATIVE):
        parse_native_report(neg_code)


def test_model_copy_rejects_unknown_keys_including_non_string():
    result = InsoResult(id=1, status=InsoStatus.PASS, description="ok")
    with pytest.raises(ValueError, match="nonexistent"):
        result.model_copy(update={"nonexistent": 1})
    with pytest.raises(ValueError, match="123"):
        result.model_copy(update={123: "bad"})


def test_model_validate_revalidates_copies_and_preserves_subclass():
    result = InsoResult(
        id=1, status=InsoStatus.PASS, description="ok", duration_seconds=1.0
    )
    validated = InsoResult.model_validate(result)
    assert validated == result
    assert validated is not result

    object.__setattr__(result, "duration_seconds", -1.0)
    with pytest.raises(ValidationError):
        InsoResult.model_validate(result)

    from dataclasses import dataclass, field

    @dataclass(kw_only=True)
    class _SubResult(InsoResult):
        tags: list[str] = field(default_factory=list)
        alias_tags: list[str] = field(default_factory=list)

        def __post_init__(self) -> None:
            super().__post_init__()
            self.extra_state = "kept"

    shared = ["a"]
    sub = _SubResult(
        id=2,
        status=InsoStatus.PASS,
        description="sub",
        tags=shared,
        alias_tags=shared,
    )
    sub_validated = InsoResult.model_validate(sub)
    assert type(sub_validated) is _SubResult
    assert sub_validated.tags is not sub.tags
    assert sub_validated.tags is sub_validated.alias_tags
    assert sub_validated.tags == ["a"]
    assert sub_validated.extra_state == "kept"

    nested = InsoRunReport(plan_end=1, results=[sub])
    assert type(nested.results[0]) is _SubResult
    assert nested.results[0].extra_state == "kept"
    assert nested.results[0].tags is nested.results[0].alias_tags
    assert nested.results[0].tags is not sub.tags

    @dataclass(kw_only=True)
    class _SubExecution(RequestExecution):
        def __post_init__(self) -> None:
            super().__post_init__()
            self.alias_headers = self.headers

    sub_exec = _SubExecution(id=1, name="req", headers={"x-a": "1"})
    validated_exec = RequestExecution.model_validate(sub_exec)
    assert validated_exec.headers is validated_exec.alias_headers
    assert validated_exec.headers is not sub_exec.headers
    validated_exec.headers["x-b"] = "2"
    assert validated_exec.alias_headers == {"x-a": "1", "x-b": "2"}
    assert "x-b" not in sub_exec.headers

    nested_exec = InsoRunReport(plan_end=0, executions=[sub_exec])
    assert nested_exec.executions[0].headers is nested_exec.executions[0].alias_headers
    assert nested_exec.executions[0].headers is not sub_exec.headers

    shared_rows = [{"id": 1, "status": "PASS", "description": "ok", "name": "req"}]
    shared_report = InsoRunReport(plan_end=1).model_copy(
        update={"results": shared_rows, "executions": shared_rows}
    )
    validated_shared = InsoRunReport.model_validate(shared_report)
    assert type(validated_shared.results[0]) is InsoResult
    assert type(validated_shared.executions[0]) is RequestExecution
    assert shared_rows == [
        {"id": 1, "status": "PASS", "description": "ok", "name": "req"}
    ]


def test_execution_timeout_upper_bound_enforced():
    assert (
        InsoCollectionOptions(
            working_dir=_FIXTURE, execution_timeout=MAX_EXECUTION_TIMEOUT
        ).execution_timeout
        == MAX_EXECUTION_TIMEOUT
    )
    with pytest.raises(ValidationError):
        InsoCollectionOptions(
            working_dir=_FIXTURE, execution_timeout=MAX_EXECUTION_TIMEOUT + 1
        )
    with pytest.raises(ValidationError):
        InsoTestOptions(
            working_dir=_FIXTURE, execution_timeout=MAX_EXECUTION_TIMEOUT + 1
        )

    argv = [
        "run-collection",
        "-w",
        _FIXTURE,
        "--execution-timeout",
        str(MAX_EXECUTION_TIMEOUT + 1),
    ]
    with pytest.raises(SystemExit) as exc:
        run_cli(argv)
    assert exc.value.code == 2

    from insomnia_run import action_runtime

    with pytest.raises(ValidationError) as val_exc:
        InsoCollectionOptions(
            working_dir=_FIXTURE, execution_timeout=MAX_EXECUTION_TIMEOUT + 1
        )
    diagnostic = action_runtime._configuration_diagnostics(val_exc.value)
    assert str(MAX_EXECUTION_TIMEOUT) in diagnostic


def test_safe_echo_ignores_closed_stream_value_error(monkeypatch):
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(engine.sys, "stderr", closed)
    engine._safe_echo("heartbeat", err=True)


def test_execution_progress_logs_failed_on_exception(capsys):
    with pytest.raises(RuntimeError, match="boom"):
        _run_failing_progress()
    err = capsys.readouterr().err
    assert "Inso execution failed" in err
    assert "Inso execution finished" not in err


def test_annotation_newline_only_added_when_commands_emitted(monkeypatch, capsys):
    monkeypatch.setattr(
        engine,
        "_render_markdown_safely",
        lambda *_a, **_kw: ("no-newline-summary", True, False),
    )
    failing = InsoRunReport(
        plan_end=1,
        results=[
            InsoResult(id=1, status=InsoStatus.FAIL, description="check", message="bad")
        ],
    )
    engine.finalize_report_result(
        failing,
        workflow_url=None,
        include_raw_output=False,
        output_format="json",
        destinations={},
        redactor=Redactor(),
        annotations=True,
        emit_markdown=True,
    )
    assert "no-newline-summary\n::error title=Insomnia Run::" in capsys.readouterr().out

    passing = InsoRunReport(
        plan_end=1,
        results=[InsoResult(id=1, status=InsoStatus.PASS, description="ok")],
    )
    engine.finalize_report_result(
        passing,
        workflow_url=None,
        include_raw_output=False,
        output_format="json",
        destinations={},
        redactor=Redactor(),
        annotations=True,
        emit_markdown=True,
    )
    assert capsys.readouterr().out == "no-newline-summary"

    assert (
        engine._needs_annotation_newline(
            emit_markdown=True,
            json_stderr=True,
            markdown="no-newline-summary",
            files_failed=True,
        )
        is False
    )


def test_duplicate_execution_id_attributes_consistently_across_outputs():
    report = InsoRunReport(
        plan_end=1,
        source="native",
        executions=[
            RequestExecution(id=1, request_id="r1", name=_FIRST, iteration=0),
            RequestExecution(id=1, request_id="r2", name="Duplicate", iteration=1),
        ],
        results=[
            InsoResult(
                id=1,
                status=InsoStatus.FAIL,
                description=_STATUS_200,
                execution_id=1,
            )
        ],
    )
    markdown = Reporter().generate_markdown(report)
    assert markdown.count(_STATUS_200) == 1
    assert any(_FIRST in line and _STATUS_200 in line for line in markdown.splitlines())

    suite = ElementTree.fromstring(Reporter().generate_junit(report))
    testcases = suite.findall("testcase")
    assert len(testcases) == 1
    assert _FIRST in testcases[0].attrib["classname"]
    assert "Duplicate" not in testcases[0].attrib["classname"]

    emitted: list[str] = []
    with patch.object(
        engine, "_echo", side_effect=lambda msg, err=False, nl=True: emitted.append(msg)
    ):
        engine.emit_annotations(report, err=False)
    assert emitted == [
        f"::error title=Insomnia Run::{_FIRST} / Iteration 1: {_STATUS_200}"
    ]


def test_open_parent_tolerates_mkdir_file_exists_race(tmp_path, monkeypatch):
    destination = tmp_path / "nested" / "report.json"
    real_mkdir = os.mkdir
    raced = False

    def _racy_mkdir(path, mode=0o777, *, dir_fd=None):
        nonlocal raced
        if not raced and path == "nested" and dir_fd is not None:
            raced = True
            real_mkdir(path, mode=mode, dir_fd=dir_fd)
            raise FileExistsError("simulated concurrent mkdir")
        real_mkdir(path, mode=mode, dir_fd=dir_fd)

    monkeypatch.setattr(report_files.os, "mkdir", _racy_mkdir)
    fd = report_files._open_parent(destination, restricted=True)
    try:
        assert raced is True
        assert os.path.samestat(os.fstat(fd), destination.parent.stat())
    finally:
        os.close(fd)


def test_bare_cli_prints_help_and_exits_zero(capsys):
    assert run_cli([]) == 0
    stdout = capsys.readouterr().out
    assert "usage: insomnia-run" in stdout


@pytest.mark.parametrize(
    ("raw_value", "expected_code", "expected_headers"),
    [
        ("X-Request-ID,", 0, ["x-request-id"]),
        (",", 2, None),
        (" , , ", 2, None),
        ("X-A,,X-B", 2, None),
    ],
)
def test_capture_response_headers_trailing_comma_policy(
    raw_value, expected_code, expected_headers
):
    with patch(
        "insomnia_run.engine.InsoRunner.run_collection",
        return_value=InsoRunReport(plan_end=0),
    ) as run_col:
        code = run_cli(
            [
                "run-collection",
                "-w",
                _FIXTURE,
                "--capture-response-headers",
                raw_value,
            ]
        )
    assert code == expected_code
    if expected_headers is not None:
        assert run_col.call_args.args[0].capture_response_headers == expected_headers
    else:
        assert run_col.call_count == 0
