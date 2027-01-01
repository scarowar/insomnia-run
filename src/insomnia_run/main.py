"""Thin standard-library CLI shell with secret-safe argument error output."""

import argparse
from collections.abc import Sequence
import re
import sys
from typing import Any, NoReturn

from .cli_options import (
    COLLECTION_OPTIONS,
    TEST_HELP_OVERRIDES,
    TEST_OPTIONS,
    add_run_options,
    value_option_flags,
)

_REPORT_OPTION_NAMES = (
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
_CMD_RUN_COLLECTION = "run-collection"
_VALUE_FLAGS_BY_COMMAND = {
    _CMD_RUN_COLLECTION: value_option_flags(COLLECTION_OPTIONS),
    "run-test": value_option_flags(TEST_OPTIONS),
}
_IGNORED_ARG_RE = re.compile(r"\A(argument [^:]+: )ignored explicit argument.*\Z", re.S)
_INVALID_VAL_RE = re.compile(r"\A(argument [^:]+: )invalid [^:]+ value:.*\Z", re.S)
_INVALID_CHOICE_RE = re.compile(r"\A(argument [^:]+: )invalid choice:(.*)\Z", re.S)


def _get_version() -> str:
    import importlib.metadata

    try:
        return importlib.metadata.version("insomnia-run")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _sanitize_argparse_error(message: str) -> str:
    if message.startswith("unrecognized arguments:"):
        return "unrecognized arguments."
    if message.startswith("ambiguous option:"):
        return "ambiguous option."
    if message.startswith("unexpected option string:"):
        return "unexpected option string."
    if match := _IGNORED_ARG_RE.match(message):
        return f"{match.group(1)}ignored explicit argument."
    if match := _INVALID_VAL_RE.match(message):
        return f"{match.group(1)}invalid value."
    if match := _INVALID_CHOICE_RE.match(message):
        remainder = match.group(2)
        if " (choose from " in remainder:
            _, allowed = remainder.rsplit(" (choose from ", 1)
            return f"{match.group(1)}invalid choice (choose from {allowed}"
        return f"{match.group(1)}invalid choice."
    if "unknown parser " in message:
        prefix, _, _ = message.partition("unknown parser ")
        return f"{prefix}unknown command."
    return message


def _normalize_dash_values(argv: Sequence[str]) -> list[str]:
    tokens = list(argv)
    if not tokens or tokens[0] not in _VALUE_FLAGS_BY_COMMAND:
        return tokens
    value_flags = _VALUE_FLAGS_BY_COMMAND[tokens[0]]
    normalized: list[str] = [tokens[0]]
    index = 1
    while index < len(tokens):
        arg = tokens[index]
        if arg == "--":
            normalized.extend(tokens[index:])
            break
        if (
            arg in value_flags
            and index + 1 < len(tokens)
            and tokens[index + 1].startswith("-")
        ):
            normalized.append(f"{arg}={tokens[index + 1]}")
            index += 2
            continue
        normalized.append(arg)
        index += 1
    return normalized


class _VersionAction(argparse.Action):
    def __init__(self, option_strings: Sequence[str], dest: str, **kwargs: Any) -> None:
        super().__init__(option_strings=option_strings, dest=dest, nargs=0, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        _ = (namespace, values, option_string)
        sys.stdout.write(f"insomnia-run {_get_version()}\n")
        sys.stdout.flush()
        parser.exit(0)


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
        action=_VersionAction,
        help="Show the insomnia-run version and exit.",
    )
    subparsers = parser.add_subparsers(
        dest="command",
        parser_class=_SafeArgumentParser,
    )
    collection_parser = subparsers.add_parser(
        _CMD_RUN_COLLECTION,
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


def _split_capture_headers(raw_headers: str | None) -> list[str]:
    if not raw_headers or not raw_headers.strip():
        return []
    parts = raw_headers.split(",")
    if len(parts) > 1 and not parts[-1].strip():
        parts.pop()
    return parts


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
    if command == _CMD_RUN_COLLECTION:
        for pair in arguments.get("env_var") or []:
            if "=" not in pair:
                raise InsoConfigurationError(
                    "Invalid env-var format. Expected KEY=VALUE."
                )
        raw_headers = arguments.pop("capture_response_headers")
        try:
            arguments["capture_response_headers"] = validate_capture_headers(
                _split_capture_headers(raw_headers)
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
    raw_argv = sys.argv[1:] if argv is None else argv
    parser = _build_parser()
    parsed = parser.parse_args(_normalize_dash_values(raw_argv))
    if not parsed.command:
        parser.print_help()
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
