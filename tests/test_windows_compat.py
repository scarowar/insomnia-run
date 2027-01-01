"""Tests for Windows compatibility in runner and report file helpers."""

import os
from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from insomnia_run import report_files, runner


def test_windows_terminate_process_uses_taskkill_then_falls_back(
    tmp_path: Path,
) -> None:
    fake_system32 = tmp_path / "System32"
    fake_system32.mkdir()
    taskkill = fake_system32 / "taskkill.exe"
    taskkill.write_bytes(b"")

    proc = MagicMock(spec=subprocess.Popen)
    proc.pid = 4242

    with (
        patch.object(runner, "_is_windows", return_value=True),
        patch.dict(os.environ, {"SYSTEMROOT": str(tmp_path)}, clear=False),
        patch.object(
            runner.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0),
        ) as run_mock,
    ):
        runner._terminate_process(proc)

    run_mock.assert_called_once_with(
        [str(taskkill), "/F", "/T", "/PID", "4242"],
        capture_output=True,
        check=False,
        timeout=5,
    )
    proc.kill.assert_not_called()


def test_windows_terminate_process_falls_back_to_kill_when_taskkill_fails(
    tmp_path: Path,
) -> None:
    proc = MagicMock(spec=subprocess.Popen)
    proc.pid = 77

    with (
        patch.object(runner, "_is_windows", return_value=True),
        patch.dict(
            os.environ, {"SYSTEMROOT": str(tmp_path), "WINDIR": ""}, clear=False
        ),
    ):
        runner._terminate_process(proc)

    proc.kill.assert_called_once()

    fake_system32 = tmp_path / "System32"
    fake_system32.mkdir()
    (fake_system32 / "taskkill.exe").write_bytes(b"")
    proc_err = MagicMock(spec=subprocess.Popen)
    proc_err.pid = 88

    with (
        patch.object(runner, "_is_windows", return_value=True),
        patch.dict(os.environ, {"SYSTEMROOT": str(tmp_path)}, clear=False),
        patch.object(
            runner.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1),
        ),
    ):
        runner._terminate_process(proc_err)

    proc_err.kill.assert_called_once()


def test_windows_inso_environment_keeps_essentials_and_strips_secrets() -> None:
    source_env = {
        "PATH": r"C:\Windows\System32",
        "SYSTEMROOT": r"C:\Windows",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
        "PATHEXT": ".COM;.EXE;.BAT",
        "USERPROFILE": r"C:\Users\runner",
        "APPDATA": r"C:\Users\runner\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\runner\AppData\Local",
        "PROGRAMDATA": r"C:\ProgramData",
        "WINDIR": r"C:\Windows",
        "GITHUB_TOKEN": "ghs_secret_value",
        "AWS_SECRET_ACCESS_KEY": "aws_secret_value",
    }
    sanitized = runner._inso_environment(source_env)
    for key in (
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "WINDIR",
    ):
        assert sanitized[key] == source_env[key]
    assert "GITHUB_TOKEN" not in sanitized
    assert "AWS_SECRET_ACCESS_KEY" not in sanitized
    assert sanitized["INSO_TELEMETRY_DISABLED"] == "1"


def test_windows_write_report_file_writes_atomically_and_creates_parents(
    tmp_path: Path,
) -> None:
    target = tmp_path / "nested" / "dir" / "report.json"
    with patch.object(report_files, "_is_windows", return_value=True):
        written = report_files.write_report_file(
            target,
            '{"ok": true}\n',
            environ={"GITHUB_ACTIONS": "false"},
        )
    assert written == target.resolve()
    assert target.read_text(encoding="utf-8") == '{"ok": true}\n'
    assert not list(target.parent.glob(".insomnia-report-*"))


def test_windows_write_report_file_rejects_symlinks_when_restricted(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    link_parent = workspace / "linked"
    link_parent.symlink_to(outside)

    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_WORKSPACE": str(workspace),
        "RUNNER_TEMP": str(tmp_path),
    }

    with (
        patch.object(report_files, "_is_windows", return_value=True),
        pytest.raises(ValueError, match="symlink"),
    ):
        report_files.write_report_file(link_parent / "report.json", "x", environ=env)

    real_file = outside / "real.json"
    real_file.write_text("old", encoding="utf-8")
    link_file = workspace / "link.json"
    link_file.symlink_to(real_file)

    with (
        patch.object(report_files, "_is_windows", return_value=True),
        pytest.raises(ValueError, match="symlink|below"),
    ):
        report_files.write_report_file(link_file, "new", environ=env)
    assert real_file.read_text(encoding="utf-8") == "old"


def test_windows_job_object_terminates_tree_without_taskkill() -> None:
    fake_kernel32 = MagicMock()
    fake_kernel32.CreateJobObjectW.return_value = 9001
    fake_kernel32.SetInformationJobObject.return_value = 1
    fake_kernel32.AssignProcessToJobObject.return_value = 1
    fake_kernel32.TerminateJobObject.return_value = 1
    fake_kernel32.CloseHandle.return_value = 1

    proc = MagicMock(spec=subprocess.Popen)
    proc.pid = 5150
    proc._handle = 777

    with (
        patch.object(runner, "_is_windows", return_value=True),
        patch.object(runner, "_win32_kernel32", return_value=fake_kernel32),
        patch.object(runner.subprocess, "run") as run_mock,
    ):
        job = runner._attach_windows_job(proc)
        assert job == 9001
        fake_kernel32.AssignProcessToJobObject.assert_called_once_with(9001, 777)
        runner._terminate_process(proc)
        runner._terminate_process(proc)
        runner._release_windows_job(proc)

    fake_kernel32.TerminateJobObject.assert_called_once_with(9001, 1)
    fake_kernel32.CloseHandle.assert_called_once_with(9001)
    run_mock.assert_not_called()
    proc.kill.assert_not_called()


def test_windows_write_report_file_rejects_swapped_parent_directory(
    tmp_path: Path,
) -> None:
    target_dir = tmp_path / "reports"
    target_dir.mkdir()
    moved_dir = tmp_path / "reports-old"
    target = target_dir / "report.json"
    decoy_temp: Path | None = None

    original_validate = report_files.validate_destination
    calls = 0

    def swap_parent(path, **kwargs):
        nonlocal calls, decoy_temp
        calls += 1
        result = original_validate(path, **kwargs)
        if calls == 2:
            existing = list(target_dir.glob(".insomnia-report-*"))
            assert len(existing) == 1
            target_dir.rename(moved_dir)
            target_dir.mkdir()
            decoy_temp = target_dir / existing[0].name
            decoy_temp.write_text("unrelated", encoding="utf-8")
        return result

    with (
        patch.object(report_files, "_is_windows", return_value=True),
        patch.object(report_files, "validate_destination", side_effect=swap_parent),
        pytest.raises(ValueError, match="parent changed"),
    ):
        report_files.write_report_file(
            target,
            '{"ok": true}\n',
            environ={"GITHUB_ACTIONS": "false"},
        )

    assert not target.exists()
    assert decoy_temp is not None
    assert decoy_temp.read_text(encoding="utf-8") == "unrelated"
