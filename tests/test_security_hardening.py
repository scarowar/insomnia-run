"""Regression tests for native report safety, argv hardening, and runner env."""

import json
import os
import subprocess
import sys
import threading
from unittest.mock import patch

import pytest

from insomnia_run import engine, runner
from insomnia_run.models import (
    InsoCollectionOptions,
    InsoTestOptions,
    RunType,
)
from insomnia_run.privacy import Redactor
from insomnia_run.runner import InsoRunner


def _make_native_payload() -> str:
    return json.dumps(
        {
            "type": "collection",
            "executions": [],
            "results": [],
        }
    )


def test_native_report_rejects_fifo_without_blocking(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO not supported on this platform")
    fifo = tmp_path / "native.json"
    os.mkfifo(fifo)
    options = InsoCollectionOptions(working_dir=str(tmp_path))
    holder: list[object] = []

    def _run() -> None:
        holder.append(InsoRunner._native_report(fifo, options))

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=2.0)

    assert not worker.is_alive()
    assert len(holder) == 1
    report = holder[0]
    assert report.complete is False
    assert report.run_error is not None
    assert report.run_error.kind == "protocol"


def test_native_report_rejects_symlink_and_broken_symlink(tmp_path):
    target = tmp_path / "secret.json"
    target.write_text(_make_native_payload(), encoding="utf-8")
    link = tmp_path / "native.json"
    link.symlink_to(target)
    options = InsoCollectionOptions(working_dir=str(tmp_path))
    cp = subprocess.CompletedProcess(args=["inso"], returncode=0, stdout="", stderr="")
    instance = InsoRunner()

    report_live = instance._completed_report(cp, options, RunType.COLLECTION, link)
    assert report_live.complete is False
    assert report_live.run_error is not None
    assert report_live.run_error.kind == "protocol"

    link.unlink()
    link.symlink_to(tmp_path / "does-not-exist.json")
    report_broken = instance._completed_report(cp, options, RunType.COLLECTION, link)
    assert report_broken.complete is False
    assert report_broken.run_error is not None
    assert report_broken.run_error.kind == "protocol"


def test_native_report_rejects_directory(tmp_path):
    native_dir = tmp_path / "native.json"
    native_dir.mkdir()
    options = InsoCollectionOptions(working_dir=str(tmp_path))

    report = InsoRunner._native_report(native_dir, options)

    assert report.complete is False
    assert report.run_error is not None
    assert report.run_error.kind == "protocol"


def test_native_report_rejects_oversized_file(tmp_path, monkeypatch):
    native_file = tmp_path / "native.json"
    native_file.write_text(_make_native_payload(), encoding="utf-8")
    monkeypatch.setattr(runner, "_MAX_NATIVE_REPORT_BYTES", 8)
    options = InsoCollectionOptions(working_dir=str(tmp_path))

    report = InsoRunner._native_report(native_file, options)

    assert report.complete is False
    assert report.run_error is not None
    assert report.run_error.kind == "protocol"


def test_native_report_rejects_other_owner(tmp_path, monkeypatch):
    native_file = tmp_path / "native.json"
    native_file.write_text(_make_native_payload(), encoding="utf-8")
    options = InsoCollectionOptions(working_dir=str(tmp_path))
    real_fstat = os.fstat

    class _OtherOwnerStat:
        def __init__(self, wrapped):
            self._wrapped = wrapped
            self.st_mode = wrapped.st_mode
            self.st_size = wrapped.st_size
            self.st_uid = os.getuid() + 1

    if not hasattr(os, "getuid"):
        pytest.skip("getuid not supported on this platform")
    monkeypatch.setattr(os, "fstat", lambda fd: _OtherOwnerStat(real_fstat(fd)))

    report = InsoRunner._native_report(native_file, options)

    assert report.complete is False
    assert report.run_error is not None
    assert report.run_error.kind == "protocol"


def test_output_limit_error_tracks_fresh_native_report_ownership(tmp_path, monkeypatch):
    native_file = tmp_path / "native.json"
    native_file.write_text("{}", encoding="utf-8")
    options = InsoCollectionOptions(working_dir=str(tmp_path))
    instance = InsoRunner()
    monkeypatch.setattr(
        instance,
        "_run_command",
        lambda *_a, **_kw: (_ for _ in ()).throw(runner._OutputLimitError()),
    )

    report = instance._execute(["inso"], options, RunType.COLLECTION, native_file)

    assert report.run_error is not None
    assert instance.consume_fresh_report(report) is True


def test_leading_dash_long_flags_use_equals_syntax():
    cmd: list[str] = []
    options = InsoCollectionOptions(
        working_dir="-dashdir",
        environment="--help",
        request_name_pattern="-pat",
        item=["-req1", "req2"],
        globals="-globals",
        env_var=["-key=val", "PLAIN=ok"],
        data_folders=["-folder", "/safe"],
    )
    base = InsoRunner._base_cmd(RunType.COLLECTION, options.working_dir)
    assert base[:4] == ["inso", "run", "collection", "--workingDir=-dashdir"]

    InsoRunner._apply_common_options(cmd, options)
    InsoRunner._apply_collection_options(cmd, options)

    assert "--env=--help" in cmd
    assert "--requestNamePattern=-pat" in cmd
    assert "--item=-req1" in cmd
    assert "--item" in cmd
    assert "req2" in cmd
    assert "--globals=-globals" in cmd
    assert "--env-var=-key=val" in cmd
    assert "--env-var" in cmd
    assert "PLAIN=ok" in cmd
    assert "--dataFolders=-folder" in cmd
    assert "--dataFolders" in cmd
    assert "/safe" in cmd


def test_execute_run_forwards_environ_to_inso_child(tmp_path, monkeypatch):
    fake_inso = tmp_path / "inso"
    fake_inso.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "print('1..1')\n"
        "assert os.environ.get('HTTPS_PROXY') == 'http://custom.proxy:8080'\n"
        "print('ok 1 - env forwarded')\n",
        encoding="utf-8",
    )
    fake_inso.chmod(0o755)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    custom_env = {
        "PATH": str(tmp_path),
        "HTTPS_PROXY": "http://custom.proxy:8080",
    }

    outcome = engine.execute_run(
        InsoTestOptions(working_dir="fixture"),
        engine.ReportOptions(),
        verified_version="12.2.0",
        emit_markdown=False,
        environ=custom_env,
    )

    assert outcome.exit_code == 0


def test_execution_error_message_redacts_proxy_and_reuses_redactor():
    env = {"HTTPS_PROXY": "http://envuser:envsecret@proxy.example.test:8080"}
    options = InsoCollectionOptions(
        working_dir=".",
        http_proxy="http://optuser:optsecret@proxy.example.test:8080",
        https_proxy="http://httpsuser:httpssecret@proxy.example.test:8080",
    )
    cp = subprocess.CompletedProcess(
        args=["inso"],
        returncode=1,
        stdout="",
        stderr="proxy failed: envsecret optsecret httpssecret",
    )
    instance = InsoRunner(environ=env)

    msg = instance._execution_error_message(cp, options)
    assert "envsecret" not in msg
    assert "optsecret" not in msg
    assert "httpssecret" not in msg

    covered_redactor = Redactor(
        values=[
            "envuser",
            "envsecret",
            "optuser",
            "optsecret",
            "httpsuser",
            "httpssecret",
        ]
    )
    covered_runner = InsoRunner(redactor=covered_redactor, environ=env)
    with patch("insomnia_run.runner.Redactor") as redactor_cls:
        msg2 = covered_runner._execution_error_message(cp, options)
        redactor_cls.assert_not_called()
    assert "envsecret" not in msg2
