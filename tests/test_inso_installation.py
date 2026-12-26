"""Execute the composite installer against local, verified release archives."""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from urllib.error import HTTPError, URLError

import pytest
from http_fakes import ArchiveResponse
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from install_runtime import download_archive  # noqa: E402
import verify_inso_release as inso_installer  # noqa: E402

ACTION = yaml.safe_load((ROOT / "action.yml").read_text())
INSTALL = next(
    s["run"] for s in ACTION["runs"]["steps"] if s.get("name") == "Install Inso CLI"
)


@pytest.fixture
def installation(tmp_path):
    action_path = tmp_path / "action"
    scripts = action_path / "scripts"
    scripts.mkdir(parents=True)
    for name in ("verify_inso_release.py", "runtime_bundle.py", "install_runtime.py"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    source = tmp_path / "release.tar.xz"
    binary = b'#!/bin/bash\nprintf "13.3.1\\n"\n'
    with tarfile.open(source, "w:xz") as archive:
        member = tarfile.TarInfo("inso")
        member.size = len(binary)
        archive.addfile(member, io.BytesIO(binary))
    asset = "inso-linux-x64-13.3.1.tar.xz"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    (action_path / "inso-checksums.json").write_text(json.dumps({asset: digest}))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "ACTION_PATH": str(action_path),
        "PYTHON_BIN": sys.executable,
        "INSO_VERSION": "13.3.1",
        "INSO_ASSET": asset,
        "INSO_SHA256": digest,
        "INSO_ARCHIVE": str(source),
        "CUSTOM_DOWNLOAD_TOKEN": "",
        "CUSTOM_DOWNLOAD_ORIGIN": "",
        "PUBLIC_DOWNLOAD_TOKEN": "",
        "OFFLINE_INSTALL": "true",
    }

    def run(**updates):
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", INSTALL],
            env={**env, **updates},
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )

    return run, env


@pytest.mark.parametrize("offline", ["true", "false"], ids=["offline", "online"])
def test_cold_install_and_verified_cache_hit(installation, tmp_path, offline):
    run, _ = installation
    first = run()
    assert first.returncode == 0, first.stderr
    # A cache hit must not need the source archive again.
    (tmp_path / "release.tar.xz").unlink()
    second = run(OFFLINE_INSTALL=offline)
    assert second.returncode == 0, second.stderr
    binary = tmp_path / "insomnia-run-inso/bin/inso"
    assert subprocess.check_output([binary, "--version"], text=True) == "13.3.1\n"


def test_corrupt_cached_archive_fails_closed_and_preserves_previous_install(
    installation, tmp_path
):
    run, _ = installation
    assert run().returncode == 0
    cached = tmp_path / "insomnia-run-download/13.3.1/archive"
    cached.write_bytes(b"untrusted cache contents")
    second = run()
    assert second.returncode != 0
    assert "failed SHA-256" in second.stderr
    assert (
        subprocess.check_output([tmp_path / "insomnia-run-inso/bin/inso"], text=True)
        == "13.3.1\n"
    )


def test_online_install_replaces_corrupt_cached_archive(installation, tmp_path):
    run, _ = installation
    assert run().returncode == 0
    cached = tmp_path / "insomnia-run-download/13.3.1/archive"
    cached.write_bytes(b"untrusted cache contents")

    result = run(OFFLINE_INSTALL="false")

    assert result.returncode == 0, result.stderr
    assert cached.read_bytes() == (tmp_path / "release.tar.xz").read_bytes()
    assert (
        subprocess.check_output([tmp_path / "insomnia-run-inso/bin/inso"], text=True)
        == "13.3.1\n"
    )


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("install", [False, True], ids=["verify", "install"])
@pytest.mark.parametrize("replacement_valid", [False, True])
def test_corrupt_inso_cache_fetches_once_only_when_online(
    tmp_path, monkeypatch, capsys, offline, install, replacement_valid
):
    source = tmp_path / "source.tar.xz"
    binary = b"#!/bin/sh\nprintf '13.3.1\\n'\n"
    with tarfile.open(source, "w:xz") as archive:
        member = tarfile.TarInfo("inso")
        member.size = len(binary)
        archive.addfile(member, io.BytesIO(binary))
    trusted = source.read_bytes()
    digest = hashlib.sha256(trusted).hexdigest()
    manifest = tmp_path / "checksums.json"
    manifest.write_text("{}")
    monkeypatch.setattr(inso_installer, "MANIFEST", manifest)
    cached = tmp_path / "cache" / "archive"
    cached.parent.mkdir()
    cached.write_bytes(b"corrupt cache")
    destination = tmp_path / "bin"
    destination.mkdir()
    previous = destination / "inso"
    previous.write_bytes(b"previous install")
    location = "https://api.github.com/repos/owner/repo/releases/assets/7"
    args = [
        "verify_inso_release.py",
        "--asset",
        "inso-linux-x64-13.3.1.tar.xz",
        "--inso-sha256",
        digest,
        "--inso-archive",
        location,
        "--cache-directory",
        str(cached.parent),
    ]
    if install:
        args.extend(["--install-dir", str(destination)])
    if offline:
        args.append("--offline-install")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.delenv("INSOMNIA_RUN_DOWNLOAD_TOKEN", raising=False)
    monkeypatch.setattr(sys, "argv", args)
    requests = []

    class Opener:
        def open(self, request, timeout):
            assert not offline, "offline verification attempted network access"
            assert not requests, "corrupt replacement caused another fetch"
            assert request.full_url == location
            assert cached.read_bytes() == b"corrupt cache"
            requests.append(request)
            return ArchiveResponse(trusted if replacement_valid else b"bad download")

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    if offline or not replacement_valid:
        with pytest.raises(SystemExit) as error:
            inso_installer.main()
        assert error.value.code == 1
        assert "failed SHA-256" in capsys.readouterr().err
        assert previous.read_bytes() == b"previous install"
    else:
        inso_installer.main()
        assert cached.read_bytes() == trusted
        assert previous.read_bytes() == (binary if install else b"previous install")
    assert len(requests) == (0 if offline else 1)
    if offline or not replacement_valid:
        assert cached.read_bytes() == b"corrupt cache"


@pytest.mark.parametrize("redirect", [False, True], ids=["stream", "redirect"])
def test_github_asset_api_downloads_binary_with_origin_scoped_auth(
    tmp_path, monkeypatch, redirect
):
    location = "https://api.github.com/repos/owner/repo/releases/assets/7"
    cdn = "https://release-assets.githubusercontent.com/archive"
    token = "test-" + "download-credential"
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            if len(requests) == 1:
                assert request.full_url == location
                assert request.get_header("Authorization") == "Bearer " + token
                if request.get_header("Accept") != "application/octet-stream":
                    return ArchiveResponse(b'{"id":7,"name":"archive.tar.xz"}')
                if redirect:
                    raise HTTPError(
                        location, 302, "Found", {"Location": cdn}, io.BytesIO()
                    )
            else:
                assert len(requests) == 2
                assert request.full_url == cdn
                assert request.get_header("Authorization") is None
            return ArchiveResponse(b"binary archive")

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    cached = tmp_path / "archive"
    download_archive(location, cached, token=token, origin="https://api.github.com")

    assert cached.read_bytes() == b"binary archive"
    assert len(requests) == (2 if redirect else 1)


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_online_cache_recovery_does_not_remove_nonregular_inputs(
    tmp_path, monkeypatch, kind
):
    original = tmp_path / "original"
    original.write_bytes(b"untrusted contents")
    cached = tmp_path / "cache" / "archive"
    cached.parent.mkdir()
    if kind == "symlink":
        cached.symlink_to(original)
    else:
        cached.mkdir()
    manifest = tmp_path / "checksums.json"
    manifest.write_text("{}")
    monkeypatch.setattr(inso_installer, "MANIFEST", manifest)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            "inso-linux-x64-13.3.1.tar.xz",
            "--inso-sha256",
            "a" * 64,
            "--cache-directory",
            str(cached.parent),
        ],
    )

    def forbidden(*args, **kwargs):
        pytest.fail("nonregular cache triggered network access")

    monkeypatch.setattr("install_runtime.build_opener", forbidden)
    with pytest.raises(SystemExit) as error:
        inso_installer.main()

    assert error.value.code == 1
    assert cached.is_symlink() if kind == "symlink" else cached.is_dir()
    assert original.read_bytes() == b"untrusted contents"


def test_tampered_download_is_rejected_before_extraction(installation, tmp_path):
    run, _ = installation
    (tmp_path / "release.tar.xz").write_bytes(b"tampered release")
    result = run()
    assert result.returncode != 0
    assert "failed SHA-256" in result.stderr
    assert not (tmp_path / "insomnia-run-inso/bin/inso").exists()
    assert not list((tmp_path / "insomnia-run-inso/bin").glob(".inso-*"))


def test_unbundled_version_uses_only_explicit_digest(installation, tmp_path):
    run, _ = installation
    (tmp_path / "action/inso-checksums.json").write_text("{}")
    result = run()
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "insomnia-run-release.json").exists()


def test_missing_digest_stops_before_copying_or_downloading(installation, tmp_path):
    run, _ = installation
    (tmp_path / "action/inso-checksums.json").write_text("{}")
    result = run(INSO_SHA256="")
    assert result.returncode != 0
    assert "inso-sha256" in result.stderr
    assert not (tmp_path / "insomnia-run-download").exists()


@pytest.mark.parametrize(
    "step_name", ["Validate Inso Version", "Resolve Inso archive identity"]
)
@pytest.mark.parametrize(
    "payload",
    [
        "invalid\n::warning::INJECTED",
        "invalid\r::error::INJECTED",
        "%0A::notice::INJECTED",
    ],
)
def test_invalid_version_is_not_echoed_as_a_workflow_command(
    installation, tmp_path, step_name, payload
):
    _, env = installation
    step = next(
        step for step in ACTION["runs"]["steps"] if step.get("name") == step_name
    )
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        env={
            **env,
            "INSO_VERSION": payload,
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
        },
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode != 0
    assert "Invalid Inso" in result.stdout + result.stderr
    assert "INJECTED" not in result.stdout + result.stderr


@pytest.mark.parametrize("status", [403, 429, 401, 404, "disconnect"])
def test_release_download_errors_are_not_retried(tmp_path, monkeypatch, status):
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request.full_url)
            if status == "disconnect":
                raise URLError("private network detail")
            raise HTTPError(
                request.full_url,
                status,
                "private HTTP body",
                {},
                io.BytesIO(b"private"),
            )

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    with pytest.raises(ValueError) as error:
        download_archive(
            "https://github.com/Kong/insomnia/releases/download/core%4013.3.1/inso.tar.xz",
            tmp_path / "archive",
        )
    assert len(requests) == 1
    assert "private" not in str(error.value)
    if status != "disconnect":
        assert f"HTTP {status}" in str(error.value)
        assert "not retried" in str(error.value)
    assert not (tmp_path / "archive").exists()


@pytest.mark.parametrize("relative", ["insomnia-run-download", "insomnia-run-inso"])
def test_composite_installer_rejects_symlink_escape(installation, tmp_path, relative):
    run, _ = installation
    external = tmp_path / "external"
    external.mkdir()
    runner = tmp_path / "runner"
    runner.mkdir()
    (runner / relative).symlink_to(external)
    result = run(RUNNER_TEMP=str(runner))
    assert result.returncode != 0
    assert "inside RUNNER_TEMP" in result.stderr
    assert not list(external.iterdir())


def test_custom_archive_forces_install_despite_matching_preinstalled_binary(
    installation, tmp_path
):
    _, env = installation
    preinstalled = tmp_path / "bin/inso"
    preinstalled.write_text('#!/bin/bash\nprintf "13.3.1\\n"\n')
    preinstalled.chmod(0o755)
    output = tmp_path / "github-output"
    detect = next(
        s["run"] for s in ACTION["runs"]["steps"] if s.get("name") == "Detect Inso CLI"
    )
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", detect],
        env={**env, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text() == "found=false\n"


def test_verification_uses_current_preinstalled_binary_after_an_install(
    installation, tmp_path
):
    run, env = installation
    assert run().returncode == 0
    preinstalled = tmp_path / "bin/inso"
    preinstalled.write_text("#!/bin/bash\nprintf '12.2.0\\n'\n")
    preinstalled.chmod(0o755)
    verify = next(
        s["run"] for s in ACTION["runs"]["steps"] if s.get("name") == "Verify Inso CLI"
    )
    output = tmp_path / "verify-output"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", verify],
        env={
            **env,
            "INSO_VERSION": "12.2.0",
            "USE_INSTALLED_INSO": "false",
            "GITHUB_OUTPUT": str(output),
        },
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "12.2.0" in result.stdout
    assert output.read_text() == "version=12.2.0\n"


def _bundled_binary_env(tmp_path):
    action_path = tmp_path / "action"
    scripts = action_path / "scripts"
    scripts.mkdir(parents=True)
    for name in ("verify_inso_release.py", "runtime_bundle.py", "install_runtime.py"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
    binary = b'#!/bin/bash\nprintf "13.3.1\\n"\n'
    source = tmp_path / "release.tar.xz"
    with tarfile.open(source, "w:xz") as archive:
        member = tarfile.TarInfo("inso")
        member.size = len(binary)
        archive.addfile(member, io.BytesIO(binary))
    asset = "inso-linux-x64-13.3.1.tar.xz"
    archive_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    binary_digest = hashlib.sha256(binary).hexdigest()
    manifest = action_path / "inso-checksums.json"
    manifest.write_text(
        json.dumps(
            {
                asset: archive_digest,
                "inso-linux-x64-13.3.1.bin": binary_digest,
            }
        )
    )
    return action_path, source, binary, asset, archive_digest, binary_digest, manifest


def test_bundled_binary_cache_cold_install_and_offline_hit(tmp_path, monkeypatch):
    _, source, binary, asset, _, binary_digest, manifest = _bundled_binary_env(tmp_path)
    cache_dir = tmp_path / "insomnia-run-download" / "13.3.1"
    install_dir = tmp_path / "insomnia-run-inso" / "bin"
    monkeypatch.setattr(inso_installer, "MANIFEST", manifest)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.delenv("INSOMNIA_RUN_DOWNLOAD_TOKEN", raising=False)
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request.full_url)
            return ArchiveResponse(source.read_bytes())

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    args = [
        "verify_inso_release.py",
        "--asset",
        asset,
        "--cache-directory",
        str(cache_dir),
        "--install-dir",
        str(install_dir),
    ]
    monkeypatch.setattr(sys, "argv", args)
    inso_installer.main()

    assert len(requests) == 1
    assert (cache_dir / "inso").read_bytes() == binary
    assert not (cache_dir / "archive").exists()
    assert (install_dir / "inso").read_bytes() == binary
    assert ((install_dir / "inso").stat().st_mode & 0o777) == 0o700

    source.unlink()
    monkeypatch.setattr(sys, "argv", args + ["--offline-install"])
    inso_installer.main()
    assert len(requests) == 1
    assert (install_dir / "inso").read_bytes() == binary
    assert (
        hashlib.sha256((install_dir / "inso").read_bytes()).hexdigest() == binary_digest
    )


@pytest.mark.parametrize("offline", [False, True])
def test_corrupt_cached_binary_fails_offline_and_recovers_online(
    tmp_path, monkeypatch, capsys, offline
):
    _, source, binary, asset, _, _, manifest = _bundled_binary_env(tmp_path)
    cache_dir = tmp_path / "insomnia-run-download" / "13.3.1"
    cache_dir.mkdir(parents=True)
    cached_bin = cache_dir / "inso"
    cached_bin.write_bytes(b"corrupt")
    install_dir = tmp_path / "insomnia-run-inso" / "bin"
    install_dir.mkdir(parents=True)
    previous = install_dir / "inso"
    previous.write_bytes(b"previous-inso")
    monkeypatch.setattr(inso_installer, "MANIFEST", manifest)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    requests = []

    class Opener:
        def open(self, request, timeout):
            assert not offline
            requests.append(request.full_url)
            return ArchiveResponse(source.read_bytes())

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    args = [
        "verify_inso_release.py",
        "--asset",
        asset,
        "--cache-directory",
        str(cache_dir),
        "--install-dir",
        str(install_dir),
    ]
    if offline:
        args.append("--offline-install")
    monkeypatch.setattr(sys, "argv", args)
    if offline:
        with pytest.raises(SystemExit) as error:
            inso_installer.main()
        assert error.value.code == 1
        assert "SHA-256" in capsys.readouterr().err
        assert previous.read_bytes() == b"previous-inso"
        assert len(requests) == 0
    else:
        inso_installer.main()
        assert len(requests) == 1
        assert cached_bin.read_bytes() == binary
        assert previous.read_bytes() == binary


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_non_regular_cached_binary_fails_without_network(tmp_path, monkeypatch, kind):
    _, _, _, asset, _, _, manifest = _bundled_binary_env(tmp_path)
    cache_dir = tmp_path / "insomnia-run-download" / "13.3.1"
    cache_dir.mkdir(parents=True)
    cached_bin = cache_dir / "inso"
    if kind == "symlink":
        other = tmp_path / "other"
        other.write_bytes(b"other")
        cached_bin.symlink_to(other)
    else:
        cached_bin.mkdir()
    monkeypatch.setattr(inso_installer, "MANIFEST", manifest)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(
        "install_runtime.build_opener",
        lambda handler: pytest.fail("must not access network"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            asset,
            "--cache-directory",
            str(cache_dir),
            "--install-dir",
            str(tmp_path / "insomnia-run-inso" / "bin"),
        ],
    )
    with pytest.raises(SystemExit) as error:
        inso_installer.main()
    assert error.value.code == 1


def test_extracted_binary_digest_mismatch_rejects_before_commit(
    tmp_path, monkeypatch, capsys
):
    _, source, _, asset, archive_digest, _, manifest = _bundled_binary_env(tmp_path)
    manifest.write_text(
        json.dumps({asset: archive_digest, "inso-linux-x64-13.3.1.bin": "0" * 64})
    )
    cache_dir = tmp_path / "insomnia-run-download" / "13.3.1"
    install_dir = tmp_path / "insomnia-run-inso" / "bin"
    monkeypatch.setattr(inso_installer, "MANIFEST", manifest)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))

    class Opener:
        def open(self, request, timeout):
            return ArchiveResponse(source.read_bytes())

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            asset,
            "--cache-directory",
            str(cache_dir),
            "--install-dir",
            str(install_dir),
        ],
    )
    with pytest.raises(SystemExit) as error:
        inso_installer.main()
    assert error.value.code == 1
    assert "SHA-256" in capsys.readouterr().err
    assert not (cache_dir / "inso").exists()
    assert not (install_dir / "inso").exists()


def test_reuse_marker_record_check_and_invalidation(tmp_path, monkeypatch):
    install_dir = tmp_path / "insomnia-run-inso" / "bin"
    install_dir.mkdir(parents=True)
    binary = install_dir / "inso"
    binary.write_bytes(b"#!/bin/sh\necho 13.3.1\n")
    binary.chmod(0o700)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))

    def call(*extra):
        monkeypatch.setattr(sys, "argv", ["verify_inso_release.py", *extra])
        try:
            inso_installer.main()
            return 0
        except SystemExit as exc:
            return exc.code

    assert (
        call(
            "--record-reuse",
            "--inso-version",
            "13.3.1",
            "--install-dir",
            str(install_dir),
        )
        == 0
    )
    marker = install_dir.parent / ".verified-official"
    assert (marker.stat().st_mode & 0o777) == 0o600
    assert (
        call(
            "--check-reuse",
            "--inso-version",
            "13.3.1",
            "--install-dir",
            str(install_dir),
        )
        == 0
    )
    assert (
        call(
            "--check-reuse",
            "--inso-version",
            "13.2.0",
            "--install-dir",
            str(install_dir),
        )
        == 1
    )
    binary.write_bytes(b"#!/bin/sh\necho 13.3.1-modified\n")
    binary.chmod(0o700)
    assert (
        call(
            "--check-reuse",
            "--inso-version",
            "13.3.1",
            "--install-dir",
            str(install_dir),
        )
        == 1
    )
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir()
    try:
        assert (
            call(
                "--record-reuse",
                "--inso-version",
                "13.3.1",
                "--install-dir",
                str(outside),
            )
            == 1
        )
    finally:
        shutil.rmtree(outside, ignore_errors=True)
