"""Thin standard-library CLI shell with secret-safe argument error output."""

import argparse
from collections.abc import Sequence
import sys
from typing import Any, NoReturn

from .cli_options import (
    COLLECTION_OPTIONS,
    TEST_HELP_OVERRIDES,
    TEST_OPTIONS,
    add_run_options,
)

_REPORT_OPTION_NAMES = (
    "workflow_url",
    "output_format",
    "include_raw_output",
    "junit_output",
    "json_output",
    "markdown_output",
    "raw_output_file",
    "redact_value",
    "progress",
    "annotations",
)


def _get_version() -> str:
    import importlib.metadata

    try:
        return importlib.metadata.version("insomnia-run")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _sanitize_argparse_error(message: str) -> str:
    if message.startswith("unrecognized arguments:"):
        return "unrecognized arguments."
    if "invalid choice:" in message:
        prefix, _, remainder = message.partition("invalid choice:")
        if " (choose from " in remainder:
            _, allowed = remainder.rsplit(" (choose from ", 1)
            return f"{prefix}invalid choice (choose from {allowed}"
        return f"{prefix}invalid choice."
    if "ignored explicit argument" in message:
        prefix, _, _ = message.partition("ignored explicit argument")
        return f"{prefix}ignored explicit argument."
    if " value: " in message and "invalid " in message:
        head, _, _ = message.partition("invalid ")
        return f"{head}invalid value."
    return message


class _SafeArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs["allow_abbrev"] = False
        kwargs["fromfile_prefix_chars"] = None
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        sanitized = _sanitize_argparse_error(message)
        sys.stderr.write(f"{self.prog}: error: {sanitized}\n")
        sys.stderr.flush()
        self.exit(2)


def _build_parser() -> _SafeArgumentParser:
    parser = _SafeArgumentParser(
        prog="insomnia-run",
        description="CLI runner for Insomnia API tests and collections.",
    )
    parser.add_argument(
        "--version",
        "-v",
        action="store_true",
        default=False,
        help="Show the insomnia-run version and exit.",
    )
    subparsers = parser.add_subparsers(
        dest="command",
        parser_class=_SafeArgumentParser,
    )
    collection_parser = subparsers.add_parser(
        "run-collection",
        help="Run Insomnia collections and generate a markdown report.",
        description="Run Insomnia collections and generate a markdown report.",
    )
    add_run_options(collection_parser, COLLECTION_OPTIONS)
    test_parser = subparsers.add_parser(
        "run-test",
        help="Run Insomnia unit tests and generate a markdown report.",
        description="Run Insomnia unit tests and generate a markdown report.",
    )
    add_run_options(test_parser, TEST_OPTIONS, TEST_HELP_OVERRIDES)
    return parser


def _execute_command(parsed: argparse.Namespace) -> int:
    from .engine import ReportOptions, execute_run
    from .models import InsoCollectionOptions, InsoTestOptions
    from .native import validate_capture_headers
    from .runner import InsoConfigurationError

    arguments = vars(parsed).copy()
    command = arguments.pop("command")
    arguments.pop("version", None)
    reporting = ReportOptions(
        **{name: arguments.pop(name) for name in _REPORT_OPTION_NAMES}
    )
    if command == "run-collection":
        for pair in arguments.get("env_var") or []:
            if "=" not in pair:
                raise InsoConfigurationError(
                    "Invalid env-var format. Expected KEY=VALUE."
                )
        raw_headers = arguments.pop("capture_response_headers")
        try:
            arguments["capture_response_headers"] = validate_capture_headers(
                raw_headers.split(",") if raw_headers and raw_headers.strip() else []
            )
        except ValueError:
            raise InsoConfigurationError(
                "Response header names must be explicit and non-credential-bearing."
            ) from None
        options: InsoCollectionOptions | InsoTestOptions = InsoCollectionOptions(
            **arguments
        )
    else:
        options = InsoTestOptions(**arguments)
    return execute_run(options, reporting).exit_code


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        parsed = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    if parsed.version:
        sys.stdout.write(f"insomnia-run {_get_version()}\n")
        sys.stdout.flush()
        return 0
    if not parsed.command:
        return 0
    from .runner import InsoConfigurationError

    try:
        return _execute_command(parsed)
    except InsoConfigurationError as error:
        sys.stderr.write(f"Error: {error}\n")
        sys.stderr.flush()
        return 2


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(run_cli(argv))


if __name__ == "__main__":
    main()
