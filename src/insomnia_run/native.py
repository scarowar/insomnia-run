"""Project Inso's private collection report onto the public report contract."""

import json
import math
import re
from typing import Any

from .models import (
    InsoResult,
    InsoRunReport,
    InsoStatus,
    RequestExecution,
    RunError,
    ValidationError,
)

_CREDENTIAL_HEADER = re.compile(
    r"auth|cookie|token|secret|passw|credential|api[-_]?key|csrf|xsrf|bearer|basic|session|jwt",
    re.I,
)
_STATUSES = {
    "passed": InsoStatus.PASS,
    "failed": InsoStatus.FAIL,
    "skipped": InsoStatus.SKIP,
}


def validate_capture_headers(names: list[str]) -> list[str]:
    result = []
    for name in names:
        name = name.strip().lower()
        if not re.fullmatch(
            r"[a-z0-9!#$%&'+.^_`|~-]{1,128}", name
        ) or _CREDENTIAL_HEADER.search(name):
            raise ValueError(
                "Response header names must be explicit and non-credential-bearing."
            )
        if name not in result:
            result.append(name)
    return result


def _seconds(milliseconds: float | None) -> float | None:
    return milliseconds / 1000 if milliseconds is not None else None


def _parse_optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string or null")
    return value


def _parse_nonneg_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a number or null")
    try:
        number = float(value)
    except OverflowError as error:
        raise ValueError(f"{field_name} must be finite and non-negative") from error
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field_name} must be finite and non-negative")
    return number


def _parse_optional_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer or null")
    return value


def _parse_nonneg_int(value: Any, field_name: str) -> int | None:
    parsed = _parse_optional_int(value, field_name)
    if parsed is not None and parsed < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return parsed


def _parse_response(raw: Any) -> tuple[str | None, int | None, float | None, Any]:
    if raw is None:
        return None, None, None, None
    if not isinstance(raw, dict):
        raise TypeError("response must be an object or null")
    status = _parse_optional_str(raw.get("status"), "response.status")
    code = _parse_optional_int(raw.get("code"), "response.code")
    response_time = _parse_nonneg_float(raw.get("responseTime"), "responseTime")
    return status, code, response_time, raw.get("headers", {})


def _parse_test(raw: Any, result_id: int, execution_id: int) -> InsoResult:
    if not isinstance(raw, dict):
        raise TypeError("test must be an object")
    test_case = raw["testCase"]
    status = raw["status"]
    if not isinstance(test_case, str) or not isinstance(status, str):
        raise TypeError("testCase and status must be strings")
    execution_time = _parse_nonneg_float(raw.get("executionTime"), "executionTime")
    error_message = _parse_optional_str(raw.get("errorMessage"), "errorMessage")
    return InsoResult(
        id=result_id,
        status=_STATUSES[status],
        description=test_case,
        message=error_message,
        duration_seconds=_seconds(execution_time),
        execution_id=execution_id,
    )


def _captured_headers(raw_headers: object, names: list[str]) -> dict[str, str]:
    selected: dict[str, str] = {}
    if not isinstance(raw_headers, dict):
        return selected
    for name, value in raw_headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        key = name.lower()
        if key in names and len(value.encode("utf-8", errors="replace")) <= 2048:
            selected[key] = value
    return selected


def _parse_execution(
    raw: Any, occurrence: int, headers: list[str]
) -> tuple[RequestExecution, list[Any]]:
    if not isinstance(raw, dict):
        raise TypeError("execution must be an object")
    request = raw["request"]
    tests = raw["tests"]
    if not isinstance(request, dict) or not isinstance(tests, list):
        raise TypeError("request must be an object and tests must be a list")
    req_name = request.get("name")
    req_id = request.get("_id")
    if not isinstance(req_name, str) or not isinstance(req_id, str):
        raise ValueError("Invalid request identity.")
    iteration = _parse_nonneg_int(raw.get("iteration"), "iteration")
    status, code, response_time, raw_headers = _parse_response(raw.get("response"))
    selected_headers: dict[str, str] = {}
    if headers and raw.get("response") is not None:
        selected_headers = _captured_headers(raw_headers, headers)
    execution = RequestExecution(
        id=occurrence,
        request_id=req_id,
        name=req_name,
        iteration=iteration,
        status_code=code,
        status=status,
        duration_seconds=_seconds(response_time),
        headers=selected_headers,
    )
    return execution, tests


def parse_native_report(
    payload: str, *, capture_headers: list[str] | None = None
) -> InsoRunReport:
    headers = validate_capture_headers(capture_headers or [])
    try:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise TypeError("native report must be an object")
        executions = data["executions"]
        if not isinstance(executions, list):
            raise TypeError("executions must be a list")
        report_error = _parse_optional_str(data.get("error"), "error")
        report = InsoRunReport(plan_end=0, source="native")
        for occurrence, raw_execution in enumerate(executions, 1):
            execution, raw_tests = _parse_execution(raw_execution, occurrence, headers)
            report.executions.append(execution)
            for raw_test in raw_tests:
                report.results.append(
                    _parse_test(raw_test, len(report.results) + 1, occurrence)
                )
        report.plan_end = len(report.results)
        if report_error:
            report.complete = False
            report.run_error = RunError(kind="execution", message=report_error)
        return report
    except (
        ValidationError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        json.JSONDecodeError,
        RecursionError,
    ):
        raise ValueError("Invalid native Inso report.") from None
