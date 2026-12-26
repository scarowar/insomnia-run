"""In-process CLI invocation helper replacing typer.testing.CliRunner."""

from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import io

from insomnia_run.main import run_cli


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


def invoke_cli(args: Sequence[str]) -> CliResult:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
        try:
            exit_code = run_cli(list(args))
        except SystemExit as exc:
            if exc.code is None:
                exit_code = 0
            elif type(exc.code) is int:
                exit_code = exc.code
            else:
                stderr_buf.write(f"{exc.code}\n")
                exit_code = 1
    return CliResult(
        exit_code=exit_code,
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
    )
