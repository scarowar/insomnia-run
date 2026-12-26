import json
import os
import subprocess
import sys
from unittest.mock import patch
from xml.etree import ElementTree

import pytest

from _cli_helper import invoke_cli
from insomnia_run.models import InsoResult, InsoRunReport, InsoStatus


@pytest.mark.parametrize("command", ["run-collection", "run-test"])
@pytest.mark.parametrize("failure", ["missing", "permission", "format"])
@pytest.mark.parametrize("reporting", ["markdown", "json", "junit", "json-junit"])
def test_cli_startup_failure_is_fatal_without_publishing_reports(
    tmp_path, command, failure, reporting
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    if failure != "missing":
        inso = fake_bin / "inso"
        inso.write_text("not an executable\n")
        inso.chmod(0o644 if failure == "permission" else 0o755)

    secret = "STARTUP_PRIVACY_SENTINEL_74193"
    junit = tmp_path / "report.xml"
    junit.write_text("previous report")
    args = [
        command,
        "-w",
        f"fixture-{secret}",
        "--identifier",
        secret,
        "--include-raw-output",
    ]
    if "json" in reporting:
        args.extend(["--output-format", "json"])
    if "junit" in reporting:
        args.extend(["--junit-output", str(junit)])

    result = subprocess.run(
        [sys.executable, "-m", "insomnia_run.main", *args],
        env={**os.environ, "PATH": str(fake_bin)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert "Unable to execute Inso CLI" in result.stderr
    assert "Traceback" not in result.stderr
    assert secret not in result.stderr
    assert len(result.stderr) < 200
    assert junit.read_text() == "previous report"


@pytest.mark.parametrize("command", ["run-collection", "run-test"])
@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError, OSError])
def test_cli_startup_diagnostic_does_not_echo_os_error_details(command, error_type):
    secret = "OS_ERROR_PRIVACY_SENTINEL_82194"
    with patch(
        "insomnia_run.runner.subprocess.Popen",
        side_effect=error_type(secret * 1000),
    ):
        result = invoke_cli([command, "-w", "fixture"])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "Unable to execute Inso CLI" in result.stderr
    assert secret not in result.stderr
    assert len(result.stderr) < 200


@pytest.mark.parametrize(
    "command,method",
    [
        ("run-collection", "run_collection"),
        ("run-test", "run_test"),
    ],
)
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("include_raw", [False, True])
def test_cli_reports_and_exit_codes(tmp_path, command, method, failed, include_raw):
    report = InsoRunReport(
        plan_end=1,
        raw_output="secret diagnostic",
        results=[
            InsoResult(
                id=1,
                status=InsoStatus.FAIL if failed else InsoStatus.PASS,
                description="assertion",
            )
        ],
    )
    junit = tmp_path / "reports" / "junit.xml"
    args = [
        command,
        "-w",
        "fixture.yaml",
        "--output-format",
        "json",
        "--junit-output",
        str(junit),
    ]
    if include_raw:
        args.append("--include-raw-output")
    with patch(f"insomnia_run.engine.InsoRunner.{method}", return_value=report):
        result = invoke_cli(args)

    assert result.exit_code == int(failed), result.output
    payload = json.loads(result.stderr)
    assert payload["results"][0]["status"] == ("FAIL" if failed else "PASS")
    assert ("secret diagnostic" in result.stdout) is include_raw
    assert ("raw_output" in payload) is include_raw
    assert ElementTree.parse(junit).getroot().get("failures") == str(int(failed))


def test_invalid_env_var_does_not_execute_inso():
    with patch("insomnia_run.engine.InsoRunner.run_collection") as run:
        result = invoke_cli(["run-collection", "-w", "fixture", "--env-var", "invalid"])

    assert result.exit_code == 2
    run.assert_not_called()


def test_junit_write_failure_does_not_return_success(tmp_path):
    with patch(
        "insomnia_run.engine.InsoRunner.run_collection",
        return_value=InsoRunReport(plan_end=0),
    ):
        result = invoke_cli(
            ["run-collection", "-w", "fixture", "--junit-output", str(tmp_path)]
        )

    assert result.exit_code == 2
    assert "Unable to write JUnit report" in result.stderr


def test_cli_report_write_error_does_not_disclose_secret_arguments(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text(
        "#!/usr/bin/env python3\nprint('TAP version 13\\n1..1\\nok 1 - passes')\n"
    )
    inso.chmod(0o755)
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("existing file")
    secret = "RUNTIME_PRIVACY_SENTINEL_39717"

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "insomnia_run.main",
            "run-collection",
            "-w",
            "fixture",
            "--env-var",
            f"TOKEN={secret}",
            "--junit-output",
            str(blocked / "report.xml"),
        ],
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode != 0
    assert secret not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert "JUnit report" in result.stderr


def test_unexpected_cli_error_does_not_print_secret_locals():
    secret = "UNEXPECTED_ERROR_PRIVACY_SENTINEL_51409"
    script = """
from unittest.mock import patch
from insomnia_run.main import main

with patch('insomnia_run.runner.InsoRunner.run_collection', side_effect=RuntimeError('Unexpected failure')):
    main()
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            "run-collection",
            "-w",
            "fixture",
            "--env-var",
            f"TOKEN={secret}",
        ],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )

    assert result.returncode != 0
    assert "Unexpected failure" in result.stderr
    assert secret not in result.stdout + result.stderr


def test_environment_override_occurrences_reach_inso_unchanged(tmp_path, monkeypatch):
    captured = tmp_path / "arguments.json"
    inso = tmp_path / "inso"
    inso.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(captured)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "print('1..0')\n"
    )
    inso.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    overrides = ["A=old&B=keep", "A=new", "ENCODED=one%2Btwo+words"]
    args = ["run-collection", "-w", "fixture"]
    for override in overrides:
        args.extend(["--env-var", override])

    result = invoke_cli(args)

    assert result.exit_code == 0, result.output
    arguments = json.loads(captured.read_text())
    assert [
        arguments[i + 1] for i, arg in enumerate(arguments) if arg == "--env-var"
    ] == overrides


@pytest.mark.parametrize("count", ["0", "-1"])
def test_invalid_iteration_count_is_rejected_before_execution(count):
    with patch(
        "insomnia_run.engine.InsoRunner.run_collection",
        return_value=InsoRunReport(plan_end=0),
    ) as run:
        result = invoke_cli(
            ["run-collection", "-w", "fixture", "--iteration-count", count]
        )

    assert result.exit_code == 2
    run.assert_not_called()


def test_invalid_env_var_error_does_not_echo_a_secret_value():
    secret = "PRIVACY_SENTINEL_WITHOUT_EQUALS"

    result = invoke_cli(["run-collection", "-w", "fixture", "--env-var", secret])

    assert result.exit_code == 2
    assert secret not in result.output
    assert "KEY=VALUE" in result.output


@pytest.mark.parametrize(
    "command,method,option,value",
    [
        (command, method, option, value)
        for command, method in [
            ("run-collection", "run_collection"),
            ("run-test", "run_test"),
        ]
        for option, value in [
            ("--execution-timeout", "0"),
            ("--execution-timeout", "-1"),
            ("--request-timeout", "-1"),
        ]
    ]
    + [("run-collection", "run_collection", "--delay-request", "-1")],
)
def test_invalid_numeric_limits_are_rejected_before_execution(
    command, method, option, value
):
    with patch(
        f"insomnia_run.engine.InsoRunner.{method}",
        return_value=InsoRunReport(plan_end=0),
    ) as run:
        result = invoke_cli([command, "-w", "fixture", option, value])

    assert result.exit_code == 2
    run.assert_not_called()


def test_repeated_cli_invocations_do_not_reuse_options():
    with patch(
        "insomnia_run.engine.InsoRunner.run_collection",
        return_value=InsoRunReport(plan_end=0),
    ) as execute:
        first = invoke_cli(
            [
                "run-collection",
                "-w",
                "first.yaml",
                "--bail",
                "--env-var",
                "MODE=one",
                "--env-var",
                "MODE=two",
            ]
        )
        second = invoke_cli(["run-collection", "-w", "second.yaml"])
    assert first.exit_code == second.exit_code == 0
    first_options, second_options = [call.args[0] for call in execute.call_args_list]
    assert first_options.bail
    assert first_options.env_var == ["MODE=one", "MODE=two"]
    assert second_options.working_dir == "second.yaml"
    assert not second_options.bail
    assert second_options.env_var is None


@pytest.mark.parametrize(
    "args",
    [
        ["SECRET_COMMAND_CANARY"],
        ["run-collection", "-w", "fixture", "--unknown-SECRET_FLAG_CANARY"],
        ["run-collection", "-w", "fixture", "--delay-request", "SECRET_INT_CANARY"],
        ["run-collection", "-w", "fixture", "--bail=SECRET_BOOL_CANARY"],
        ["--ver=SECRET_ROOT_CANARY"],
    ],
)
def test_argparse_errors_never_echo_secret_canaries(args):
    result = invoke_cli(args)
    assert result.exit_code == 2
    assert "CANARY" not in result.stdout
    assert "CANARY" not in result.stderr


def test_sanitize_argparse_error_handles_all_four_templates():
    from insomnia_run.main import _sanitize_argparse_error

    secret = "SECRET_TEMPLATE_CANARY"
    samples = [
        f"unrecognized arguments: --flag={secret}\nextra",
        f"ambiguous option: --{secret}",
        f"unexpected option string: --{secret}",
        f"argument --num: invalid int value: '{secret}'",
        f"argument command: invalid choice: '{secret}' (choose from 'run-collection', 'run-test')",
        f"argument command: invalid choice: '{secret}'",
        f"argument --bail: ignored explicit argument '{secret}'",
        f"argument command: unknown parser '{secret}'",
    ]
    for sample in samples:
        sanitized = _sanitize_argparse_error(sample)
        assert secret not in sanitized


def test_cli_modules_do_not_import_removed_frameworks():
    code = (
        "import sys; "
        "import insomnia_run.main, insomnia_run.engine, insomnia_run.action_runtime; "
        "forbidden = [m for m in ('typer', 'click', 'rich', 'pydantic') if m in sys.modules]; "
        "assert not forbidden, forbidden"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["run-collection", "-w", "d", "--bail=invalid choice: a (choose from SECRET)"],
        ["--version=invalid choice: a (choose from SECRET)"],
        ["-v=invalid choice: (choose from SECRET"],
        ["run-collection", "-w", "d", "--verbose=invalid choice: (choose from SECRET"],
        ["run-collection", "-w", "d", "-k=invalid choice: (choose from SECRET"],
        ["run-collection", "-w", "d", "--delay-request", "9" * 5000],
    ],
)
def test_boolean_flag_and_oversized_int_errors_never_leak_secrets(args):
    result = invoke_cli(args)
    assert result.exit_code == 2
    assert "SECRET" not in result.stdout
    assert "SECRET" not in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--version", "run-collection"],
        ["--version", "--help"],
        ["--version", "SECRET_EXTRA"],
        ["-v", "run-test"],
    ],
)
def test_version_flag_is_eager(args):
    result = invoke_cli(args)
    assert result.exit_code == 0
    assert result.stdout.startswith("insomnia-run ")
    assert "SECRET_EXTRA" not in result.stdout + result.stderr


def test_dash_prefixed_space_separated_values_and_valid_ints_are_accepted():
    with patch(
        "insomnia_run.engine.InsoRunner.run_collection",
        return_value=InsoRunReport(plan_end=0),
    ) as run_col:
        result = invoke_cli(
            [
                "run-collection",
                "-w",
                "-SECRET_DIR",
                "--env-var",
                "-SECRET=1",
                "--redact-value",
                "-SECRET",
                "--redact-value",
                "-b",
                "--item",
                "-x",
                "--request-name-pattern",
                "-foo",
                "--delay-request",
                "0",
                "--iteration-count",
                "2",
                "--execution-timeout",
                "60",
            ]
        )
    assert result.exit_code == 0, result.output
    opts = run_col.call_args.args[0]
    assert opts.working_dir == "-SECRET_DIR"
    assert opts.env_var == ["-SECRET=1"]
    assert opts.item == ["-x"]
    assert opts.request_name_pattern == "-foo"
    assert opts.delay_request == 0
    assert opts.iteration_count == 2
    assert opts.execution_timeout == 60

    with patch(
        "insomnia_run.engine.InsoRunner.run_test",
        return_value=InsoRunReport(plan_end=0),
    ) as run_tst:
        res_t = invoke_cli(["run-test", "-w", "a", "--test-name-pattern", "-foo"])
    assert res_t.exit_code == 0, res_t.output
    assert run_tst.call_args.args[0].test_name_pattern == "-foo"


def test_execute_run_uses_passed_environ_for_proxy_redaction_and_safe_progress():
    from insomnia_run.engine import ReportOptions, execute_run
    from insomnia_run.models import InsoCollectionOptions

    secret_pw = "p@ssword_from_env"
    report = InsoRunReport(plan_end=0, raw_output=f"note {secret_pw}", source="tap")
    opts = InsoCollectionOptions(working_dir="fixture")
    rep = ReportOptions(include_raw_output=True)
    env = {"HTTP_PROXY": "http://user:p%40ssword_from_env@proxy:8080"}
    with patch("insomnia_run.engine.InsoRunner.run_collection", return_value=report):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            outcome = execute_run(opts, rep, environ=env)
    assert outcome.exit_code == 0
    assert secret_pw not in buf.getvalue()


def test_run_cli_system_exit_and_empty_args():
    assert invoke_cli([]).exit_code == 0
    with patch(
        "insomnia_run.main._SafeArgumentParser.parse_args",
        side_effect=SystemExit(None),
    ):
        assert invoke_cli([]).exit_code == 0
    with patch(
        "insomnia_run.main._SafeArgumentParser.parse_args",
        side_effect=SystemExit("boom"),
    ):
        res = invoke_cli([])
    assert res.exit_code == 1
    assert "boom" in res.stderr


def test_execution_progress_handles_broken_pipe_in_finally():
    from insomnia_run.engine import execute_report

    def boom_echo(message, **kwargs):
        if "finished" in message:
            raise BrokenPipeError("closed")

    with patch("insomnia_run.engine._echo", side_effect=boom_echo):
        with pytest.raises(RuntimeError, match="original"):
            execute_report(
                lambda: (_ for _ in ()).throw(RuntimeError("original")),
                progress=True,
                json_stderr=True,
            )


def test_action_runtime_run_reports_handles_configuration_error(tmp_path):
    from insomnia_run.action_runtime import _run_reports
    from insomnia_run.models import InsoTestOptions

    outcome = _run_reports(
        {"GITHUB_ACTIONS": "false"},
        tmp_path,
        InsoTestOptions(working_dir="fixture", verbose=True),
    )
    assert outcome.exit_code == 2
    assert outcome.markdown_reusable is False


def test_run_cli_propagates_system_exit():
    from insomnia_run.main import run_cli

    with patch(
        "insomnia_run.main._SafeArgumentParser.parse_args",
        side_effect=SystemExit(2),
    ):
        with pytest.raises(SystemExit) as exc_info:
            run_cli([])
    assert exc_info.value.code == 2


def test_execute_run_ascii_stdout_writes_report_files(tmp_path):
    import io
    from contextlib import redirect_stdout
    from insomnia_run.engine import ReportOptions, execute_run
    from insomnia_run.models import InsoCollectionOptions, InsoRunReport

    raw_stdout = io.BytesIO()
    ascii_stdout = io.TextIOWrapper(raw_stdout, encoding="ascii", errors="strict")
    json_path = tmp_path / "report.json"
    markdown_path = tmp_path / "report.md"
    report = InsoRunReport(
        plan_end=0,
        raw_output="ok",
        source="tap",
    )
    opts = InsoCollectionOptions(working_dir="fixture")
    rep = ReportOptions(
        json_output=str(json_path),
        markdown_output=str(markdown_path),
    )
    with (
        patch("insomnia_run.engine.InsoRunner.run_collection", return_value=report),
        patch(
            "insomnia_run.engine.Reporter.generate_markdown",
            return_value="# \u2705 Insomnia Test Report\n",
        ),
        redirect_stdout(ascii_stdout),
    ):
        outcome = execute_run(opts, rep)
    assert outcome.exit_code == 0
    rendered = raw_stdout.getvalue().decode("ascii")
    assert "Insomnia Test Report" in rendered
    assert "?" in rendered
    assert json_path.exists()
    assert "\u2705" in markdown_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["run-collection", "run-test"])
def test_execution_timeout_help_shows_default(command):
    result = invoke_cli([command, "--help"])
    assert result.exit_code == 0
    assert "--execution-timeout" in result.stdout
    assert "(default: 300)" in result.stdout
