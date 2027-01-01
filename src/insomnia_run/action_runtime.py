"""Composite-action adapter. Report files, not process streams, are authoritative."""

from collections.abc import Mapping
import os
from pathlib import Path
import secrets
import shutil
import stat
import tempfile

from .cli_options import MAX_EXECUTION_TIMEOUT
from .engine import ReportOptions, RunOutcome, execute_run
from .models import (
    InsoCollectionOptions,
    InsoRunReport,
    InsoTestOptions,
    ValidationError,
)
from .native import validate_capture_headers
from .runner import InsoConfigurationError

_UTF8 = "utf-8"
_INCLUDE_RAW_ENV = "INCLUDE_RAW_OUTPUT"
_JUNIT_REPORT_ENV = "JUNIT_REPORT"
_JUNIT_OUTPUT_FILE_ENV = "JUNIT_OUTPUT_FILE"
_KEEP_FILE_ENV = "KEEP_FILE"
_COMMAND_COLLECTION = "collection"
_MAX_REPORT_JSON_BYTES = 64 * 1024 * 1024
_MAX_REPORT_FILE_BYTES = 128 * 1024 * 1024
_JSON_REPORT = "report.json"
_MARKDOWN_REPORT = "report.md"
_JUNIT_REPORT = "junit.xml"
_CTRF_REPORT = "ctrf.json"
_RAW_REPORT = "raw.txt"
_REPORT_FILES = (
    _JUNIT_REPORT,
    _CTRF_REPORT,
    _JSON_REPORT,
    _MARKDOWN_REPORT,
    _RAW_REPORT,
)
_EMPTY_REPORT_OUTPUTS: dict[str, str] = {
    "report-directory": "",
    "json-file": "",
    "junit-file": "",
    "ctrf-file": "",
    "raw-file": "",
    "total": "",
    "passed": "",
    "failed": "",
    "skipped": "",
    "requests": "",
    "run-error": "",
    "complete": "",
}


def _env_bool(env: Mapping[str, str], key: str, *, default: bool = False) -> bool:
    return env.get(key, "true" if default else "").lower() == "true"


def split_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def convenience_json(payload: str, *, requested: bool) -> tuple[str, bool]:
    if not requested:
        return "", False
    if len(payload.encode("utf-16-le")) > 64 * 1024:
        return "", True
    return payload, False


def write_outputs(path: Path, values: dict[str, str]) -> None:
    with path.open("a", encoding=_UTF8) as output:
        for key, value in values.items():
            delimiter = secrets.token_hex(32)
            while delimiter in value:
                delimiter = secrets.token_hex(32)
            output.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


_COMMON = {
    "IDENTIFIER": "identifier",
    "ENVIRONMENT": "environment",
    "REQUEST_TIMEOUT": "request_timeout",
    "EXECUTION_TIMEOUT": "execution_timeout",
    "INPUT_HTTPS_PROXY": "https_proxy",
    "INPUT_HTTP_PROXY": "http_proxy",
    "INPUT_NO_PROXY": "no_proxy",
}
_COLLECTION = {
    "REQUEST_NAME_PATTERN": "request_name_pattern",
    "GLOBALS": "globals",
    "DELAY_REQUEST": "delay_request",
    "ITERATION_COUNT": "iteration_count",
    "ITERATION_DATA": "iteration_data",
}
_BOOLEAN_INPUTS = (
    "BAIL",
    "DISABLE_CERT_VALIDATION",
    "VERBOSE",
    "PROGRESS",
    "ANNOTATIONS",
    _KEEP_FILE_ENV,
    _INCLUDE_RAW_ENV,
    _JUNIT_REPORT_ENV,
    "UPLOAD_ARTIFACT",
)


def _validate_inputs(env: dict[str, str]) -> None:
    command = env.get("COMMAND", _COMMAND_COLLECTION)
    if command not in {_COMMAND_COLLECTION, "test"}:
        raise ValueError("Invalid command. Must be collection or test.")
    output_format = env.get("OUTPUT_FORMAT", "").lower()
    if output_format not in {"", "json"}:
        raise ValueError("Invalid output format. Only json is supported.")
    for variable in _BOOLEAN_INPUTS:
        if env.get(variable, "").lower() not in {"", "true", "false"}:
            raise ValueError(
                f"{variable.lower().replace('_', '-')} must be true or false."
            )
    incompatible = (
        (*_COLLECTION, "ENV_VAR", "ITEM", "CAPTURE_RESPONSE_HEADERS")
        if command == "test"
        else ("TEST_NAME_PATTERN",)
    )
    unsupported = [variable for variable in incompatible if env.get(variable)]
    if command == _COMMAND_COLLECTION and _env_bool(env, _KEEP_FILE_ENV):
        unsupported.append(_KEEP_FILE_ENV)
    if unsupported:
        names = ", ".join(
            variable.lower().replace("_", "-") for variable in unsupported
        )
        supported = _COMMAND_COLLECTION if command == "test" else "test"
        raise ValueError(
            f"Unsupported inputs for command {command}: {names}. "
            f"These inputs are {supported}-only. Remove them or use command: {supported}."
        )


def _action_options(env: dict[str, str]) -> InsoCollectionOptions | InsoTestOptions:
    command = env.get("COMMAND", _COMMAND_COLLECTION)
    valued = {
        **_COMMON,
        **(
            _COLLECTION
            if command == _COMMAND_COLLECTION
            else {"TEST_NAME_PATTERN": "test_name_pattern"}
        ),
    }
    values: dict[str, object] = {
        field: env[variable] for variable, field in valued.items() if env.get(variable)
    }
    values.update(
        working_dir=env.get("WORKING_DIR", ""),
        data_folders=split_list(env.get("DATA_FOLDERS", "")),
        **{
            key.lower(): _env_bool(env, key)
            for key in ("BAIL", "DISABLE_CERT_VALIDATION", "VERBOSE")
        },
    )
    if command == _COMMAND_COLLECTION:
        pairs = [pair for pair in env.get("ENV_VAR", "").splitlines() if pair]
        if any("=" not in pair for pair in pairs):
            raise ValueError("Invalid env-var format. Expected KEY=VALUE.")
        values.update(
            env_var=pairs,
            item=split_list(env.get("ITEM", "")),
            capture_response_headers=validate_capture_headers(
                split_list(env.get("CAPTURE_RESPONSE_HEADERS", ""))
            ),
        )
        return InsoCollectionOptions.model_validate(values)
    values["keep_file"] = _env_bool(env, _KEEP_FILE_ENV)
    return InsoTestOptions.model_validate(values)


def _run_reports(
    env: dict[str, str],
    report_dir: Path,
    options: InsoCollectionOptions | InsoTestOptions,
) -> RunOutcome:
    raw = _env_bool(env, _INCLUDE_RAW_ENV)
    reporting = ReportOptions(
        workflow_url=env.get("WORKFLOW_URL"),
        include_raw_output=raw,
        json_output=str(report_dir / _JSON_REPORT),
        markdown_output=str(report_dir / _MARKDOWN_REPORT),
        junit_output=str(report_dir / _JUNIT_REPORT)
        if _env_bool(env, _JUNIT_REPORT_ENV, default=True)
        else None,
        ctrf_output=str(report_dir / _CTRF_REPORT),
        raw_output_file=str(report_dir / _RAW_REPORT) if raw else None,
        redact_value=env.get("REDACT_VALUES", "").splitlines(),
        progress=_env_bool(env, "PROGRESS"),
        annotations=_env_bool(env, "ANNOTATIONS"),
    )
    try:
        return execute_run(
            options,
            reporting,
            verified_version=env.get("INSOMNIA_RUN_INSO_VERSION"),
            emit_markdown=False,
            trusted_workflow_url=True,
            environ=env,
        )
    except InsoConfigurationError as error:
        print(f"::error::{error}")
        return RunOutcome(2, markdown_reusable=False)


def _artifact_options_valid(env: dict[str, str]) -> bool:
    if _env_bool(env, "UPLOAD_ARTIFACT"):
        from .publication import artifact_upload_supported

        if not artifact_upload_supported(env.get("GITHUB_SERVER_URL", "")):
            print(
                "::error::Built-in artifact uploads support GitHub.com and GitHub Enterprise Cloud only. Use report files with a GHES uploader."
            )
            return False
        retention = env.get("ARTIFACT_RETENTION_DAYS", "14")
        if (
            not retention.isascii()
            or not retention.isdigit()
            or not 1 <= int(retention) <= 400
        ):
            print(
                "::error::artifact-retention-days must be between 1 and 400 within repository policy."
            )
            return False
    return True


def _read_raw_markdown(markdown_file: Path) -> str:
    try:
        return _read_regular_bytes(
            markdown_file, max_bytes=_MAX_REPORT_FILE_BYTES
        ).decode(_UTF8)
    except FileNotFoundError:
        return ""


def _required_report_files(
    env: dict[str, str], report_dir: Path, markdown_file: Path
) -> list[Path]:
    required_files = [markdown_file, report_dir / _CTRF_REPORT]
    if _env_bool(env, _JUNIT_REPORT_ENV, default=True):
        required_files.append(report_dir / _JUNIT_REPORT)
    if _env_bool(env, _INCLUDE_RAW_ENV):
        required_files.append(report_dir / _RAW_REPORT)
    return required_files


def _read_regular_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        file_stat = os.fstat(stream.fileno())
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("Report file must be a regular file.")
        if max_bytes is None:
            return stream.read()
        if file_stat.st_size > max_bytes:
            raise ValueError("Report file exceeds maximum size.")
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Report file exceeds maximum size.")
        return data


def _outcome_matches_disk(
    outcome: RunOutcome | None, raw_bytes: bytes, *, include_raw: bool
) -> bool:
    if len(raw_bytes) > _MAX_REPORT_JSON_BYTES:
        return False
    if outcome is None or outcome.report is None or not outcome.json_payload:
        return False
    if not include_raw and outcome.report.raw_output is not None:
        return False
    try:
        return raw_bytes == outcome.json_payload.encode(_UTF8)
    except UnicodeEncodeError:
        return False


def _read_action_report(
    env: dict[str, str],
    report_dir: Path,
    code: int,
    *,
    outcome: RunOutcome | None = None,
) -> tuple[InsoRunReport | None, str, str, int]:
    report = None
    payload = ""
    json_file, markdown_file = report_dir / _JSON_REPORT, report_dir / _MARKDOWN_REPORT
    include_raw = _env_bool(env, _INCLUDE_RAW_ENV)
    if json_file.is_file():
        try:
            raw_bytes = _read_regular_bytes(json_file, max_bytes=_MAX_REPORT_FILE_BYTES)
            if outcome is not None and _outcome_matches_disk(
                outcome, raw_bytes, include_raw=include_raw
            ):
                report = outcome.report
                payload = outcome.json_payload
            else:
                payload = raw_bytes.decode(_UTF8)
                del raw_bytes
                report = InsoRunReport.model_validate_json(payload)
        except (ValueError, OSError):
            code = 2
    else:
        code = max(code, 2)
    try:
        markdown = _read_raw_markdown(markdown_file)
    except (OSError, ValueError):
        markdown = ""
        code = 2
    if any(
        not path.is_file()
        for path in _required_report_files(env, report_dir, markdown_file)
    ):
        code = max(code, 2)
    if report is not None and code in {0, 1} and report.exit_code != code:
        code = 2
    if report is None:
        markdown = ""
    return report, payload, markdown, code


def _copy_junit_report(
    env: dict[str, str], report_dir: Path, report: InsoRunReport | None, code: int
) -> tuple[Path, int]:
    junit = report_dir / _JUNIT_REPORT
    if (
        _env_bool(env, _JUNIT_REPORT_ENV, default=True)
        and junit.is_file()
        and report
        and env.get(_JUNIT_OUTPUT_FILE_ENV)
    ):
        from .report_files import write_report_file

        try:
            junit_text = _read_regular_bytes(
                junit, max_bytes=_MAX_REPORT_FILE_BYTES
            ).decode(_UTF8)
            junit = write_report_file(
                env[_JUNIT_OUTPUT_FILE_ENV],
                junit_text,
                environ=env,
                other_paths=[report_dir / name for name in _REPORT_FILES],
            )
        except (OSError, ValueError):
            print(
                "::error::Unable to copy the JUnit report to the requested destination."
            )
            code = 2
    return junit, code


def _report_outputs(
    env: dict[str, str],
    report_dir: Path,
    report: InsoRunReport | None,
    junit: Path,
) -> dict[str, str]:
    outputs = dict(_EMPTY_REPORT_OUTPUTS)
    if not report:
        return outputs
    outputs.update(
        {
            "report-directory": str(report_dir),
            "json-file": str(report_dir / _JSON_REPORT),
            "total": str(report.total_tests),
            "passed": str(report.passed_count),
            "failed": str(report.failed_count),
            "skipped": str(report.skipped_count),
            "requests": str(report.request_count)
            if report.request_count is not None
            else "",
            "run-error": str(bool(report.run_error)).lower(),
            "complete": str(report.complete).lower(),
        }
    )
    if _env_bool(env, _JUNIT_REPORT_ENV, default=True) and junit.is_file():
        outputs["junit-file"] = str(junit)
    if (report_dir / _CTRF_REPORT).is_file():
        outputs["ctrf-file"] = str(report_dir / _CTRF_REPORT)
    if (report_dir / _RAW_REPORT).is_file():
        outputs["raw-file"] = str(report_dir / _RAW_REPORT)
    return outputs


def _write_job_summary(
    env: dict[str, str],
    report: InsoRunReport | None,
    *,
    rendered_markdown: str | None = None,
) -> None:
    summary_path = Path(env["GITHUB_STEP_SUMMARY"])
    remaining = max(
        0, 1024 * 1024 - (summary_path.stat().st_size if summary_path.exists() else 0)
    )
    if not remaining:
        return
    if (
        report is not None
        and rendered_markdown is not None
        and len(rendered_markdown.encode(_UTF8)) <= remaining
    ):
        summary_markdown = rendered_markdown
    elif report is not None:
        from .reporter import Reporter

        summary_markdown = Reporter().generate_markdown(
            report,
            workflow_url=env.get("WORKFLOW_URL"),
            include_raw_output=_env_bool(env, _INCLUDE_RAW_ENV),
            max_bytes=remaining,
        )
    else:
        summary_markdown = ""
    with summary_path.open("a", encoding=_UTF8, newline="") as summary:
        summary.write(summary_markdown)


def _configuration_diagnostics(error: ValidationError) -> str:
    requirements = {
        "request_timeout": "an integer in milliseconds (minimum 0)",
        "execution_timeout": (
            f"an integer in seconds (minimum 1, maximum {MAX_EXECUTION_TIMEOUT})"
        ),
        "delay_request": "an integer in milliseconds (minimum 0)",
        "iteration_count": "an integer in iterations (minimum 1)",
    }
    fields = {issue["loc"][0] for issue in error.errors(include_input=False)}
    messages = []
    for field in sorted(fields):
        if field in requirements:
            messages.append(
                f"::error::{field.replace('_', '-')} must be {requirements[field]}."
            )
        else:
            messages.append(
                "::error::Invalid Inso configuration. Check command options."
            )
    return "\n".join(messages)


def _emit_workflow_masks(env: dict[str, str]) -> None:
    if not _env_bool(env, "GITHUB_ACTIONS"):
        return
    from .privacy import PROXY_ENV_VARS, Redactor, mask_commands, proxy_credentials

    secrets_to_mask = Redactor(
        values=[
            *env.get("REDACT_VALUES", "").splitlines(),
            *proxy_credentials(env.get(name) for name in PROXY_ENV_VARS),
        ],
        env_vars=env.get("ENV_VAR", "").splitlines(),
    ).values
    for command in mask_commands(secrets_to_mask):
        print(command, flush=True)


def _unpack_run_result(run_result: RunOutcome | int) -> tuple[int, bool]:
    if isinstance(run_result, int):
        return run_result, False
    return run_result.exit_code, run_result.markdown_reusable


def run_action(env: dict[str, str]) -> int:
    _emit_workflow_masks(env)
    try:
        _validate_inputs(env)
        if not env.get("RUNNER_TEMP"):
            raise ValueError("RUNNER_TEMP is required.")
    except ValueError as error:
        print(f"::error::{error}")
        return 2
    if not _artifact_options_valid(env):
        return 2
    try:
        options = _action_options(env)
    except ValidationError as error:
        print(_configuration_diagnostics(error))
        return 2
    except ValueError:
        print("::error::Invalid Inso configuration. Check command options.")
        return 2
    for required_path in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        if not env.get(required_path):
            print(f"::error::{required_path} is required.")
            return 2
    report_dir = Path(
        tempfile.mkdtemp(prefix="insomnia-run-reports.", dir=env["RUNNER_TEMP"])
    )
    try:
        if env.get(_JUNIT_OUTPUT_FILE_ENV) and _env_bool(
            env, _JUNIT_REPORT_ENV, default=True
        ):
            from .report_files import validate_destination

            validate_destination(
                env[_JUNIT_OUTPUT_FILE_ENV],
                environ=env,
                other_paths=[report_dir / name for name in _REPORT_FILES],
            )
    except ValueError as error:
        shutil.rmtree(report_dir)
        print(f"::error::{error}")
        return 2
    raw_outcome = _run_reports(env, report_dir, options)
    code, markdown_reusable = _unpack_run_result(raw_outcome)
    report, payload, markdown, code = _read_action_report(
        env,
        report_dir,
        code,
        outcome=raw_outcome if isinstance(raw_outcome, RunOutcome) else None,
    )
    json_value, omitted = convenience_json(
        payload if report else "",
        requested=env.get("OUTPUT_FORMAT", "").lower() == "json",
    )
    junit, code = _copy_junit_report(env, report_dir, report, code)
    outputs = {
        "exit-code": str(code),
        "markdown": markdown,
        "json-output": json_value,
        "json-output-omitted": str(omitted).lower(),
        **_report_outputs(env, report_dir, report, junit),
    }
    write_outputs(Path(env["GITHUB_OUTPUT"]), outputs)
    _write_job_summary(
        env,
        report,
        rendered_markdown=markdown if markdown_reusable and markdown else None,
    )
    return 0


def main() -> None:
    try:
        raise SystemExit(run_action(dict(os.environ)))
    except (OSError, ValueError):
        print(
            "::error::Unable to execute or publish report files. Check runner paths and permissions."
        )
        raise SystemExit(2)


if __name__ == "__main__":
    main()
