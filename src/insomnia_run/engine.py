"""Core execution, redaction, rendering, and report-writing pipeline."""

import os
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Optional

from .models import InsoCollectionOptions, InsoRunReport, InsoStatus, InsoTestOptions
from .privacy import (
    PROXY_ENV_VARS,
    Redactor,
    failure_annotations,
    proxy_credentials,
)
from .report_files import validate_destination, write_report_file
from .reporter import Reporter, _DEFAULT_GENERATE_MARKDOWN
from .runner import InsoConfigurationError, InsoRunner

SUPPORTED_OUTPUT_FORMATS = frozenset({"json"})
_PROGRESS_INTERVAL_SECONDS = 15
_MSG_UNABLE_TO_EXECUTE = (
    "Unable to execute Inso CLI. Check installation and executable permissions."
)
_MSG_LEGACY_VERBOSE = "Legacy run-test does not support --verbose because script logs can spoof TAP results."
_MSG_INVALID_CONFIG = "Invalid Inso configuration. Check command options."
_KEY_RAW_OUTPUT = "raw_output"
_REPLACE_ERRORS = "replace"
_UTF8 = "utf-8"


class InsoStartupError(RuntimeError):
    """Inso binary could not be executed."""


@dataclass
class ReportOptions:
    workflow_url: str | None = None
    output_format: str | None = None
    include_raw_output: bool = False
    junit_output: str | None = None
    ctrf_output: str | None = None
    json_output: str | None = None
    markdown_output: str | None = None
    raw_output_file: str | None = None
    redact_value: list[str] | None = None
    progress: bool = False
    annotations: bool = False

    @property
    def destinations(self) -> dict[str, str | None]:
        return {
            "JUnit": self.junit_output,
            "CTRF": self.ctrf_output,
            "JSON": self.json_output,
            "Markdown": self.markdown_output,
            "raw": self.raw_output_file,
        }


@dataclass(frozen=True, slots=True)
class RunOutcome:
    exit_code: int
    markdown_reusable: bool
    report: InsoRunReport | None = None
    json_payload: str = ""


def _echo(message: str, *, err: bool = False, nl: bool = True) -> None:
    stream = sys.stderr if err else sys.stdout
    output = f"{message}\n" if nl else message
    try:
        stream.write(output)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        safe_output = output.encode(encoding, errors=_REPLACE_ERRORS).decode(
            encoding, errors=_REPLACE_ERRORS
        )
        stream.write(safe_output)
    stream.flush()


def _write_destination_error(name: str) -> str:
    return f"Unable to write {name} report. Check destination paths and permissions."


def validate_output_format(output_format: Optional[str]) -> None:
    if not output_format:
        return
    if output_format.lower() not in SUPPORTED_OUTPUT_FORMATS:
        raise InsoConfigurationError(
            f"Unsupported output format: '{output_format}'. Currently supported: json"
        )


def emit_machine_readable_output(
    report: Any,
    output_format: Optional[str],
    *,
    include_raw_output: bool = False,
    json_report: str | None = None,
) -> None:
    """Emit JSON to stderr, leaving stdout for Markdown."""
    if not output_format:
        return
    validate_output_format(output_format)
    if output_format.lower() == "json":
        if json_report is not None:
            payload = json_report
        else:
            exclude = None if include_raw_output else {_KEY_RAW_OUTPUT}
            payload = report.model_dump_json(indent=2, exclude=exclude)
        _echo(payload, err=True)


def validate_report_destinations(
    destinations: Mapping[str, Optional[str]],
    *,
    environ: Mapping[str, str] | None = None,
) -> None:
    for name, path in destinations.items():
        if path is None:
            continue
        others = [
            other
            for other_name, other in destinations.items()
            if other_name != name and other is not None
        ]
        try:
            validate_destination(path, environ=environ, other_paths=others)
        except (OSError, ValueError):
            raise InsoConfigurationError(_write_destination_error(name)) from None


def report_redactor(
    values: Optional[list[str]],
    *,
    env_vars: list[str] | Mapping[str, str] | None = None,
    proxies: tuple[Optional[str], ...] = (),
    environ: Mapping[str, str] | None = None,
) -> Redactor:
    environment = os.environ if environ is None else environ
    secrets = list(values or [])
    proxies += tuple(
        environment.get(name)
        for name in PROXY_ENV_VARS
        if not name.startswith("INPUT_")
    )
    secrets.extend(proxy_credentials(proxies))
    return Redactor(values=secrets, env_vars=env_vars)


def _safe_echo(message: str, *, err: bool) -> None:
    try:
        _echo(message, err=err)
    except (OSError, ValueError):
        return


@contextmanager
def _execution_progress(enabled: bool, *, err: bool) -> Iterator[None]:
    if not enabled:
        yield
        return
    started = time.monotonic()
    stopped = threading.Event()

    def heartbeat() -> None:
        while not stopped.wait(_PROGRESS_INTERVAL_SECONDS):
            _safe_echo(
                f"Inso is running ({int(time.monotonic() - started)}s elapsed).",
                err=err,
            )

    _safe_echo("Starting Inso execution.", err=err)
    worker = threading.Thread(target=heartbeat, name="insomnia-progress", daemon=True)
    worker.start()
    completed = False
    try:
        yield
        completed = True
    finally:
        stopped.set()
        worker.join()
        outcome = "finished" if completed else "failed"
        _safe_echo(
            f"Inso execution {outcome} ({int(time.monotonic() - started)}s elapsed).",
            err=err,
        )


def execute_report(
    operation: Callable[[], InsoRunReport], *, progress: bool, json_stderr: bool
) -> InsoRunReport:
    try:
        with _execution_progress(progress, err=not json_stderr):
            return operation()
    except OSError:
        _echo(_MSG_UNABLE_TO_EXECUTE, err=True)
        raise InsoStartupError("Unable to execute Inso CLI.") from None
    except InsoConfigurationError:
        raise
    except ValueError:
        raise InsoConfigurationError(_MSG_INVALID_CONFIG) from None


def _render_markdown_safely(
    reporter: Reporter,
    report: InsoRunReport,
    *,
    workflow_url: Optional[str],
    include_raw_output: bool,
) -> tuple[str, bool, bool]:
    try:
        if (
            "generate_markdown" not in reporter.__dict__
            and type(reporter).generate_markdown is _DEFAULT_GENERATE_MARKDOWN
        ):
            rendered = reporter._render_markdown(
                report,
                workflow_url=workflow_url,
                include_raw_output=include_raw_output,
            )
            return rendered.text, rendered.truncated, False
        markdown = reporter.generate_markdown(
            report,
            workflow_url=workflow_url,
            include_raw_output=include_raw_output,
        )
        return markdown, True, False
    except (OSError, ValueError):
        return "Unable to generate Markdown report.", True, True


def _write_report_files(
    destinations: Mapping[str, Optional[str]],
    serializers: Mapping[str, Callable[[], str]],
    *,
    json_stderr: bool,
    environ: Mapping[str, str] | None = None,
) -> bool:
    write_failed = False
    for name, path in destinations.items():
        if path is None:
            continue
        try:
            write_report_file(
                path,
                serializers[name](),
                environ=environ,
                other_paths=[
                    other
                    for other_name, other in destinations.items()
                    if other_name != name and other is not None
                ],
            )
        except (OSError, ValueError):
            _echo(_write_destination_error(name), err=not json_stderr)
            write_failed = True
    return write_failed


def emit_annotations(
    report: InsoRunReport, *, err: bool, leading_newline: bool = False
) -> None:
    messages = [report.run_error.message] if report.run_error else []
    contexts: dict[int, str] = {}
    for execution in report.executions:
        label = execution.name
        if execution.iteration is not None:
            label += f" / Iteration {execution.iteration + 1}"
        contexts.setdefault(execution.id, label)
    for result in report.results:
        if result.status != InsoStatus.FAIL:
            continue
        message = (
            f"{result.description}: {result.message}"
            if result.message
            else result.description
        )
        if result.execution_id in contexts:
            message = f"{contexts[result.execution_id]}: {message}"
        messages.append(message)
    commands = failure_annotations(messages)
    if leading_newline and commands:
        _echo("", err=err)
    for command in commands:
        _echo(command, err=err)


_DEFAULT_REDACT_REPORT = Redactor.redact_report
_RAW_OUTPUT_LIMIT_BYTES = 1024 * 1024


def _truncate_utf8_tail(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    safe = text.translate(_SURROGATE_MAP) if not text.isascii() else text
    encoded = safe.encode(_UTF8, errors=_REPLACE_ERRORS)
    if len(encoded) <= limit:
        return safe
    return encoded[-limit:].decode(_UTF8, errors="ignore")


_SURROGATE_MAP = dict.fromkeys(range(0xD800, 0xE000), 0xFFFD)


def _redact_report(
    report: InsoRunReport, redactor: Redactor, *, in_place: bool
) -> InsoRunReport:
    use_in_place = (
        in_place
        and getattr(redactor.redact_report, "__func__", None) is _DEFAULT_REDACT_REPORT
    )
    redacted = (
        redactor.redact_report(report, in_place=True)
        if use_in_place
        else redactor.redact_report(report)
    )
    if redacted.raw_output:
        truncated = _truncate_utf8_tail(redacted.raw_output, _RAW_OUTPUT_LIMIT_BYTES)
        if truncated != redacted.raw_output:
            if not use_in_place and redacted is report:
                redacted = redacted.model_copy(update={_KEY_RAW_OUTPUT: truncated})
            else:
                redacted.raw_output = truncated
    return redacted


def _json_cache(
    report: InsoRunReport, *, include_raw_output: bool
) -> tuple[Callable[[], str], list[str]]:
    holder: list[str] = []
    exclude = None if include_raw_output else {_KEY_RAW_OUTPUT}

    def _serialize() -> str:
        if not holder:
            holder.append(report.model_dump_json(indent=2, exclude=exclude))
        return holder[0]

    return _serialize, holder


def _needs_annotation_newline(
    *,
    emit_markdown: bool,
    json_stderr: bool,
    markdown: str,
    files_failed: bool,
) -> bool:
    return (
        emit_markdown
        and json_stderr
        and bool(markdown)
        and not files_failed
        and not markdown.endswith("\n")
    )


def finalize_report_result(
    report: InsoRunReport,
    *,
    workflow_url: Optional[str],
    include_raw_output: bool,
    output_format: Optional[str],
    destinations: Mapping[str, Optional[str]],
    redactor: Redactor,
    annotations: bool,
    emit_markdown: bool = True,
    trusted_workflow_url: bool = False,
    environ: Mapping[str, str] | None = None,
    in_place_redaction: bool = False,
    start_time_ms: int | None = None,
    stop_time_ms: int | None = None,
) -> RunOutcome:
    reporter = Reporter()
    report = report.model_copy(update={"run_error": report.evidence_error})
    if not include_raw_output and not destinations.get("raw"):
        report = report.model_copy(update={_KEY_RAW_OUTPUT: None})
    report = _redact_report(report, redactor, in_place=in_place_redaction)
    serialized_json, json_holder = _json_cache(
        report, include_raw_output=include_raw_output
    )
    if output_format:
        precomputed = serialized_json() if output_format.lower() == "json" else None
        emit_machine_readable_output(
            report,
            output_format,
            include_raw_output=include_raw_output,
            json_report=precomputed,
        )
    if workflow_url and not trusted_workflow_url:
        workflow_url = redactor.redact(workflow_url)
    markdown, truncated, write_failed = _render_markdown_safely(
        reporter,
        report,
        workflow_url=workflow_url,
        include_raw_output=include_raw_output,
    )
    if emit_markdown:
        _echo(markdown, nl=False)
    serializers: dict[str, Callable[[], str]] = {
        "JUnit": lambda: reporter.generate_junit(report),
        "CTRF": lambda: reporter.generate_ctrf(
            report, start_time_ms=start_time_ms, stop_time_ms=stop_time_ms
        ),
        "JSON": lambda: serialized_json() + "\n",
        "Markdown": lambda: markdown,
        "raw": lambda: report.raw_output or "",
    }
    json_stderr = bool(output_format)
    files_failed = _write_report_files(
        destinations, serializers, json_stderr=json_stderr, environ=environ
    )
    if annotations:
        emit_annotations(
            report,
            err=not json_stderr,
            leading_newline=_needs_annotation_newline(
                emit_markdown=emit_markdown,
                json_stderr=json_stderr,
                markdown=markdown,
                files_failed=files_failed,
            ),
        )
    exit_code = 2 if (write_failed or files_failed) else report.exit_code
    return RunOutcome(
        exit_code=exit_code,
        markdown_reusable=not write_failed and not files_failed and not truncated,
        report=report,
        json_payload=(json_holder[0] + "\n") if json_holder else "",
    )


def execute_run(
    options: InsoCollectionOptions | InsoTestOptions,
    reporting: ReportOptions,
    *,
    verified_version: str | None = None,
    emit_markdown: bool = True,
    trusted_workflow_url: bool = False,
    environ: Mapping[str, str] | None = None,
) -> RunOutcome:
    validate_output_format(reporting.output_format)
    validate_report_destinations(reporting.destinations, environ=environ)
    if isinstance(options, InsoTestOptions) and options.verbose:
        raise InsoConfigurationError(_MSG_LEGACY_VERBOSE)
    redactor = report_redactor(
        reporting.redact_value,
        env_vars=options.env_var
        if isinstance(options, InsoCollectionOptions)
        else None,
        proxies=(options.http_proxy, options.https_proxy),
        environ=environ,
    )
    capture_raw = reporting.include_raw_output or bool(reporting.raw_output_file)
    runner = InsoRunner(
        verified_version=verified_version,
        redactor=redactor,
        capture_raw=capture_raw,
        environ=environ,
    )
    started_ms = time.time_ns() // 1_000_000
    try:
        report = execute_report(
            lambda: (
                runner.run_collection(options)
                if isinstance(options, InsoCollectionOptions)
                else runner.run_test(options)
            ),
            progress=reporting.progress,
            json_stderr=bool(reporting.output_format),
        )
    except InsoStartupError:
        return RunOutcome(exit_code=2, markdown_reusable=False)
    stopped_ms = time.time_ns() // 1_000_000
    owns_report = runner.consume_fresh_report(report)
    return finalize_report_result(
        report,
        workflow_url=reporting.workflow_url,
        include_raw_output=reporting.include_raw_output,
        output_format=reporting.output_format,
        destinations=reporting.destinations,
        redactor=redactor,
        annotations=reporting.annotations,
        emit_markdown=emit_markdown,
        trusted_workflow_url=trusted_workflow_url,
        environ=environ,
        in_place_redaction=owns_report,
        start_time_ms=started_ms,
        stop_time_ms=stopped_ms,
    )
