import os
import signal
import stat
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
import re
import tempfile
import time
from threading import Event, Lock, Thread
from typing import Final, IO
from urllib.parse import urlencode

# Inso must be executed as a subprocess.
import subprocess  # nosec B404

from .models import (
    InsoCollectionOptions,
    InsoRunReport,
    InsoTestOptions,
    RunType,
    RunError,
)
from .native import parse_native_report, validate_capture_headers
from .parser import TapParser
from .privacy import (
    PROXY_ENV_VARS,
    Redactor,
    extract_env_var_secrets,
    proxy_credentials,
)

_MAX_CAPTURE_BYTES = 32 * 1024 * 1024
_MAX_NATIVE_REPORT_BYTES = 32 * 1024 * 1024
_PROTOCOL_ERROR: Final = "protocol"
_UTF8: Final = "utf-8"
_REPLACE_ERRORS: Final = "replace"
_HTTP_PROXY_ATTR: Final = "http_proxy"
_HTTPS_PROXY_ATTR: Final = "https_proxy"
_MIN_CAPABILITY_PROBE_TIMEOUT = 1
_MAX_CAPABILITY_PROBE_TIMEOUT = 3600
_RUNTIME_ENVIRONMENT = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_COLLATE",
        "LC_MESSAGES",
        "LC_MONETARY",
        "LC_NUMERIC",
        "LC_TIME",
        "TZ",
        "CI",
        "TERM",
        "NO_COLOR",
        "FORCE_COLOR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        _HTTP_PROXY_ATTR,
        _HTTPS_PROXY_ATTR,
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "NODE_USE_SYSTEM_CA",
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "WINDIR",
    }
)
_PUBLIC_GITHUB_CONTEXT = {
    "GITHUB_ACTIONS",
    "GITHUB_ACTION",
    "GITHUB_ACTION_PATH",
    "GITHUB_ACTION_REF",
    "GITHUB_ACTION_REPOSITORY",
    "GITHUB_ACTOR",
    "GITHUB_ACTOR_ID",
    "GITHUB_API_URL",
    "GITHUB_BASE_REF",
    "GITHUB_EVENT_NAME",
    "GITHUB_GRAPHQL_URL",
    "GITHUB_HEAD_REF",
    "GITHUB_JOB",
    "GITHUB_REF",
    "GITHUB_REF_NAME",
    "GITHUB_REF_TYPE",
    "GITHUB_REPOSITORY",
    "GITHUB_REPOSITORY_ID",
    "GITHUB_REPOSITORY_OWNER",
    "GITHUB_REPOSITORY_OWNER_ID",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_RUN_ID",
    "GITHUB_RUN_NUMBER",
    "GITHUB_SERVER_URL",
    "GITHUB_SHA",
    "GITHUB_WORKFLOW",
    "GITHUB_WORKFLOW_REF",
    "GITHUB_WORKFLOW_SHA",
    "GITHUB_WORKSPACE",
}


def _inso_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """Pass supported runtime settings only; unknown variables are never inherited."""
    return {
        **{
            key: environ[key]
            for key in _RUNTIME_ENVIRONMENT | _PUBLIC_GITHUB_CONTEXT
            if key in environ
        },
        "INSO_TELEMETRY_DISABLED": "1",
    }


class _OutputLimitError(subprocess.SubprocessError):
    def __init__(self):
        super().__init__(
            f"Inso CLI output exceeded the capture limit ({_MAX_CAPTURE_BYTES} bytes). Reduce collection logging."
        )


def _is_windows() -> bool:
    return os.name == "nt"


def _windows_taskkill_path() -> str | None:
    system_root = (
        os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    )
    candidate = Path(system_root) / "System32" / "taskkill.exe"
    return str(candidate) if candidate.is_file() else None


_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_WINDOWS_JOBS: dict[int, int | None] = {}
_WINDOWS_JOBS_LOCK = Lock()


def _win32_kernel32():
    import ctypes

    windll = getattr(ctypes, "windll", None)
    kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
    if kernel32 is None:
        return None
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.TerminateJobObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.TerminateJobObject.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


def _build_kill_on_close_limit_info():
    import ctypes

    class _BasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _ExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    info = _ExtendedLimitInfo()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    return info


def _attach_windows_job(process: subprocess.Popen[str]) -> int | None:
    import ctypes

    try:
        kernel32 = _win32_kernel32()
        if kernel32 is None:
            return None
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _build_kill_on_close_limit_info()
        configured = kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFO,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        handle = getattr(process, "_handle", None)
        if (
            not configured
            or handle is None
            or not kernel32.AssignProcessToJobObject(job, int(handle))
        ):
            kernel32.CloseHandle(job)
            return None
        with _WINDOWS_JOBS_LOCK:
            _WINDOWS_JOBS[id(process)] = int(job)
        return int(job)
    except (AttributeError, OSError, ValueError) as error:
        print(
            f"Warning: failed to attach Windows Job Object ({type(error).__name__}).",
            file=sys.stderr,
        )
        return None


def _release_windows_job(process: subprocess.Popen[str]) -> None:
    with _WINDOWS_JOBS_LOCK:
        job = _WINDOWS_JOBS.pop(id(process), None)
    if job is not None:
        _terminate_windows_job(job)


def _terminate_windows_job(job: int) -> bool:
    kernel32 = None
    try:
        kernel32 = _win32_kernel32()
        if kernel32 is None:
            return False
        return bool(kernel32.TerminateJobObject(job, 1))
    except (AttributeError, OSError, ValueError) as error:
        print(
            f"Warning: failed to terminate Windows Job Object ({type(error).__name__}).",
            file=sys.stderr,
        )
        return False
    finally:
        if kernel32 is not None:
            try:
                kernel32.CloseHandle(job)
            except (AttributeError, OSError, ValueError) as error:
                print(
                    f"Warning: failed to close Windows Job Object ({type(error).__name__}).",
                    file=sys.stderr,
                )


def _spawn_inso(
    cmd: list[str],
    stdout_capture: IO[bytes],
    stderr_capture: IO[bytes],
    child_env: dict[str, str],
) -> subprocess.Popen[str]:
    if _is_windows():
        process = subprocess.Popen(  # nosec B603
            cmd,
            stdout=stdout_capture,
            stderr=stderr_capture,
            encoding=_UTF8,
            errors=_REPLACE_ERRORS,
            shell=False,
            env=child_env,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        _attach_windows_job(process)
        return process
    return subprocess.Popen(  # nosec B603
        cmd,
        stdout=stdout_capture,
        stderr=stderr_capture,
        encoding=_UTF8,
        errors=_REPLACE_ERRORS,
        start_new_session=True,
        shell=False,
        umask=0o077,
        env=child_env,
    )


def _terminate_windows_process(process: subprocess.Popen[str]) -> None:
    key = id(process)
    with _WINDOWS_JOBS_LOCK:
        has_entry = key in _WINDOWS_JOBS
        job = _WINDOWS_JOBS.get(key)
        if has_entry and job is None:
            return
        if job is not None:
            _WINDOWS_JOBS[key] = None
    if job is not None:
        if _terminate_windows_job(job):
            return
        with _WINDOWS_JOBS_LOCK:
            _WINDOWS_JOBS.pop(key, None)
    taskkill = _windows_taskkill_path()
    if taskkill:
        try:
            result = subprocess.run(  # nosec B603 # System32 taskkill path with fixed flags
                [taskkill, "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
                timeout=5,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError) as error:
            print(
                f"Warning: taskkill failed ({type(error).__name__}); falling back to kill.",
                file=sys.stderr,
            )
    try:
        process.kill()
    except ProcessLookupError:
        pass
    except OSError as error:
        print(
            f"Warning: failed to terminate Inso process ({type(error).__name__}).",
            file=sys.stderr,
        )


def _terminate_process(process: subprocess.Popen[str]) -> None:
    if _is_windows():
        _terminate_windows_process(process)
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.kill()
        except OSError:
            pass


def _capture_size(streams: tuple[IO[bytes], IO[bytes]]) -> int:
    return sum(os.fstat(stream.fileno()).st_size for stream in streams)


def _read_captures(streams: tuple[IO[bytes], IO[bytes]]) -> tuple[str, str]:
    if _capture_size(streams) > _MAX_CAPTURE_BYTES:
        raise _OutputLimitError()
    stdout, stderr = streams
    stdout.seek(0)
    stderr.seek(0)
    return (
        stdout.read(_MAX_CAPTURE_BYTES).decode(_UTF8, errors=_REPLACE_ERRORS),
        stderr.read(_MAX_CAPTURE_BYTES).decode(_UTF8, errors=_REPLACE_ERRORS),
    )


def _watch_output(
    process: subprocess.Popen[str],
    streams: tuple[IO[bytes], IO[bytes]],
    stopped: Event,
    exceeded: Event,
) -> None:
    while not stopped.wait(0.01):
        if _capture_size(streams) > _MAX_CAPTURE_BYTES:
            exceeded.set()
            _terminate_process(process)
            return


def _wait_for_inso(
    process: subprocess.Popen[str], streams: tuple[IO[bytes], IO[bytes]], timeout: int
) -> tuple[str, str]:
    stopped, exceeded = Event(), Event()
    watcher = Thread(
        target=_watch_output,
        args=(process, streams, stopped, exceeded),
        name="insomnia-output-limit",
        daemon=True,
    )
    watcher.start()
    try:
        process.communicate(timeout=timeout)
    except BaseException as error:
        _terminate_process(process)
        try:
            process.communicate(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if isinstance(error, subprocess.TimeoutExpired):
            if exceeded.is_set():
                raise _OutputLimitError() from error
            try:
                stdout, stderr = _read_captures(streams)
            except _OutputLimitError:
                error.output, error.stderr = b"", b""
            else:
                error.output, error.stderr = (
                    stdout.encode(_UTF8),
                    stderr.encode(_UTF8),
                )
        raise
    else:
        # Descendants must not keep writing to capture files after the parent exits.
        _terminate_process(process)
    finally:
        stopped.set()
        watcher.join()
        _release_windows_job(process)
    if exceeded.is_set():
        raise _OutputLimitError()
    return _read_captures(streams)


def _append_flag_value(cmd: list[str], flag: str, value: str) -> None:
    if flag.startswith("--") and value.startswith("-"):
        cmd.append(f"{flag}={value}")
    else:
        cmd.extend((flag, value))


def _path_present(path: Path) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _flag_truthy(cmd: list[str], flag: str, value: object) -> None:
    if value:
        cmd.append(flag)


def _flag_if_truthy(cmd: list[str], flag: str, value: object) -> None:
    if value:
        _append_flag_value(cmd, flag, str(value))


def _flag_if_not_none(cmd: list[str], flag: str, value: object) -> None:
    if value is not None:
        _append_flag_value(cmd, flag, str(value))


def _flag_each(cmd: list[str], flag: str, value: object) -> None:
    if isinstance(value, list):
        for entry in value:
            _append_flag_value(cmd, flag, entry)


_COMMON_CLI_SPECS = (
    ("environment", "--env", _flag_if_truthy),
    ("request_timeout", "--requestTimeout", _flag_if_not_none),
    ("disable_cert_validation", "--disableCertValidation", _flag_truthy),
    (_HTTPS_PROXY_ATTR, "--httpsProxy", _flag_if_truthy),
    (_HTTP_PROXY_ATTR, "--httpProxy", _flag_if_truthy),
    ("no_proxy", "--noProxy", _flag_if_truthy),
    ("data_folders", "--dataFolders", _flag_each),
    ("verbose", "--verbose", _flag_truthy),
)
_COLLECTION_CLI_PREFIX_SPECS = (
    ("request_name_pattern", "--requestNamePattern", _flag_if_truthy),
    ("item", "--item", _flag_each),
    ("globals", "--globals", _flag_if_truthy),
    ("delay_request", "--delay-request", _flag_if_not_none),
)
_COLLECTION_CLI_SUFFIX_SPECS = (
    ("iteration_count", "--iteration-count", _flag_if_truthy),
    ("iteration_data", "--iteration-data", _flag_if_truthy),
    ("bail", "--bail", _flag_truthy),
)
_TEST_CLI_SPECS = (
    ("test_name_pattern", "--testNamePattern", _flag_if_truthy),
    ("bail", "--bail", _flag_truthy),
    ("keep_file", "--keepFile", _flag_truthy),
)


def _extend_cli_flags(
    cmd: list[str],
    options: InsoCollectionOptions | InsoTestOptions,
    specs: tuple[tuple[str, str, Callable[[list[str], str, object], None]], ...],
) -> None:
    for attr, flag, emit in specs:
        emit(cmd, flag, getattr(options, attr))


class InsoConfigurationError(ValueError):
    """A fixed, public-safe diagnostic that must never contain input values."""


class InsoRunner:
    def __init__(
        self,
        *,
        verified_version: str | None = None,
        redactor: Redactor | None = None,
        capability_probe_timeout: int = 15,
        capture_raw: bool = True,
        environ: Mapping[str, str] | None = None,
    ):
        if type(capability_probe_timeout) is not int or not (
            _MIN_CAPABILITY_PROBE_TIMEOUT
            <= capability_probe_timeout
            <= _MAX_CAPABILITY_PROBE_TIMEOUT
        ):
            raise InsoConfigurationError(
                "Inso capability probe timeout must be an integer between "
                f"{_MIN_CAPABILITY_PROBE_TIMEOUT} and {_MAX_CAPABILITY_PROBE_TIMEOUT}."
            )
        self._verified_version = verified_version
        self._redactor = redactor or Redactor()
        self._capability_probe_timeout = capability_probe_timeout
        self._capture_raw = capture_raw
        self._environ = dict(environ) if environ is not None else None
        self._last_fresh_report: InsoRunReport | None = None

    @staticmethod
    def _run_command(
        cmd: list[str],
        timeout: int,
        *,
        environ: Mapping[str, str] | None = None,
    ):
        # Arguments are passed without a shell.
        child_env = _inso_environment(os.environ if environ is None else environ)
        with (
            tempfile.TemporaryFile() as stdout_capture,
            tempfile.TemporaryFile() as stderr_capture,
            _spawn_inso(cmd, stdout_capture, stderr_capture, child_env) as process,
        ):
            stdout, stderr = _wait_for_inso(
                process, (stdout_capture, stderr_capture), timeout
            )
            return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)

    def _invoke_command(
        self, cmd: list[str], timeout: int
    ) -> subprocess.CompletedProcess[str]:
        runner_fn = self._run_command
        if (
            self._environ is None
            or getattr(runner_fn, "__func__", runner_fn) is not _DEFAULT_RUN_COMMAND
        ):
            return runner_fn(cmd, timeout)
        return runner_fn(cmd, timeout, environ=self._environ)

    def _supports_native_report(self) -> bool:
        if self._verified_version in {"12.2.0", "12.6.0", "13.1.0", "13.3.1"}:
            return True
        try:
            # Capability discovery never runs a collection or interprets script logs.
            result = self._invoke_command(
                ["inso", "run", "collection", "--help"], self._capability_probe_timeout
            )
        except _OutputLimitError as error:
            raise InsoConfigurationError(
                "Inso capability discovery exceeded its output capture limit."
            ) from error
        except subprocess.TimeoutExpired as error:
            raise InsoConfigurationError(
                "Inso capability discovery timed out. Check that "
                "'inso run collection --help' completes, then retry."
            ) from error
        if result.returncode != 0:
            raise InsoConfigurationError(
                "Inso capability discovery failed. Check that "
                "'inso run collection --help' succeeds, then retry."
            )
        return bool(re.search(r"^\s+(?:-\w,\s+)?--output\b", result.stdout, re.M))

    @staticmethod
    def _base_cmd(run_type: RunType, working_dir: str):
        cmd = ["inso", "run", run_type.value]
        if working_dir.startswith("-"):
            cmd.append(f"--workingDir={working_dir}")
        else:
            cmd.extend(("-w", working_dir))
        cmd.extend(("--reporter", "tap", "--ci"))
        return cmd

    @staticmethod
    def _apply_common_options(
        cmd: list[str], options: InsoCollectionOptions | InsoTestOptions
    ):
        _extend_cli_flags(cmd, options, _COMMON_CLI_SPECS)

    @staticmethod
    def _apply_collection_options(cmd: list[str], options: InsoCollectionOptions):
        _extend_cli_flags(cmd, options, _COLLECTION_CLI_PREFIX_SPECS)
        if options.env_var:
            env_vars = (
                [urlencode({key: value}) for key, value in options.env_var.items()]
                if isinstance(options.env_var, dict)
                else options.env_var
            )
            for value in env_vars:
                _append_flag_value(cmd, "--env-var", value)
        _extend_cli_flags(cmd, options, _COLLECTION_CLI_SUFFIX_SPECS)

    @staticmethod
    def _apply_test_options(cmd: list[str], options: InsoTestOptions):
        _extend_cli_flags(cmd, options, _TEST_CLI_SPECS)

    @staticmethod
    def _text(value: str | bytes | None) -> str:
        return (
            value.decode(_UTF8, errors=_REPLACE_ERRORS)
            if isinstance(value, bytes)
            else value or ""
        )

    @staticmethod
    def _native_report(path: Path, options: InsoCollectionOptions) -> InsoRunReport:
        try:
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            fd = os.open(path, flags)
            try:
                stream = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            with stream:
                file_stat = os.fstat(stream.fileno())
                if not stat.S_ISREG(file_stat.st_mode):
                    raise ValueError("Native report must be a regular file.")
                if hasattr(os, "getuid") and file_stat.st_uid != os.getuid():
                    raise ValueError("Native report owner mismatch.")
                if file_stat.st_size > _MAX_NATIVE_REPORT_BYTES:
                    raise ValueError("Native report is too large.")
                raw = stream.read(_MAX_NATIVE_REPORT_BYTES + 1)
                if len(raw) > _MAX_NATIVE_REPORT_BYTES:
                    raise ValueError("Native report is too large.")
            return parse_native_report(
                raw.decode(_UTF8),
                capture_headers=options.capture_response_headers,
            )
        except (ValueError, OSError):
            return InsoRunReport(
                plan_end=0,
                complete=False,
                run_error=RunError(
                    kind=_PROTOCOL_ERROR, message="Inso wrote an invalid native report."
                ),
            )

    def consume_fresh_report(self, report: InsoRunReport) -> bool:
        owned = report is self._last_fresh_report
        self._last_fresh_report = None
        return owned

    def _read_native_report(
        self, native_path: Path, options: InsoCollectionOptions
    ) -> tuple[InsoRunReport, bool]:
        native_reader = self._native_report
        return native_reader(native_path, options), (
            native_reader is _DEFAULT_NATIVE_REPORT
        )

    def _completed_report(
        self,
        result: subprocess.CompletedProcess[str],
        options,
        run_type: RunType,
        native_path: Path | None,
    ) -> InsoRunReport:
        owns_report = True
        if native_path is not None and _path_present(native_path):
            report, owns_report = self._read_native_report(native_path, options)
        else:
            report = (
                InsoRunReport(plan_end=0)
                if options.verbose
                else TapParser().parse(
                    result.stdout, require_tap=run_type == RunType.TEST
                )
            )
            if native_path is not None:
                self._missing_native_report(report, options, result.returncode)
        if (
            result.returncode != 0
            and not report.run_error
            and (result.returncode != 1 or not report.failed_count)
        ):
            report.complete = False
            report.run_error = RunError(
                kind="execution",
                message=self._execution_error_message(result, options),
            )
        self._last_fresh_report = report if owns_report else None
        return report

    def _execution_error_message(
        self, result: subprocess.CompletedProcess[str], options
    ) -> str:
        source_env = self._environ if self._environ is not None else os.environ
        extra_proxies = proxy_credentials(
            (
                getattr(options, _HTTP_PROXY_ATTR, None),
                getattr(options, _HTTPS_PROXY_ATTR, None),
                *(source_env.get(name) for name in PROXY_ENV_VARS),
            )
        )
        env_secrets = extract_env_var_secrets(getattr(options, "env_var", None))
        existing = set(self._redactor.values)
        missing = [
            value
            for value in dict.fromkeys((*extra_proxies, *env_secrets))
            if value not in existing
        ]
        redactor = (
            Redactor((*self._redactor.values, *missing)) if missing else self._redactor
        )
        lines = [
            line.strip()
            for line in redactor.redact(result.stderr).splitlines()
            if line.strip()
        ]
        diagnostic = (
            "\n".join(lines[-6:]).encode(_UTF8)[-2048:].decode(_UTF8, errors="ignore")
        )
        message = f"Inso CLI exited with code {result.returncode}."
        return message + ("\n" + diagnostic if diagnostic else "")

    @staticmethod
    def _missing_native_report(
        report: InsoRunReport, options: InsoCollectionOptions, returncode: int
    ) -> None:
        report.complete = False
        if report.run_error:
            return
        # Inso 13.3.1's bail path exits zero before saveReport().
        if not (
            options.bail
            and not options.verbose
            and returncode == 0
            and report.failed_count
            and not report.run_error
        ):
            report.run_error = RunError(
                kind=_PROTOCOL_ERROR,
                message=(
                    "Inso did not write its native report. Check the export path, "
                    "collection identifier, and selected environment."
                ),
            )

    def _timeout_report(
        self, error: subprocess.TimeoutExpired, options, native_path: Path | None
    ) -> InsoRunReport:
        stdout, stderr = self._text(error.output), self._text(error.stderr)
        owns_report = True
        if native_path is not None and _path_present(native_path):
            report, owns_report = self._read_native_report(native_path, options)
            if (
                report.run_error
                and report.run_error.kind == _PROTOCOL_ERROR
                and not options.verbose
            ):
                report = TapParser().parse(stdout, require_tap=True)
                owns_report = True
        elif options.verbose:
            report = InsoRunReport(plan_end=0)
        else:
            report = TapParser().parse(stdout, require_tap=True)
        report.complete = False
        report.run_error = RunError(
            kind="timeout",
            message=(
                f"Inso CLI timed out after {options.execution_timeout} seconds."
                + (f" {report.run_error.message}" if report.run_error else "")
            ),
        )
        if self._capture_raw:
            report.raw_output = stdout + stderr
        self._last_fresh_report = report if owns_report else None
        return report

    def _execute(
        self,
        cmd: list[str],
        options,
        run_type: RunType,
        native_path: Path | None = None,
    ) -> InsoRunReport:
        self._last_fresh_report = None
        started = time.monotonic()
        try:
            result = self._invoke_command(cmd, options.execution_timeout)
        except _OutputLimitError as error:
            if native_path is not None and _path_present(native_path):
                report, owns_report = self._read_native_report(native_path, options)
            else:
                report, owns_report = InsoRunReport(plan_end=0), True
            report.complete = False
            report.run_error = RunError(kind="execution", message=str(error))
            self._last_fresh_report = report if owns_report else None
        except subprocess.TimeoutExpired as error:
            report = self._timeout_report(error, options, native_path)
        else:
            report = self._completed_report(result, options, run_type, native_path)
            if self._capture_raw:
                report.raw_output = result.stdout + result.stderr
        report.duration_seconds = time.monotonic() - started
        report.run_type = run_type
        report.target_name = options.identifier
        return report

    def run_collection(self, options: InsoCollectionOptions) -> InsoRunReport:
        headers = validate_capture_headers(options.capture_response_headers)
        cmd = self._base_cmd(RunType.COLLECTION, options.working_dir)
        self._apply_common_options(cmd, options)
        self._apply_collection_options(cmd, options)
        native = self._supports_native_report()
        if not native and (options.verbose or headers):
            raise InsoConfigurationError(
                "Native collection reporting is required for verbose or response header capture. "
                "Use an Inso version with --output support, or disable --verbose and "
                "--capture-response-headers."
            )
        with tempfile.TemporaryDirectory(prefix="insomnia-run-private-") as directory:
            path = Path(directory) / "native.json" if native else None
            if path is not None:
                cmd.extend(["--output", str(path)])
                if headers:
                    cmd.extend(["--includeFullData", "redact", "--acceptRisk"])
            if options.identifier:
                cmd.extend(["--", options.identifier])
            return self._execute(cmd, options, RunType.COLLECTION, path)

    def run_test(self, options: InsoTestOptions) -> InsoRunReport:
        if options.verbose:
            raise InsoConfigurationError(
                "Legacy run-test does not support --verbose because script logs can spoof TAP results."
            )
        cmd = self._base_cmd(RunType.TEST, options.working_dir)
        self._apply_common_options(cmd, options)
        self._apply_test_options(cmd, options)
        if options.identifier:
            cmd.extend(["--", options.identifier])

        return self._execute(cmd, options, RunType.TEST)


_DEFAULT_NATIVE_REPORT = InsoRunner._native_report
_DEFAULT_RUN_COMMAND = InsoRunner._run_command
