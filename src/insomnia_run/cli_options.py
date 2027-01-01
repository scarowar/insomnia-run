"""CLI option declarations shared by the two execution commands."""

import argparse
from collections.abc import Callable, Mapping
import re
from typing import Any, NamedTuple

_ASCII_INT_RE = re.compile(r"\A[+-]?\d+\Z", re.ASCII)
MAX_EXECUTION_TIMEOUT = 31_536_000


def _bounded_int(minimum: int, maximum: int | None = None) -> Callable[[str], int]:
    err_msg = (
        f"must be an integer between {minimum} and {maximum}"
        if maximum is not None
        else f"must be an integer >= {minimum}"
    )

    def _parse(value: str) -> int:
        if _ASCII_INT_RE.fullmatch(value) is None:
            raise argparse.ArgumentTypeError(err_msg)
        try:
            parsed = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(err_msg) from None
        if parsed < minimum or (maximum is not None and parsed > maximum):
            raise argparse.ArgumentTypeError(err_msg)
        return parsed

    return _parse


class _Option(NamedTuple):
    flags: str
    help: str
    default: Any = None
    minimum: int | None = None
    maximum: int | None = None
    multiple: bool = False
    required: bool = False


_OPTIONS: dict[str, _Option] = {
    "working_dir": _Option(
        "--working-dir -w",
        "Path to an Insomnia export, legacy Git Sync repository root, or app-data directory",
        required=True,
    ),
    "identifier": _Option("--identifier -i", "Collection name or workspace ID"),
    "environment": _Option("--env -e", "Environment name to use"),
    "request_name_pattern": _Option(
        "--request-name-pattern", "Regex to filter requests"
    ),
    "item": _Option(
        "--item", "Request or folder IDs to run (repeatable)", multiple=True
    ),
    "globals": _Option("--globals -g", "Global environment file, ID, or name"),
    "delay_request": _Option(
        "--delay-request", "Delay between requests (ms)", minimum=0
    ),
    "request_timeout": _Option("--request-timeout", "Request timeout (ms)", minimum=0),
    "iteration_count": _Option(
        "--iteration-count -n", "Number of iterations", minimum=1
    ),
    "iteration_data": _Option(
        "--iteration-data -d", "CSV/JSON iteration data path or HTTP(S) URL"
    ),
    "env_var": _Option(
        "--env-var",
        "Override env vars (KEY=VALUE, repeatable; Inso URL decoding)",
        multiple=True,
    ),
    "bail": _Option("--bail -b", "Stop on first failure", default=False),
    "disable_cert_validation": _Option(
        "--disable-cert-validation -k", "Disable SSL verification", default=False
    ),
    "https_proxy": _Option("--https-proxy", "HTTPS proxy URL"),
    "http_proxy": _Option("--http-proxy", "HTTP proxy URL"),
    "no_proxy": _Option("--no-proxy", "Hosts to bypass proxy"),
    "data_folders": _Option(
        "--data-folders -f", "Folders Insomnia can access (repeatable)", multiple=True
    ),
    "verbose": _Option("--verbose", "Show additional logs", default=False),
    "execution_timeout": _Option(
        "--execution-timeout",
        "Execution timeout for the entire process (seconds)",
        default=300,
        minimum=1,
        maximum=MAX_EXECUTION_TIMEOUT,
    ),
    "workflow_url": _Option("--workflow-url", "GitHub workflow URL for report links"),
    "output_format": _Option(
        "--output-format", "The format to use for the report output (e.g., 'json')."
    ),
    "include_raw_output": _Option(
        "--include-raw-output",
        "Include raw Inso output in Markdown and JSON reports.",
        default=False,
    ),
    "junit_output": _Option("--junit-output", "Write a JUnit XML report to this path."),
    "ctrf_output": _Option("--ctrf-output", "Write a CTRF JSON report to this path."),
    "json_output": _Option(
        "--json-output", "Write a normalized JSON report to this path."
    ),
    "markdown_output": _Option(
        "--markdown-output", "Write a Markdown report to this path."
    ),
    "raw_output_file": _Option(
        "--raw-output-file", "Write redacted raw Inso output to this path."
    ),
    "redact_value": _Option(
        "--redact-value", "Additional value to redact (repeatable).", multiple=True
    ),
    "capture_response_headers": _Option(
        "--capture-response-headers", "Comma-separated response header names to retain."
    ),
    "progress": _Option(
        "--progress",
        "Show execution stages and elapsed-time heartbeats.",
        default=False,
    ),
    "annotations": _Option(
        "--annotations", "Emit bounded GitHub failure annotations.", default=False
    ),
    "test_name_pattern": _Option(
        "--test-name-pattern -t",
        "Literal substring to filter test titles (Inso 13.3.1)",
    ),
    "keep_file": _Option("--keep-file", "Keep generated test file", default=False),
}

COLLECTION_OPTIONS: tuple[str, ...] = (
    "working_dir",
    "identifier",
    "environment",
    "request_name_pattern",
    "item",
    "globals",
    "delay_request",
    "request_timeout",
    "iteration_count",
    "iteration_data",
    "env_var",
    "bail",
    "disable_cert_validation",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "data_folders",
    "verbose",
    "execution_timeout",
    "workflow_url",
    "output_format",
    "include_raw_output",
    "junit_output",
    "ctrf_output",
    "json_output",
    "markdown_output",
    "raw_output_file",
    "redact_value",
    "capture_response_headers",
    "progress",
    "annotations",
)

TEST_OPTIONS: tuple[str, ...] = (
    "working_dir",
    "identifier",
    "environment",
    "test_name_pattern",
    "bail",
    "keep_file",
    "request_timeout",
    "disable_cert_validation",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "data_folders",
    "verbose",
    "execution_timeout",
    "workflow_url",
    "output_format",
    "include_raw_output",
    "junit_output",
    "ctrf_output",
    "json_output",
    "markdown_output",
    "raw_output_file",
    "redact_value",
    "progress",
    "annotations",
)

TEST_HELP_OVERRIDES: dict[str, str] = {
    "identifier": "Test suite or API spec ID",
    "data_folders": "Folders Insomnia can access",
}


def value_option_flags(option_names: tuple[str, ...]) -> frozenset[str]:
    result: set[str] = set()
    for name in option_names:
        opt = _OPTIONS[name]
        if not isinstance(opt.default, bool):
            result.update(opt.flags.split())
    return frozenset(result)


def add_run_options(
    parser: argparse.ArgumentParser,
    option_names: tuple[str, ...],
    help_overrides: Mapping[str, str] | None = None,
) -> None:
    overrides = help_overrides or {}
    for name in option_names:
        opt = _OPTIONS[name]
        flags = opt.flags.split()
        help_text = overrides.get(name, opt.help)
        if opt.default is not None and not isinstance(opt.default, bool):
            help_text = f"{help_text} (default: {opt.default})"
        if isinstance(opt.default, bool):
            parser.add_argument(
                *flags,
                dest=name,
                action="store_true",
                default=False,
                help=help_text,
            )
        elif opt.multiple:
            parser.add_argument(
                *flags,
                dest=name,
                action="append",
                default=None,
                help=help_text,
            )
        elif opt.minimum is not None:
            parser.add_argument(
                *flags,
                dest=name,
                type=_bounded_int(opt.minimum, opt.maximum),
                default=opt.default,
                required=opt.required,
                help=help_text,
            )
        else:
            parser.add_argument(
                *flags,
                dest=name,
                type=str,
                default=opt.default,
                required=opt.required,
                help=help_text,
            )
