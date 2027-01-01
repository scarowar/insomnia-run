"""Installer trust boundaries, without GitHub or package index access."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest
from http_fakes import ArchiveResponse


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from runtime_bundle import sha256_file  # noqa: E402
from install_runtime import download_archive, token_origin  # noqa: E402
from verify_inso_release import expected_digest, install_inso, cache_identity  # noqa: E402
import verify_inso_release as inso_installer  # noqa: E402
from runtime_bundle import regular_file, require_digest  # noqa: E402


@pytest.fixture(autouse=True)
def standalone_installer_environment(monkeypatch):
    monkeypatch.delenv("RUNNER_TEMP", raising=False)


def tar_archive(path, entries):
    with tarfile.open(path, "w:gz") as archive:
        for name, content in entries.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return sha256_file(path)


def test_unbundled_inso_requires_explicit_trusted_digest(tmp_path):
    manifest = tmp_path / "checksums.json"
    manifest.write_text("{}")
    with pytest.raises(ValueError, match="inso-sha256"):
        expected_digest("inso-linux-x64-99.0.0.tar.xz", manifest)


def test_explicit_digest_cannot_override_bundled_release(tmp_path):
    manifest = tmp_path / "checksums.json"
    manifest.write_text(json.dumps({"asset": "a" * 64}))
    with pytest.raises(ValueError, match="conflicts"):
        expected_digest("asset", manifest, "b" * 64)
    assert expected_digest("asset", manifest, "a" * 64) == "a" * 64


def test_explicit_archive_is_checked_even_with_preinstalled_binary(tmp_path):
    archive = tmp_path / "inso.tar.gz"
    tar_archive(archive, {"inso": b"not executable"})
    installed = tmp_path / "existing-inso"
    installed.write_text("preinstalled")
    with pytest.raises(ValueError, match="SHA-256"):
        install_inso(archive, "a" * 64, tmp_path / "bin")
    assert installed.read_text() == "preinstalled"


@pytest.mark.parametrize(
    "origin",
    [
        "http://mirror.example",
        "https://u:p@mirror.example",
        "https://mirror.example/path",
        "https://mirror.example?x=1",
        "https://mirror.example/#frag",
    ],
)
def test_download_token_origin_rejects_ambiguous_or_insecure_values(origin):
    with pytest.raises(ValueError):
        token_origin(origin)


def test_offline_download_denies_network_before_opening(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("offline download attempted network access")

    monkeypatch.setattr("urllib.request.OpenerDirector.open", forbidden)
    with pytest.raises(ValueError, match="offline"):
        download_archive(
            "https://mirror.example/archive", tmp_path / "download", offline=True
        )


def test_local_download_works_offline_and_does_not_overwrite(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"archive")
    destination = tmp_path / "copy"
    download_archive(str(source), destination, offline=True)
    assert destination.read_bytes() == b"archive"
    with pytest.raises(FileExistsError):
        download_archive(str(source), destination, offline=True)


def test_cache_identity_changes_with_digest_and_archive_identity():
    first = cache_identity("13.3.1", "linux-x64", "a" * 64, "https://mirror.example/a")
    assert first != cache_identity(
        "13.3.1", "linux-x64", "b" * 64, "https://mirror.example/a"
    )
    assert first != cache_identity(
        "13.3.1", "linux-x64", "a" * 64, "https://mirror.example/b"
    )
    assert "https:" not in first


def test_https_redirect_never_forwards_token_to_other_origin(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    from email.message import Message

    requests = []
    token = "test-" + "download-credential"

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            if len(requests) == 1:
                headers = Message()
                headers["Location"] = "https://cdn.example/archive"
                raise HTTPError(
                    request.full_url, 302, "redirect", headers, io.BytesIO()
                )
            return ArchiveResponse(b"verified-archive")

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    download_archive(
        "https://mirror.example/archive",
        tmp_path / "archive",
        token=token,
        origin="https://mirror.example",
        download_origins=("https://mirror.example", "https://cdn.example"),
    )
    assert requests[0].get_header("Authorization") == "Bearer " + token
    assert requests[1].get_header("Authorization") is None
    assert (tmp_path / "archive").read_bytes() == b"verified-archive"


def test_https_redirect_rejects_downgrade_before_second_request(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    from email.message import Message

    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            headers = Message()
            headers["Location"] = "http://mirror.example/insecure"
            raise HTTPError(request.full_url, 302, "redirect", headers, io.BytesIO())

    monkeypatch.setattr("install_runtime.build_opener", lambda handler: Opener())
    with pytest.raises(ValueError, match="HTTPS"):
        download_archive(
            "https://mirror.example/archive",
            tmp_path / "archive",
            download_origins=("https://mirror.example",),
        )
    assert len(requests) == 1
    assert not (tmp_path / "archive").exists()


def test_checksum_cli_rejects_missing_unbundled_digest_without_metadata_request(
    tmp_path,
):
    environment = dict(__import__("os").environ, RUNNER_TEMP=str(tmp_path))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/verify_inso_release.py"),
            "--asset",
            "inso-linux-x64-99.0.0.tar.xz",
            "--cache-directory",
            str(tmp_path / "archive"),
        ],
        env=environment,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "inso-sha256" in result.stderr
    assert "metadata" not in result.stderr


def test_verified_inso_archive_installs_single_executable(tmp_path):
    archive = tmp_path / "inso.tar.gz"
    digest = tar_archive(archive, {"package/inso": b"#!/bin/sh\nprintf '13.3.1\\n'\n"})
    binary = install_inso(archive, digest, tmp_path / "bin")
    result = subprocess.run(
        [str(binary), "--version"], capture_output=True, text=True, check=True
    )
    assert result.stdout == "13.3.1\n"
    assert binary.stat().st_mode & 0o777 == 0o700


def test_inso_archive_with_ambiguous_binary_does_not_overwrite_install(tmp_path):
    archive = tmp_path / "inso.tar.gz"
    digest = tar_archive(archive, {"a/inso": b"one", "b/inso": b"two"})
    destination = tmp_path / "bin"
    destination.mkdir()
    (destination / "inso").write_bytes(b"existing")
    with pytest.raises(ValueError, match="exactly one"):
        install_inso(archive, digest, destination)
    assert (destination / "inso").read_bytes() == b"existing"


def test_local_fifo_is_rejected_without_waiting_for_writer(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    code = "import sys; from pathlib import Path; sys.path.insert(0, 'scripts'); from runtime_bundle import sha256_file; sha256_file(Path(sys.argv[1]))"
    result = subprocess.run(
        [sys.executable, "-c", code, str(fifo)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "regular file" in result.stderr


@pytest.mark.parametrize(
    "url",
    [
        "https://mirror.example:0/a",
        "https://mirror.example:99999/a",
        "https://mirror.example/a\n",
        "https://mirror.example/a\\b",
        "https://mirror.example/a#fragment",
    ],
)
def test_https_download_rejects_invalid_urls_before_network(tmp_path, url, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid URL reached network")

    monkeypatch.setattr("install_runtime.build_opener", forbidden)
    with pytest.raises(ValueError):
        download_archive(url, tmp_path / "archive")


@pytest.mark.parametrize("value", ["", "a", "g" * 64, None, 123])
def test_digest_format_is_required(value):
    with pytest.raises(ValueError, match="SHA-256"):
        require_digest(value)


def test_download_size_limit_cleans_up_without_publishing(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"too large")
    with pytest.raises(ValueError, match="size limit"):
        download_archive(str(source), tmp_path / "out", max_bytes=1)
    assert not (tmp_path / "out").exists()
    assert not list(tmp_path.glob(".insomnia-download-*"))


@pytest.mark.parametrize(
    "token,origin", [("value", ""), ("bad\nvalue", "https://mirror.example")]
)
def test_download_rejects_unscoped_or_invalid_tokens(tmp_path, token, origin):
    with pytest.raises(ValueError, match="download-token-origin"):
        download_archive(
            "https://mirror.example/a", tmp_path / "out", token=token, origin=origin
        )


def test_installer_refuses_symlink_destination(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    destination = tmp_path / "bin"
    destination.symlink_to(external)
    with pytest.raises(ValueError, match="symlink"):
        install_inso(tmp_path / "unused", "a" * 64, destination)


def test_inso_cli_cache_identity_and_successful_local_install(
    tmp_path, monkeypatch, capsys
):
    archive = tmp_path / "source.tar.gz"
    digest = tar_archive(archive, {"inso": b"executable"})
    args = [
        "verify_inso_release.py",
        "--asset",
        "inso-linux-x64-99.0.0.tar.xz",
        "--inso-sha256",
        digest,
        "--inso-archive",
        str(archive),
        "--cache-directory",
        str(tmp_path / "cached"),
        "--install-dir",
        str(tmp_path / "bin"),
        "--offline-install",
    ]
    monkeypatch.setattr(sys, "argv", args + ["--cache-key"])
    inso_installer.main()
    assert capsys.readouterr().out.startswith("insomnia-run-inso-v3-")
    monkeypatch.setattr(sys, "argv", args)
    inso_installer.main()
    assert (tmp_path / "bin/inso").read_bytes() == b"executable"


def test_inso_cli_requires_explicit_custom_archive_digest(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            "inso-linux-x64-13.3.1.tar.xz",
            "--inso-archive",
            str(tmp_path / "source"),
            "--cache-directory",
            str(tmp_path / "cached"),
        ],
    )
    with pytest.raises(SystemExit) as error:
        inso_installer.main()
    assert error.value.code == 1
    assert "custom inso-archive" in capsys.readouterr().err


def test_binary_asset_key_and_expected_binary_digest(tmp_path):
    assert (
        inso_installer.binary_asset_key("inso-linux-x64-13.3.1.tar.xz")
        == "inso-linux-x64-13.3.1.bin"
    )
    assert (
        inso_installer.binary_asset_key("inso-macos-13.3.1.zip")
        == "inso-macos-13.3.1.bin"
    )
    manifest = tmp_path / "checksums.json"
    digest = "c" * 64
    manifest.write_text(json.dumps({"inso-linux-x64-13.3.1.bin": digest.upper()}))
    assert (
        inso_installer.expected_binary_digest("inso-linux-x64-13.3.1.tar.xz", manifest)
        == digest
    )
    assert (
        inso_installer.expected_binary_digest(
            "inso-linux-x64-13.3.1.tar.xz",
            manifest,
            inso_archive="https://mirror.example/inso.tar.xz",
        )
        == ""
    )
    assert (
        inso_installer.expected_binary_digest("inso-macos-13.3.1.zip", manifest) == ""
    )
    manifest.write_text(json.dumps({"inso-linux-x64-13.3.1.bin": "bad"}))
    with pytest.raises(ValueError):
        inso_installer.expected_binary_digest("inso-linux-x64-13.3.1.tar.xz", manifest)


def test_cache_identity_supports_verified_binary_key():
    archive_key = cache_identity("13.3.1", "linux-x64", "a" * 64)
    binary_key = cache_identity("13.3.1", "linux-x64", "a" * 64, binary_digest="b" * 64)
    other_binary_key = cache_identity(
        "13.3.1", "linux-x64", "a" * 64, binary_digest="c" * 64
    )
    assert archive_key.startswith("insomnia-run-inso-v3-")
    assert binary_key.startswith("insomnia-run-inso-bin-v1-")
    assert binary_key != other_binary_key


def test_fifo_is_not_a_regular_installer_input(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    file_context = regular_file(fifo)
    with pytest.raises(ValueError, match="regular file"):
        with file_context:
            pytest.fail("FIFO was accepted")


def test_inso_refuses_existing_symlink_binary(tmp_path):
    archive = tmp_path / "archive"
    digest = tar_archive(archive, {"inso": b"binary"})
    destination = tmp_path / "bin"
    destination.mkdir()
    existing = tmp_path / "existing"
    existing.write_bytes(b"unchanged")
    (destination / "inso").symlink_to(existing)
    with pytest.raises(ValueError, match="symlink"):
        install_inso(archive, digest, destination)
    assert existing.read_bytes() == b"unchanged"


def test_inso_cli_verify_only_and_runner_temp_scope(tmp_path, monkeypatch):
    archive = tmp_path / "cache" / "archive"
    archive.parent.mkdir()
    archive.write_bytes(b"verified")
    args = [
        "verify_inso_release.py",
        "--asset",
        "inso-linux-x64-99.0.0.tar.xz",
        "--cache-directory",
        str(archive.parent),
        "--inso-sha256",
        sha256_file(archive),
        "--offline-install",
    ]
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(sys, "argv", args)
    inso_installer.main()
    archive.write_bytes(b"tampered")
    with pytest.raises(SystemExit):
        inso_installer.main()
