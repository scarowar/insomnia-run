"""Regression tests for installer safety, macOS /tmp anchoring, and action.yml."""

import argparse
import errno
import hashlib
import os
from pathlib import Path
import subprocess
import sys

import json

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_release
import runtime_bundle
import verify_inso_release

ROOT = Path(__file__).resolve().parents[1]
_CACHE_DIR_NAME = "cache"
_BINARY_CONTENT = b"verified-inso-bytes"


def _load_step(name: str) -> dict:
    action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    for step in action["runs"]["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(f"Step not found: {name}")


def _run_bash_step(step: dict, tmp_path: Path, **overrides: str):
    output = tmp_path / "output"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(tmp_path),
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
        "ACTION_PATH": str(ROOT),
        "PYTHON_BIN": sys.executable,
        **overrides,
    }
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


@pytest.mark.parametrize("kind", ["symlink", "dir", "fifo"])
def test_legacy_archive_non_regular_fails_closed_without_network_or_unlink(
    tmp_path, monkeypatch, kind
):
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("FIFO not supported on this platform")
    runner = tmp_path / "runner"
    cache_dir = runner / _CACHE_DIR_NAME
    cache_dir.mkdir(parents=True)
    archive = cache_dir / "archive"
    if kind == "symlink":
        target = tmp_path / "outside"
        target.write_bytes(b"outside")
        archive.symlink_to(target)
    elif kind == "dir":
        archive.mkdir()
    else:
        os.mkfifo(archive)

    called: list[bool] = []
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(
        verify_inso_release,
        "_download_and_stage_binary",
        lambda *_a, **_kw: called.append(True),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=runner / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )

    with pytest.raises(ValueError, match="regular file"):
        verify_inso_release._install_cached_release(
            args,
            "https://example.invalid/inso.tar.xz",
            "a" * 64,
            binary_digest="b" * 64,
        )

    assert called == []
    assert archive.exists() or archive.is_symlink()


def test_run_verify_file_checks_owner_mode_digest_and_symlink(tmp_path, monkeypatch):
    runner = tmp_path / "runner"
    cache_dir = runner / _CACHE_DIR_NAME
    bin_dir = runner / "bin"
    cache_dir.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    binary = bin_dir / "inso"
    binary.write_bytes(_BINARY_CONTENT)
    binary.chmod(0o700)
    digest = hashlib.sha256(_BINARY_CONTENT).hexdigest()
    manifest_path = tmp_path / "inso-checksums.json"
    manifest_path.write_text(
        json.dumps(
            {
                "inso-linux-x64-13.3.1.tar.xz": "a" * 64,
                "inso-linux-x64-13.3.1.bin": digest,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(verify_inso_release, "MANIFEST", manifest_path)
    parser = verify_inso_release._build_parser()

    good_args = argparse.Namespace(
        asset="inso-linux-x64-13.3.1.tar.xz",
        inso_sha256="",
        inso_archive="",
        cache_directory=cache_dir,
        verify_file=binary,
    )
    verify_inso_release._run_verify_file(good_args, parser, "13.3.1")

    binary.chmod(0o777)
    with pytest.raises(SystemExit) as mode_exc:
        verify_inso_release._run_verify_file(good_args, parser, "13.3.1")
    assert mode_exc.value.code == 1

    binary.chmod(0o700)
    if hasattr(os, "getuid"):
        import stat

        real_fstat = os.fstat

        class _ForeignStat:
            def __init__(self, wrapped):
                self.st_mode = wrapped.st_mode
                self.st_uid = os.getuid() + 1

        def _fake_fstat(fd):
            result = real_fstat(fd)
            return _ForeignStat(result) if stat.S_ISREG(result.st_mode) else result

        def _unexpected_sha256(*_args, **_kwargs):
            raise AssertionError("owner check must fail before hashing")

        monkeypatch.setattr(os, "fstat", _fake_fstat)
        monkeypatch.setattr(hashlib, "sha256", _unexpected_sha256)
        with pytest.raises(SystemExit) as owner_exc:
            verify_inso_release._run_verify_file(good_args, parser, "13.3.1")
        assert owner_exc.value.code == 1
        monkeypatch.undo()
        monkeypatch.setenv("RUNNER_TEMP", str(runner))
        monkeypatch.setattr(verify_inso_release, "MANIFEST", manifest_path)

    real_binary = bin_dir / "real-inso"
    real_binary.write_bytes(_BINARY_CONTENT)
    real_binary.chmod(0o700)
    binary.unlink()
    binary.symlink_to(real_binary)
    with pytest.raises(OSError) as symlink_exc:
        verify_inso_release._run_verify_file(good_args, parser, "13.3.1")
    assert symlink_exc.value.errno == errno.ELOOP
    binary.unlink()

    binary.write_bytes(b"tampered")
    binary.chmod(0o700)
    with pytest.raises(SystemExit) as sha_exc:
        verify_inso_release._run_verify_file(good_args, parser, "13.3.1")
    assert sha_exc.value.code == 1


@pytest.mark.parametrize("system_tmp", ["/tmp", "/var/tmp"])
def test_darwin_directory_anchor_resolves_tmp_alias(tmp_path, monkeypatch, system_tmp):
    user_temp = tmp_path / "var-folders-t"
    user_temp.mkdir()
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.setattr(runtime_bundle.sys, "platform", "darwin")
    monkeypatch.setattr(runtime_bundle.tempfile, "gettempdir", lambda: str(user_temp))

    root, relative, temporary_anchor = runtime_bundle._directory_anchor(
        Path(f"{system_tmp}/example-dir")
    )

    assert root == Path(system_tmp).resolve(strict=True)
    assert relative == Path("example-dir")
    assert temporary_anchor is True


def test_darwin_directory_anchor_prefers_runner_temp_over_system_tmp(
    tmp_path, monkeypatch
):
    runner_temp = Path("/tmp") / f"runner-{tmp_path.name}"
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setattr(runtime_bundle.sys, "platform", "darwin")
    original_resolve = Path.resolve

    def _fake_resolve(self, *args, **kwargs):
        if self == runner_temp:
            return runner_temp
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)
    root, relative, temporary_anchor = runtime_bundle._directory_anchor(
        runner_temp / "cache"
    )
    assert root == runner_temp
    assert relative == Path("cache")
    assert temporary_anchor is True


def test_darwin_directory_anchor_prefers_var_tmp_over_var_parent(monkeypatch):
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.setattr(runtime_bundle.sys, "platform", "darwin")
    monkeypatch.setattr(
        runtime_bundle.tempfile, "gettempdir", lambda: "/var/folders/ab/cd/T"
    )
    original_resolve = Path.resolve

    def _fake_resolve(self, *args, **kwargs):
        text = str(self)
        if text == "/var" or text.startswith("/var/"):
            return Path("/private" + text)
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _fake_resolve)
    root, relative, temporary_anchor = runtime_bundle._directory_anchor(
        Path("/var/tmp/foo")
    )
    assert root == Path("/private/var/tmp")
    assert relative == Path("foo")
    assert temporary_anchor is True


def test_open_directory_rejects_writable_or_symlink_below_runner_temp(
    tmp_path, monkeypatch
):
    safe = tmp_path / "safe"
    shared = safe / "shared"
    tmp_dir = shared / "tmp"
    tmp_dir.mkdir(parents=True)
    safe.chmod(0o700)
    shared.chmod(0o700)
    tmp_dir.chmod(0o700)
    monkeypatch.setenv("RUNNER_TEMP", str(safe))
    monkeypatch.setattr(runtime_bundle.tempfile, "gettempdir", lambda: str(tmp_dir))

    with runtime_bundle.open_directory(tmp_dir / "work", create=True):
        pass

    shared.chmod(0o777)
    try:
        with (
            pytest.raises(ValueError, match="writable"),
            runtime_bundle.open_directory(tmp_dir / "work"),
        ):
            pass
    finally:
        shared.chmod(0o700)

    target = tmp_path / "target"
    target_tmp = target / "tmp"
    target_tmp.mkdir(parents=True)
    target.chmod(0o700)
    target_tmp.chmod(0o700)
    link_shared = safe / "link_shared"
    link_shared.symlink_to(target)
    monkeypatch.setattr(
        runtime_bundle.tempfile, "gettempdir", lambda: str(link_shared / "tmp")
    )
    with pytest.raises(OSError), runtime_bundle.open_directory(link_shared / "tmp"):
        pass


@pytest.mark.parametrize(
    ("var_name", "expected_msg"),
    [
        ("CACHE_INSO", "cache-inso must be true or false"),
        ("PR_COMMENT", "pr-comment must be true or false"),
        ("FAIL_ON_ERROR", "fail-on-error must be true or false"),
    ],
)
def test_check_uv_validates_all_boolean_inputs(tmp_path, var_name, expected_msg):
    step = _load_step("Check uv")
    env = {
        "INSOMNIA_RUN_UV_VERSION": "0.13.1",
        "OFFLINE_INSTALL": "false",
        "CACHE_INSO": "true",
        "PR_COMMENT": "false",
        "FAIL_ON_ERROR": "true",
        "PYTHON_VERSION": "system",
        "RUNTIME_BUNDLE": "",
        "RUNTIME_BUNDLE_SHA256": "",
    }
    env[var_name] = "typo"
    result = _run_bash_step(step, tmp_path, **env)
    assert result.returncode != 0
    assert expected_msg in result.stdout

    env[var_name] = " false"
    ws_result = _run_bash_step(step, tmp_path, **env)
    assert ws_result.returncode != 0
    assert expected_msg in ws_result.stdout


def test_check_uv_accepts_boolean_case_variants(tmp_path):
    step = _load_step("Check uv")
    result = _run_bash_step(
        step,
        tmp_path,
        INSOMNIA_RUN_UV_VERSION="0.13.1",
        OFFLINE_INSTALL="false",
        CACHE_INSO="True",
        PR_COMMENT="FALSE",
        FAIL_ON_ERROR="True",
        PYTHON_VERSION="system",
        RUNTIME_BUNDLE="",
        RUNTIME_BUNDLE_SHA256="",
    )
    assert result.returncode == 0, result.stderr


def test_check_for_failures_empty_exit_code_message(tmp_path):
    step = _load_step("Check for Failures")
    result = _run_bash_step(step, tmp_path, EXIT_CODE="", FAIL_ON_ERROR="true")
    assert result.returncode == 1
    assert "(exit code )" not in result.stdout
    assert "failed before producing a result" in result.stdout


@pytest.mark.parametrize(
    "version_text",
    ["13.3.1.2", "Warning: node 13.3.1 deprecated\n12.6.0"],
)
def test_detect_inso_version_regex_is_anchored(tmp_path, version_text):
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text(f"#!/bin/bash\nprintf '{version_text}\\n'\n", encoding="utf-8")
    inso.chmod(0o755)
    step = _load_step("Detect Inso CLI")
    result = _run_bash_step(
        step,
        tmp_path,
        PATH=f"{fake_bin}:/usr/bin:/bin",
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="",
    )
    assert result.returncode == 0, result.stderr
    assert "found=false" in (tmp_path / "output").read_text(encoding="utf-8")


def test_detect_inso_skips_unverified_path_binary_when_sha_set(tmp_path):
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/bash\nprintf '13.3.1\\n'\n", encoding="utf-8")
    inso.chmod(0o755)
    step = _load_step("Detect Inso CLI")
    result = _run_bash_step(
        step,
        tmp_path,
        PATH=f"{fake_bin}:/usr/bin:/bin",
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="a" * 64,
    )
    assert result.returncode == 0, result.stderr
    assert "found=false" in (tmp_path / "output").read_text(encoding="utf-8")


def test_install_inso_decouples_runtime_bundle_token_and_trims_crlf(tmp_path):
    capture = tmp_path / "captured.txt"
    action_dir = tmp_path / "action"
    scripts_dir = action_dir / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "verify_inso_release.py").write_text(
        "import os, pathlib, sys\n"
        f"pathlib.Path({str(capture)!r}).write_text("
        "os.environ.get('INSOMNIA_RUN_DOWNLOAD_TOKEN', '') + '\\n' + '\\n'.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    step = _load_step("Install Inso CLI")
    result = _run_bash_step(
        step,
        tmp_path,
        ACTION_PATH=str(action_dir),
        INSO_VERSION="13.3.1",
        INSO_SHA256="",
        INSO_ARCHIVE="",
        INSO_ASSET="inso-linux-x64-13.3.1.tar.xz",
        OFFLINE_INSTALL="false",
        CUSTOM_DOWNLOAD_TOKEN="corp-bundle-token",
        CUSTOM_DOWNLOAD_ORIGIN="https://mirror.corp",
        RUNTIME_BUNDLE="https://mirror.corp/runtime.tar.gz",
        DOWNLOAD_ORIGINS="  https://mirror.corp\r\n\r\nhttps://cdn.corp  \r\n",
        PUBLIC_DOWNLOAD_TOKEN="public-gh-token",
    )
    assert result.returncode == 0, result.stderr
    captured = capture.read_text(encoding="utf-8").splitlines()
    assert captured[0] == "public-gh-token"
    flag_pairs = set(zip(captured, captured[1:]))
    assert ("--download-token-origin", "https://github.com") in flag_pairs
    assert ("--download-origin", "https://mirror.corp") in flag_pairs
    assert ("--download-origin", "https://cdn.corp") in flag_pairs
    assert all(not line.endswith("\r") for line in captured)


def test_install_runtime_retains_venv_parent_without_rmdir():
    step = _load_step("Install insomnia-run")
    assert "rmdir" not in step["run"]
    assert "INSOMNIA_RUN_VENV" not in step["env"]


@pytest.mark.parametrize(
    "version_text",
    ["13.3.1 ", " 13.3.1", "13.3.1\r\n", "13.3.1\r\n\r\n", "inso 13.3.1"],
)
def test_detect_and_verify_inso_trim_version_line(tmp_path, version_text):
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text(f"#!/bin/bash\nprintf '{version_text}\\n'\n", encoding="utf-8")
    inso.chmod(0o755)
    detect_dir = tmp_path / "detect"
    verify_dir = tmp_path / "verify"
    detect_dir.mkdir()
    verify_dir.mkdir()
    detect = _run_bash_step(
        _load_step("Detect Inso CLI"),
        detect_dir,
        PATH=f"{fake_bin}:/usr/bin:/bin",
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="",
    )
    assert detect.returncode == 0, detect.stderr
    assert "found=true" in (detect_dir / "output").read_text(encoding="utf-8")

    verify = _run_bash_step(
        _load_step("Verify Inso CLI"),
        verify_dir,
        PATH=f"{fake_bin}:/usr/bin:/bin",
        INSO_VERSION="13.3.1",
        USE_INSTALLED_INSO="false",
    )
    assert verify.returncode == 0, verify.stderr
    assert "version=13.3.1" in (verify_dir / "output").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/",
        "https://GITHUB.COM",
        "https://github.com:443",
        "https://github.com:0443",
        "https://github.com:",
    ],
)
def test_install_inso_keeps_custom_token_for_canonical_github_origins(tmp_path, origin):
    capture = tmp_path / "captured.txt"
    action_dir = tmp_path / "action"
    scripts_dir = action_dir / "scripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "verify_inso_release.py").write_text(
        "import os, pathlib\n"
        f"pathlib.Path({str(capture)!r}).write_text("
        "os.environ.get('INSOMNIA_RUN_DOWNLOAD_TOKEN', ''))\n",
        encoding="utf-8",
    )
    result = _run_bash_step(
        _load_step("Install Inso CLI"),
        tmp_path,
        ACTION_PATH=str(action_dir),
        INSO_VERSION="13.3.1",
        INSO_SHA256="",
        INSO_ARCHIVE="",
        INSO_ASSET="inso-linux-x64-13.3.1.tar.xz",
        OFFLINE_INSTALL="false",
        CUSTOM_DOWNLOAD_TOKEN="custom-gh-token",
        CUSTOM_DOWNLOAD_ORIGIN=origin,
        RUNTIME_BUNDLE="https://mirror.corp/runtime.tar.gz",
        DOWNLOAD_ORIGINS="",
        PUBLIC_DOWNLOAD_TOKEN="public-gh-token",
    )
    assert result.returncode == 0, result.stderr
    assert capture.read_text(encoding="utf-8") == "custom-gh-token"


def test_build_release_bundle_platform_rejects_deeply_nested_manifest(
    tmp_path, monkeypatch
):
    bundle = tmp_path / "bundle.tar.gz"
    bundle.write_bytes(b"stub")

    def _fake_extract(_bundle, _sha, destination):
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "manifest.json").write_bytes(b"[" * 32000 + b"]" * 32000)

    monkeypatch.setattr(runtime_bundle, "extract_verified", _fake_extract)
    with pytest.raises(ValueError, match=r"(not valid JSON|missing platform)"):
        build_release.bundle_platform(bundle, ROOT, bundle)


def test_build_release_bundle_platform_rejects_malformed_manifest(
    tmp_path, monkeypatch
):
    bundle = tmp_path / "bundle.tar.gz"
    bundle.write_bytes(b"stub")

    def _fake_extract(_bundle, _sha, destination):
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "manifest.json").write_text('{"other": 1}', encoding="utf-8")

    monkeypatch.setattr(runtime_bundle, "extract_verified", _fake_extract)
    with pytest.raises(ValueError, match="missing platform"):
        build_release.bundle_platform(bundle, ROOT, bundle)


def test_build_release_bundle_platform_rejects_huge_integer_manifest(
    tmp_path, monkeypatch
):
    bundle = tmp_path / "bundle.tar.gz"
    bundle.write_bytes(b"stub")

    def _fake_extract(_bundle, _sha, destination):
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "manifest.json").write_bytes(b'{"a": ' + b"9" * 5000 + b"}")

    monkeypatch.setattr(runtime_bundle, "extract_verified", _fake_extract)
    with pytest.raises(ValueError, match="Runtime bundle manifest is not valid JSON"):
        build_release.bundle_platform(bundle, ROOT, bundle)
