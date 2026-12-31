"""Trusted digests and action-managed installer path confinement."""

import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from verify_inso_release import (  # noqa: E402
    expected_binary_digest,
    expected_digest,
    runner_path,
)


@pytest.mark.parametrize("relative", ["insomnia-run-download", "insomnia-run-inso"])
def test_symlink_paths_cannot_escape_runner_temp(tmp_path, relative):
    root = tmp_path / "runner"
    root.mkdir()
    (root / relative).symlink_to(tmp_path)
    with pytest.raises(ValueError, match="inside RUNNER_TEMP"):
        runner_path(root / relative / "nested" / "file", root)


@pytest.mark.parametrize("relative", ["..", ".", "../runner-evil/archive"])
def test_path_must_be_strict_descendant_of_runner_temp(tmp_path, relative):
    root = tmp_path / "runner"
    root.mkdir()
    with pytest.raises(ValueError, match="inside RUNNER_TEMP"):
        runner_path(root / relative, root)


def test_release_paths_support_nonexistent_descendants(tmp_path):
    archive = tmp_path / "insomnia-run-download/13.3.1/inso-linux-x64-13.3.1.tar.xz"
    assert runner_path(archive, tmp_path) == archive


def test_bundled_digest_needs_no_network_metadata(tmp_path):
    manifest = tmp_path / "checksums.json"
    manifest.write_text(json.dumps({"asset": "a" * 64}))
    assert expected_digest("asset", manifest) == "a" * 64
    with pytest.raises(ValueError, match="inso-sha256"):
        expected_digest("unknown", manifest)


@pytest.mark.parametrize("digest", [None, "sha512:" + "a" * 64, "sha256:invalid", 123])
def test_missing_or_invalid_explicit_digest_fails_closed(tmp_path, digest):
    manifest = tmp_path / "checksums.json"
    manifest.write_text("{}")
    with pytest.raises(ValueError):
        expected_digest("asset", manifest, digest)


def test_custom_version_requires_independently_trusted_digest(tmp_path):
    manifest = tmp_path / "checksums.json"
    manifest.write_text("{}")
    assert expected_digest("asset", manifest, "b" * 64) == "b" * 64
    assert expected_digest("asset", manifest, "B" * 64) == "b" * 64


@pytest.mark.parametrize(
    "manifest_value", [[], {"asset": 123}, {"asset": "not-a-digest"}]
)
def test_invalid_bundled_checksum_manifest_is_rejected(tmp_path, manifest_value):
    manifest = tmp_path / "checksums.json"
    manifest.write_text(json.dumps(manifest_value))
    with pytest.raises(ValueError):
        expected_digest("asset", manifest)


def test_bundled_checksum_manifest_has_verified_13_3_1_and_13_5_0_assets():
    manifest = ROOT / "inso-checksums.json"
    checksums = json.loads(manifest.read_text(encoding="utf-8"))
    hex_chars = frozenset("0123456789abcdef")

    for name, digest in checksums.items():
        assert isinstance(digest, str), name
        assert len(digest) == 64, name
        assert set(digest) <= hex_chars, name

    required_assets = [
        "inso-linux-x64-13.3.1.tar.xz",
        "inso-macos-13.3.1.zip",
        "inso-windows-13.3.1.zip",
        "inso-linux-x64-13.5.0.tar.xz",
        "inso-macos-13.5.0.zip",
        "inso-windows-13.5.0.zip",
    ]
    for asset in required_assets:
        archive_digest = expected_digest(asset, manifest)
        binary_digest = expected_binary_digest(asset, manifest)
        assert len(archive_digest) == 64, asset
        assert len(binary_digest) == 64, asset
