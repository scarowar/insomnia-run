import hashlib
import io
import os
from pathlib import Path
import shutil
import sys
import tarfile
from urllib.error import HTTPError

import pytest
from http_fakes import ArchiveResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import install_runtime
import verify_inso_release
import runtime_bundle


@pytest.mark.parametrize(
    "location",
    ["https://unlisted.example/archive", "https://github.com:444/archive"],
)
def test_unlisted_initial_origin_never_constructs_opener(
    tmp_path, monkeypatch, location
):
    monkeypatch.setattr(
        install_runtime, "build_opener", lambda *args: pytest.fail("network setup")
    )
    origin = location.rsplit("/", 1)[0]
    with pytest.raises(ValueError, match="origin"):
        install_runtime.download_archive(
            location,
            tmp_path / "archive",
            token="credential",
            origin=origin,
        )


def test_cache_directory_publishes_fixed_archive_name(tmp_path, monkeypatch):
    source = tmp_path / "input"
    source.write_bytes(b"verified archive")
    cache = tmp_path / "cache"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            "inso-linux-x64-99.0.0.tar.xz",
            "--cache-directory",
            str(cache),
            "--inso-archive",
            str(source),
            "--inso-sha256",
            hashlib.sha256(source.read_bytes()).hexdigest(),
        ],
    )
    verify_inso_release.main()
    assert [item.name for item in cache.iterdir()] == ["archive"]
    assert (cache / "archive").read_bytes() == source.read_bytes()


@pytest.mark.parametrize("mode", [0o770, 0o777])
@pytest.mark.parametrize("operation", ["download", "install"])
@pytest.mark.parametrize("existing_destination", [False, True])
def test_managed_directory_rejects_other_writers(
    tmp_path, monkeypatch, mode, operation, existing_destination
):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(mode)
    if existing_destination:
        monkeypatch.setenv("RUNNER_TEMP", str(shared))
    destination = shared if existing_destination else shared / "managed"
    archive = tmp_path / "source.tar"
    with tarfile.open(archive, "w") as output:
        member = tarfile.TarInfo("inso")
        member.size = 7
        output.addfile(member, io.BytesIO(b"trusted"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()

    if operation == "download":
        with pytest.raises(ValueError, match="directory"):
            install_runtime.download_archive(
                str(archive), destination / "archive", expected_sha256=digest
            )
    else:
        with pytest.raises(ValueError, match="directory"):
            verify_inso_release.install_inso(archive, digest, destination)

    assert not (destination / "archive").exists()
    assert not (destination / "inso").exists()
    if not existing_destination:
        assert not destination.exists()


def test_download_rejects_foreign_owned_parent_before_network(tmp_path, monkeypatch):
    shared = tmp_path / "foreign"
    shared.mkdir(mode=0o755)
    identity = shared.stat()
    original = os.fstat

    def foreign_owner(descriptor):
        value = original(descriptor)
        if (value.st_dev, value.st_ino) == (identity.st_dev, identity.st_ino):
            fields = list(value)
            fields[4] = os.getuid() + 10001
            return os.stat_result(fields)
        return value

    monkeypatch.setattr(os, "fstat", foreign_owner)
    monkeypatch.setattr(
        install_runtime,
        "build_opener",
        lambda *args: pytest.fail("Unsafe parent reached network setup"),
    )
    with pytest.raises(ValueError, match="directory"):
        install_runtime.download_archive(
            "https://mirror.example/archive", shared / "archive"
        )
    assert list(shared.iterdir()) == []


def test_owner_directory_under_system_temp_accepts_verified_download(tmp_path):
    parent = tmp_path / "owned"
    parent.mkdir(mode=0o755)
    source = tmp_path / "source"
    source.write_bytes(b"trusted")

    install_runtime.download_archive(
        str(source),
        parent / "archive",
        expected_sha256=hashlib.sha256(b"trusted").hexdigest(),
    )

    assert (parent / "archive").read_bytes() == b"trusted"


def test_arbitrary_sticky_runner_temp_is_not_a_system_anchor(tmp_path, monkeypatch):
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    runner_temp.chmod(0o1777)
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    source = tmp_path / "source"
    source.write_bytes(b"trusted")

    with pytest.raises(ValueError, match="directory"):
        install_runtime.download_archive(str(source), runner_temp / "archive")

    assert list(runner_temp.iterdir()) == []


def test_darwin_system_tmp_alias_accepts_owned_download(tmp_path, monkeypatch):
    user_temp = tmp_path / "user-temp"
    user_temp.mkdir()
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.setattr(runtime_bundle.sys, "platform", "darwin")
    monkeypatch.setattr(runtime_bundle.tempfile, "gettempdir", lambda: str(user_temp))
    source = tmp_path / "source"
    source.write_bytes(b"trusted")

    with runtime_bundle.tempfile.TemporaryDirectory(dir="/tmp") as directory:
        destination = Path(directory) / "archive"
        install_runtime.download_archive(str(source), destination)
        assert destination.read_bytes() == b"trusted"


def test_foreign_nonsticky_system_anchor_is_rejected(tmp_path, monkeypatch):
    anchor = tmp_path / "system-temp"
    anchor.mkdir()
    identity = anchor.stat()
    original = os.fstat

    def foreign_owner(descriptor):
        value = original(descriptor)
        if (value.st_dev, value.st_ino) == (identity.st_dev, identity.st_ino):
            fields = list(value)
            fields[4] = os.getuid() + 10001
            return os.stat_result(fields)
        return value

    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.setattr(runtime_bundle.tempfile, "gettempdir", lambda: str(anchor))
    monkeypatch.setattr(os, "fstat", foreign_owner)
    source = tmp_path / "source"
    source.write_bytes(b"trusted")

    with pytest.raises(ValueError, match="directory"):
        install_runtime.download_archive(str(source), anchor / "archive")

    assert list(anchor.iterdir()) == []


def test_redirect_requires_explicit_destination_before_connection(
    tmp_path, monkeypatch
):
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request.full_url)
            if len(requests) == 1:
                raise HTTPError(
                    request.full_url,
                    302,
                    "Found",
                    {"Location": "https://internal.example/archive"},
                    io.BytesIO(),
                )
            return ArchiveResponse(b"archive")

    monkeypatch.setattr(install_runtime, "build_opener", lambda handler: Opener())
    with pytest.raises(ValueError, match="origin"):
        install_runtime.download_archive(
            "https://mirror.example/archive",
            tmp_path / "out",
            download_origins=("https://mirror.example",),
        )
    assert requests == ["https://mirror.example/archive"]
    assert not (tmp_path / "out").exists()


def test_failed_cache_replacement_preserves_original(tmp_path, monkeypatch):
    cached = tmp_path / "archive"
    cached.write_bytes(b"original corrupt cache")
    source = tmp_path / "replacement"
    source.write_bytes(b"invalid replacement")
    monkeypatch.setattr(verify_inso_release, "expected_digest", lambda *args: "a" * 64)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            "inso-linux-x64-13.3.1.tar.xz",
            "--cache-directory",
            str(cached.parent),
            "--inso-archive",
            str(source),
            "--inso-sha256",
            "a" * 64,
        ],
    )
    with pytest.raises(SystemExit):
        verify_inso_release.main()
    assert cached.read_bytes() == b"original corrupt cache"


def test_cache_parent_swap_cannot_delete_outside_file(tmp_path, monkeypatch, capsys):
    runner = tmp_path / "runner"
    parent = runner / "cache"
    parent.mkdir(parents=True)
    cached = parent / "archive"
    payload = _make_tar_stream([("inso", b"ok", "file")]).getvalue()
    digest = hashlib.sha256(payload).hexdigest()
    cached.write_bytes(payload)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "archive"
    sentinel.write_bytes(b"outside sentinel")
    original_snapshot = verify_inso_release.snapshot_verified_fileobj

    def snapshot_then_swap(*args, **kwargs):
        ctx = original_snapshot(*args, **kwargs)
        parent.rename(runner / "previous")
        parent.symlink_to(outside, target_is_directory=True)
        return ctx

    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(
        verify_inso_release, "snapshot_verified_fileobj", snapshot_then_swap
    )
    monkeypatch.setattr(verify_inso_release, "expected_digest", lambda *args: digest)
    monkeypatch.setattr(
        verify_inso_release, "expected_binary_digest", lambda *args, **kwargs: ""
    )
    monkeypatch.setattr(
        verify_inso_release,
        "download_archive",
        lambda *args, **kwargs: pytest.fail("must not reach download"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            "inso-linux-x64-13.3.1.tar.xz",
            "--cache-directory",
            str(cached.parent),
            "--install-dir",
            str(runner / "bin"),
        ],
    )
    with pytest.raises(SystemExit) as excinfo:
        verify_inso_release.main()
    assert excinfo.value.code == 1
    assert "parent changed during writing" in capsys.readouterr().err
    assert (runner / "previous").exists()
    assert sentinel.read_bytes() == b"outside sentinel"


def test_binary_cache_parent_swap_cannot_write_outside(tmp_path, monkeypatch, capsys):
    runner = tmp_path / "runner"
    parent = runner / "cache"
    parent.mkdir(parents=True)
    binary = b"verified-inso"
    (parent / "inso").write_bytes(binary)
    outside = tmp_path / "outside"
    outside.mkdir()
    original_stage = verify_inso_release.staged_verified_binary_file

    def stage_then_swap(*args, **kwargs):
        ctx = original_stage(*args, **kwargs)
        parent.rename(runner / "previous")
        parent.symlink_to(outside, target_is_directory=True)
        return ctx

    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(
        verify_inso_release, "staged_verified_binary_file", stage_then_swap
    )
    monkeypatch.setattr(verify_inso_release, "expected_digest", lambda *args: "a" * 64)
    monkeypatch.setattr(
        verify_inso_release,
        "expected_binary_digest",
        lambda *args, **kwargs: hashlib.sha256(binary).hexdigest(),
    )
    monkeypatch.setattr(
        verify_inso_release,
        "download_archive",
        lambda *args, **kwargs: pytest.fail("must not reach download"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verify_inso_release.py",
            "--asset",
            "inso-linux-x64-13.3.1.tar.xz",
            "--cache-directory",
            str(parent),
            "--install-dir",
            str(runner / "bin"),
        ],
    )
    with pytest.raises(SystemExit) as excinfo:
        verify_inso_release.main()
    assert excinfo.value.code == 1
    assert "parent changed during writing" in capsys.readouterr().err
    assert not list(outside.iterdir())
    assert not (runner / "bin" / "inso").exists()


def test_download_parent_swap_never_publishes_outside(tmp_path, monkeypatch):
    parent = tmp_path / "downloads"
    parent.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    original_copy = install_runtime._copy_download
    source = tmp_path / "source"
    source.write_bytes(b"archive")

    def copy_then_swap(*args, **kwargs):
        original_copy(*args, **kwargs)
        shutil.copytree(parent, outside, dirs_exist_ok=True)
        parent.rename(tmp_path / "original")
        parent.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(install_runtime, "_copy_download", copy_then_swap)
    with pytest.raises((ValueError, OSError)):
        install_runtime.download_archive(str(source), parent / "archive")
    assert not (outside / "archive").exists()


@pytest.mark.parametrize("script", ["install_runtime.py", "verify_inso_release.py"])
def test_installer_rejects_redundant_authority_options(script, tmp_path):
    import subprocess

    option = "--python" if script == "install_runtime.py" else "--manifest"
    args = (
        ["--project", str(tmp_path), "--venv", str(tmp_path / "venv")]
        if script == "install_runtime.py"
        else [
            "--asset",
            "inso-linux-x64-13.3.1.tar.xz",
            "--cache-directory",
            str(tmp_path / "archive"),
        ]
    )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parents[1] / "scripts" / script),
            *args,
            option,
            str(tmp_path / "untrusted"),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr


@pytest.mark.parametrize("kind", ["symlink", "fifo", "oversized"])
def test_checksum_manifest_requires_bounded_regular_file(tmp_path, kind):
    manifest = tmp_path / "manifest"
    if kind == "symlink":
        source = tmp_path / "source"
        source.write_text('{"asset": "' + "a" * 64 + '"}')
        manifest.symlink_to(source)
    elif kind == "fifo":
        os.mkfifo(manifest)
    else:
        manifest.write_bytes(b" " * (64 * 1024) + b"{}")
    with pytest.raises((ValueError, OSError)):
        verify_inso_release.expected_digest("asset", manifest, "a" * 64)


def test_install_parent_swap_cannot_replace_outside_binary(tmp_path, monkeypatch):
    archive = tmp_path / "source.tar"
    with tarfile.open(archive, "w") as output:
        member = tarfile.TarInfo("inso")
        member.size = 3
        output.addfile(member, io.BytesIO(b"new"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    destination = tmp_path / "bin"
    destination.mkdir()
    (destination / "inso").write_bytes(b"previous")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "inso").write_bytes(b"outside sentinel")
    original_fchmod = runtime_bundle.os.fchmod

    def fchmod_then_swap(fd, mode):
        original_fchmod(fd, mode)
        if mode == 0o700 and not (tmp_path / "original").exists():
            destination.rename(tmp_path / "original")
            destination.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(runtime_bundle.os, "fchmod", fchmod_then_swap)
    with pytest.raises(ValueError, match="parent changed during writing"):
        verify_inso_release.install_inso(archive, digest, destination)
    assert (outside / "inso").read_bytes() == b"outside sentinel"
    assert (tmp_path / "original/inso").read_bytes() == b"previous"


@pytest.mark.parametrize(
    "origin",
    [
        "http://mirror.example",
        "https://*.example",
        "https://host/path",
        "https://host/",
        "https://host?query",
        "https://host#fragment",
        "https://user:pass@host",
        "https://host\n",
        "",
    ],
)
def test_redirect_origin_validation_precedes_network(tmp_path, monkeypatch, origin):
    monkeypatch.setattr(
        install_runtime,
        "build_opener",
        lambda *args: pytest.fail("invalid origin reached network setup"),
    )
    with pytest.raises(ValueError):
        install_runtime.download_archive(
            "https://mirror.example/archive",
            tmp_path / "out",
            download_origins=(origin,),
        )


@pytest.mark.parametrize(
    "initial,redirect,origins,allowed",
    [
        (
            "https://github.com/archive",
            "https://release-assets.githubusercontent.com/a",
            (),
            True,
        ),
        (
            "https://api.github.com/archive",
            "https://release-assets.githubusercontent.com/a",
            (),
            True,
        ),
        (
            "https://github.com:444/archive",
            "https://release-assets.githubusercontent.com/a",
            ("https://github.com:444",),
            True,
        ),
        (
            "https://mirror.example/archive",
            "https://release-assets.githubusercontent.com/a",
            ("https://mirror.example",),
            True,
        ),
        (
            "https://10.0.0.1/archive",
            "/another",
            ("https://10.0.0.1",),
            True,
        ),
        (
            "https://mirror.example/archive",
            "https://cdn.internal.example:444/a",
            ("https://mirror.example", "https://cdn.internal.example:444"),
            True,
        ),
        (
            "https://mirror.example/archive",
            "/another",
            ("https://mirror.example",),
            True,
        ),
        (
            "https://mirror.example/archive",
            "https://mirror.example:444/a",
            ("https://mirror.example",),
            False,
        ),
    ],
)
def test_redirect_policy_and_auth_are_independent(
    tmp_path,
    monkeypatch,
    initial,
    redirect,
    origins,
    allowed,
):
    from urllib.parse import urljoin, urlsplit

    requests = []
    credential = "test-download-credential"
    token_origin = "https://" + urlsplit(initial).netloc

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            if len(requests) == 1:
                raise HTTPError(
                    request.full_url, 302, "Found", {"Location": redirect}, io.BytesIO()
                )
            return ArchiveResponse(b"archive")

    monkeypatch.setattr(install_runtime, "build_opener", lambda handler: Opener())
    kwargs = dict(token=credential, origin=token_origin, download_origins=origins)
    if allowed:
        install_runtime.download_archive(initial, tmp_path / "out", **kwargs)
        assert (tmp_path / "out").read_bytes() == b"archive"
        assert len(requests) == 2
        same = urlsplit(urljoin(initial, redirect)).netloc == urlsplit(initial).netloc
        assert requests[1].get_header("Authorization") == (
            "Bearer " + credential if same else None
        )
    else:
        with pytest.raises(ValueError, match="origin"):
            install_runtime.download_archive(initial, tmp_path / "out", **kwargs)
        assert len(requests) == 1
        assert not (tmp_path / "out").exists()


def test_redirect_chain_cannot_extend_allowed_origins(tmp_path, monkeypatch):
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request.full_url)
            target = (
                "https://github.com/download"
                if len(requests) == 1
                else "https://unlisted.example/archive"
            )
            raise HTTPError(
                request.full_url, 302, "Found", {"Location": target}, io.BytesIO()
            )

    monkeypatch.setattr(install_runtime, "build_opener", lambda handler: Opener())
    with pytest.raises(ValueError, match="origin"):
        install_runtime.download_archive(
            "https://mirror.example/archive",
            tmp_path / "out",
            download_origins=("https://mirror.example",),
        )
    assert requests == ["https://mirror.example/archive", "https://github.com/download"]


def test_offline_rejects_before_network_setup_with_allowed_origins(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        install_runtime,
        "build_opener",
        lambda *args: pytest.fail("offline network"),
    )
    with pytest.raises(ValueError, match="offline"):
        install_runtime.download_archive(
            "https://mirror.example/archive",
            tmp_path / "out",
            download_origins=("https://cdn.example",),
            offline=True,
        )


def _make_tar_stream(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            if kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = data
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf


def _make_zip_stream(entries):
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    buf.seek(0)
    return buf


@pytest.mark.parametrize("fmt", ["tar.xz", "zip"])
def test_extract_single_binary_from_stream_drains_siblings(tmp_path, fmt):
    if fmt == "tar.xz":
        stream = _make_tar_stream(
            [
                ("release/README.txt", b"sibling", "file"),
                ("release/inso", b"binary-bytes", "file"),
                ("release/LICENSE", b"mit", "file"),
            ]
        )
    else:
        stream = _make_zip_stream(
            [
                ("release/README.txt", b"sibling"),
                ("release/inso", b"binary-bytes"),
                ("release/LICENSE", b"mit"),
            ]
        )
    dest = tmp_path / "bin"
    target = runtime_bundle.extract_single_binary_from_stream(stream, dest)
    assert target == dest / "inso"
    assert target.read_bytes() == b"binary-bytes"
    assert (target.stat().st_mode & 0o777) == 0o700
    assert sorted(p.name for p in dest.iterdir()) == ["inso"]


def test_extract_single_binary_rejects_bad_count_or_trailing_bad_member(tmp_path):
    dest = tmp_path / "bin"
    no_bin = _make_tar_stream([("README.txt", b"hi", "file")])
    with pytest.raises(ValueError, match="exactly one inso"):
        runtime_bundle.extract_single_binary_from_stream(no_bin, dest)
    two_bin = _make_tar_stream([("a/inso", b"one", "file"), ("b/inso", b"two", "file")])
    with pytest.raises(ValueError, match="exactly one inso"):
        runtime_bundle.extract_single_binary_from_stream(two_bin, dest)
    bad_sibling = _make_tar_stream(
        [("inso", b"good", "file"), ("bad-link", "inso", "symlink")]
    )
    with pytest.raises(ValueError, match="regular files"):
        runtime_bundle.extract_single_binary_from_stream(bad_sibling, dest)
    assert not (dest / "inso").exists()
    assert list(dest.glob(".inso-*")) == []


def test_extract_single_binary_rejects_oversized_sibling_and_duplicates(tmp_path):
    dest = tmp_path / "bin"
    oversized = _make_tar_stream(
        [("inso", b"ok", "file"), ("huge.txt", b"x" * 64, "file")]
    )
    with pytest.raises(ValueError, match="limit"):
        runtime_bundle.extract_single_binary_from_stream(oversized, dest, max_bytes=16)
    dup = _make_zip_stream([("dir/inso", b"a"), ("DIR/inso", b"b")])
    with pytest.raises(ValueError, match="Duplicate"):
        runtime_bundle.extract_single_binary_from_stream(dup, dest)
    assert not (dest / "inso").exists()


def test_copy_download_updates_digest_inline():
    digest = hashlib.sha256()
    out = io.BytesIO()
    install_runtime._copy_download(io.BytesIO(b"hello-world"), out, 1024, digest=digest)
    assert out.getvalue() == b"hello-world"
    assert digest.hexdigest() == hashlib.sha256(b"hello-world").hexdigest()


def test_download_archive_verifies_sha256_before_callback_and_publish(
    tmp_path, monkeypatch
):
    source = tmp_path / "src.bin"
    source.write_bytes(b"corrupt")
    events = []
    orig_publish = install_runtime._publish_download

    def record_publish(*args, **kwargs):
        events.append("publish")
        return orig_publish(*args, **kwargs)

    monkeypatch.setattr(install_runtime, "_publish_download", record_publish)
    location = str(source)
    dest = tmp_path / "cache" / "archive"

    def record_callback(_stream):
        events.append("callback")

    with pytest.raises(ValueError, match="SHA-256"):
        install_runtime.download_archive(
            location,
            dest,
            expected_sha256="a" * 64,
            on_verified_stream=record_callback,
        )
    assert events == []
    assert not dest.exists()


def test_download_archive_requires_digest_for_verified_stream_callback(tmp_path):
    source = tmp_path / "src.bin"
    source.write_bytes(b"payload")
    location = str(source)
    dest = tmp_path / "cache" / "archive"

    def noop(_stream):
        return None

    with pytest.raises(ValueError, match="trusted digest"):
        install_runtime.download_archive(
            location,
            dest,
            on_verified_stream=noop,
        )


def test_snapshot_verified_stream_spills_to_disk_and_cleans_up(tmp_path):
    payload = b"0123456789abcdef" * 4
    archive = tmp_path / "payload.bin"
    archive.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    with runtime_bundle.snapshot_verified_stream(
        archive, digest, scratch_dir=scratch_root, memory_limit=8
    ) as stream:
        assert not isinstance(stream, io.BytesIO)
        assert stream.read() == payload
    assert list(scratch_root.iterdir()) == []


def test_snapshot_verified_fileobj_closes_spill_fd_on_write_error(
    tmp_path, monkeypatch
):
    closed = []
    cleaned = []

    class FakeScratch:
        def cleanup(self):
            cleaned.append(True)

    class FailingDisk:
        def write(self, _data):
            raise OSError(28, "No space left on device")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(
        runtime_bundle,
        "_open_snapshot_file",
        lambda _scratch_dir: (FakeScratch(), FailingDisk()),
    )
    payload_stream = io.BytesIO(b"0123456789abcdef")
    digest = "a" * 64
    stream_ctx = runtime_bundle.snapshot_verified_fileobj(
        payload_stream, digest, memory_limit=4
    )
    with pytest.raises(OSError, match="No space left on device"):
        with stream_ctx:
            pass
    assert closed == [True]
    assert cleaned == [True]


@pytest.mark.parametrize(
    "binary_name",
    ["../inso", "a/inso", "", ".", "..", "inso\\x", "a:b", "inso\n", "a\x00b"],
)
def test_extract_single_binary_rejects_invalid_binary_name(tmp_path, binary_name):
    stream = _make_tar_stream([("inso", b"ok", "file")])
    dest = tmp_path / "bin"
    with pytest.raises(ValueError, match="single filename"):
        runtime_bundle.extract_single_binary_from_stream(
            stream, dest, binary_name=binary_name
        )


def test_cached_release_spill_file_not_found_does_not_download(tmp_path, monkeypatch):
    import argparse

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "archive").write_bytes(b"present-archive")

    def missing_tmpdir(*args, **kwargs):
        raise FileNotFoundError("missing TMPDIR")

    monkeypatch.setattr(
        verify_inso_release, "snapshot_verified_fileobj", missing_tmpdir
    )
    monkeypatch.setattr(
        verify_inso_release,
        "download_archive",
        lambda *args, **kwargs: pytest.fail("spill ENOENT must not trigger download"),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=tmp_path / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    location = str(tmp_path / "src")
    digest = "a" * 64
    with pytest.raises(FileNotFoundError, match="missing TMPDIR"):
        verify_inso_release._install_cached_release(args, location, digest)


def test_cached_release_oversized_corrupt_cache_recovers_online(tmp_path, monkeypatch):
    import argparse

    tar_buf = _make_tar_stream([("inso", b"recovered", "file")])
    raw = tar_buf.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    source = tmp_path / "source.tar.xz"
    source.write_bytes(raw)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "archive").write_bytes(b"corrupt")
    install_dir = tmp_path / "bin"

    def oversized(*args, **kwargs):
        raise ValueError("Archive size limit exceeded")

    monkeypatch.setattr(verify_inso_release, "snapshot_verified_fileobj", oversized)
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=install_dir,
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    verify_inso_release._install_cached_release(args, str(source), digest)
    assert (install_dir / "inso").read_bytes() == b"recovered"
    assert (cache_dir / "archive").read_bytes() == raw


def test_download_archive_invokes_callback_with_verified_stream(tmp_path):
    payload = b"verified-bytes"
    source = tmp_path / "src.bin"
    source.write_bytes(payload)
    seen = []
    dest = tmp_path / "cache" / "archive"

    def on_stream(stream):
        seen.append(dest.exists())
        seen.append(stream.writable())
        seen.append(stream.read())

    install_runtime.download_archive(
        str(source),
        dest,
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        on_verified_stream=on_stream,
    )
    assert seen == [False, False, payload]
    assert dest.read_bytes() == payload


def test_download_archive_rejects_replaced_staging_file(tmp_path, monkeypatch):
    payload = b"verified-bytes"
    source = tmp_path / "src.bin"
    source.write_bytes(payload)
    location = str(source)
    dest = tmp_path / "cache" / "archive"
    digest = hashlib.sha256(payload).hexdigest()

    def unexpected_callback(_stream):
        pytest.fail("must not invoke callback")

    monkeypatch.setattr(install_runtime, "SNAPSHOT_MEMORY_LIMIT", 4)
    monkeypatch.setattr(install_runtime.os.path, "samestat", lambda *args: False)
    with pytest.raises(ValueError, match="staging file changed"):
        install_runtime.download_archive(
            location,
            dest,
            expected_sha256=digest,
            on_verified_stream=unexpected_callback,
        )


def test_download_archive_callback_uses_sealed_memory_stream_despite_disk_rewrite(
    tmp_path, monkeypatch
):
    payload = b"verified-bytes"
    source = tmp_path / "src.bin"
    source.write_bytes(payload)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    dest = cache_dir / "archive"
    digest = hashlib.sha256(payload).hexdigest()
    orig_invoke = install_runtime._invoke_verified_callback

    def rewrite_then_invoke(*args, **kwargs):
        staged = next(cache_dir.glob(".insomnia-download-*"))
        with staged.open("r+b") as handle:
            handle.write(b"tampered-bytes")
            handle.flush()
        return orig_invoke(*args, **kwargs)

    observed = {}

    def on_stream(stream):
        observed["writable"] = stream.writable()
        observed["data"] = stream.read()
        with pytest.raises(io.UnsupportedOperation):
            stream.write(b"x")
        with pytest.raises(io.UnsupportedOperation):
            stream.writelines([b"x"])
        with pytest.raises(io.UnsupportedOperation):
            stream.truncate(0)

    monkeypatch.setattr(
        install_runtime, "_invoke_verified_callback", rewrite_then_invoke
    )
    location = str(source)
    with pytest.raises(ValueError, match="SHA-256"):
        install_runtime.download_archive(
            location,
            dest,
            expected_sha256=digest,
            on_verified_stream=on_stream,
        )
    assert observed == {"writable": False, "data": payload}
    assert not dest.exists()


def test_download_archive_overflow_callback_receives_read_only_stream(
    tmp_path, monkeypatch
):
    payload = b"verified-bytes"
    source = tmp_path / "src.bin"
    source.write_bytes(payload)
    dest = tmp_path / "cache" / "archive"
    digest = hashlib.sha256(payload).hexdigest()
    observed = {}

    def on_stream(stream):
        observed["writable"] = stream.writable()
        observed["data"] = stream.read()
        with pytest.raises(io.UnsupportedOperation):
            stream.write(b"x")
        with pytest.raises(io.UnsupportedOperation):
            stream.writelines([b"x"])
        with pytest.raises(io.UnsupportedOperation):
            stream.truncate(0)

    monkeypatch.setattr(install_runtime, "SNAPSHOT_MEMORY_LIMIT", 4)
    install_runtime.download_archive(
        str(source),
        dest,
        expected_sha256=digest,
        on_verified_stream=on_stream,
    )
    assert observed == {"writable": False, "data": payload}
    assert dest.read_bytes() == payload


def test_download_archive_overflow_callback_rejects_in_place_staging_rewrite(
    tmp_path, monkeypatch
):
    payload = b"verified-bytes"
    source = tmp_path / "src.bin"
    source.write_bytes(payload)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    dest = cache_dir / "archive"
    location = str(source)
    digest = hashlib.sha256(payload).hexdigest()
    orig_invoke = install_runtime._invoke_verified_callback

    def rewrite_then_invoke(*args, **kwargs):
        staged = next(cache_dir.glob(".insomnia-download-*"))
        with staged.open("r+b") as handle:
            handle.write(b"tampered-bytes")
            handle.flush()
        return orig_invoke(*args, **kwargs)

    def unexpected_callback(_stream):
        pytest.fail("must not invoke callback on rewritten staging file")

    monkeypatch.setattr(install_runtime, "SNAPSHOT_MEMORY_LIMIT", 4)
    monkeypatch.setattr(
        install_runtime, "_invoke_verified_callback", rewrite_then_invoke
    )
    with pytest.raises(ValueError, match="SHA-256"):
        install_runtime.download_archive(
            location,
            dest,
            expected_sha256=digest,
            on_verified_stream=unexpected_callback,
        )
    assert not dest.exists()


@pytest.mark.parametrize("kind", ["symlink", "dir", "fifo"])
def test_cached_release_rejects_non_regular_cache_without_download(
    tmp_path, monkeypatch, kind
):
    import argparse

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    archive_path = cache_dir / "archive"
    if kind == "symlink":
        target = tmp_path / "other"
        target.write_bytes(b"other")
        archive_path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(archive_path)
    else:
        archive_path.mkdir()

    monkeypatch.setattr(
        verify_inso_release,
        "download_archive",
        lambda *args, **kwargs: pytest.fail("must not download"),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=tmp_path / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    location = str(tmp_path / "src")
    digest = "a" * 64
    with pytest.raises((ValueError, OSError)):
        verify_inso_release._install_cached_release(args, location, digest)


def test_cached_release_cache_hit_without_install_dir_skips_snapshot(
    tmp_path, monkeypatch
):
    import argparse

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    payload = b"cached-archive"
    (cache_dir / "archive").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    monkeypatch.setattr(
        verify_inso_release,
        "snapshot_verified_stream",
        lambda *args, **kwargs: pytest.fail("must not snapshot without install_dir"),
    )
    monkeypatch.setattr(
        verify_inso_release,
        "snapshot_verified_fileobj",
        lambda *args, **kwargs: pytest.fail("must not snapshot without install_dir"),
    )
    monkeypatch.setattr(
        runtime_bundle,
        "snapshot_verified_fileobj",
        lambda *args, **kwargs: pytest.fail("must not snapshot without install_dir"),
    )
    monkeypatch.setattr(
        verify_inso_release,
        "download_archive",
        lambda *args, **kwargs: pytest.fail("must not download on cache hit"),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=None,
        download_token_origin="",
        download_origin=[],
        offline_install=True,
    )
    verify_inso_release._install_cached_release(args, str(tmp_path / "src"), digest)


def test_cached_release_extract_file_not_found_does_not_download(tmp_path, monkeypatch):
    import argparse

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    payload = _make_tar_stream([("inso", b"ok", "file")]).getvalue()
    (cache_dir / "archive").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    def missing_dest(*args, **kwargs):
        raise FileNotFoundError("destination missing")

    monkeypatch.setattr(
        verify_inso_release, "extract_single_binary_from_stream", missing_dest
    )
    monkeypatch.setattr(
        verify_inso_release,
        "download_archive",
        lambda *args, **kwargs: pytest.fail(
            "extraction error must not trigger download"
        ),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=tmp_path / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    location = str(tmp_path / "src")
    with pytest.raises(FileNotFoundError, match="destination missing"):
        verify_inso_release._install_cached_release(args, location, digest)


@pytest.mark.parametrize("content", ["[]", '{"asset": 123}'])
def test_expected_digest_rejects_malformed_manifest(tmp_path, content):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        verify_inso_release.expected_digest("asset", manifest, "")


def test_cached_release_corrupt_offline_fails_online_recovers_single_pass(
    tmp_path, monkeypatch
):
    import argparse

    tar_buf = _make_tar_stream([("inso", b"fresh-inso", "file")])
    raw = tar_buf.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    source = tmp_path / "source.tar.xz"
    source.write_bytes(raw)

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "archive").write_bytes(b"corrupt")
    install_dir = tmp_path / "bin"

    offline_args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=install_dir,
        download_token_origin="",
        download_origin=[],
        offline_install=True,
    )
    source_location = str(source)
    with pytest.raises(ValueError, match="SHA-256"):
        verify_inso_release._install_cached_release(
            offline_args, source_location, digest
        )

    monkeypatch.setattr(
        verify_inso_release,
        "install_inso",
        lambda *args, **kwargs: pytest.fail("must extract inline in one pass"),
    )
    online_args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=install_dir,
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    verify_inso_release._install_cached_release(online_args, str(source), digest)
    assert (install_dir / "inso").read_bytes() == b"fresh-inso"
    assert ((install_dir / "inso").stat().st_mode & 0o777) == 0o700
    assert (cache_dir / "archive").read_bytes() == raw


def test_cached_release_publish_failure_keeps_prior_binary(tmp_path, monkeypatch):
    import argparse

    raw = _make_tar_stream([("inso", b"new-inso", "file")]).getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    source = tmp_path / "source.tar.xz"
    source.write_bytes(raw)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    install_dir = tmp_path / "bin"
    install_dir.mkdir()
    existing = install_dir / "inso"
    existing.write_bytes(b"prior-inso")
    existing.chmod(0o700)

    def fail_publish(*args, **kwargs):
        raise FileExistsError("concurrent cache")

    monkeypatch.setattr(install_runtime, "_publish_download", fail_publish)
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=install_dir,
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    location = str(source)
    with pytest.raises(FileExistsError, match="concurrent cache"):
        verify_inso_release._install_cached_release(args, location, digest)
    assert existing.read_bytes() == b"prior-inso"
    assert (existing.stat().st_mode & 0o777) == 0o700
    assert sorted(p.name for p in install_dir.iterdir()) == ["inso"]


def test_snapshot_memory_limit_covers_macos_inso_zip():
    assert runtime_bundle.SNAPSHOT_MEMORY_LIMIT >= 128 * 1024 * 1024


def test_staged_verified_binary_file_verifies_digest_and_preserves_prior(tmp_path):
    payload = b"verified-binary-payload"
    digest = hashlib.sha256(payload).hexdigest()
    install_dir = tmp_path / "bin"
    install_dir.mkdir()
    existing = install_dir / "inso"
    existing.write_bytes(b"prior-inso")
    existing.chmod(0o700)

    def _stage_and_commit():
        with runtime_bundle.staged_verified_binary_file(
            io.BytesIO(b"tampered"), digest, install_dir
        ) as commit:
            commit()

    with pytest.raises(ValueError, match="SHA-256"):
        _stage_and_commit()
    assert existing.read_bytes() == b"prior-inso"
    assert sorted(p.name for p in install_dir.iterdir()) == ["inso"]

    with runtime_bundle.staged_verified_binary_file(
        io.BytesIO(payload), digest, install_dir
    ) as commit:
        assert existing.read_bytes() == b"prior-inso"
        target = commit()
    assert target == install_dir / "inso"
    assert target.read_bytes() == payload
    assert (target.stat().st_mode & 0o777) == 0o700


def test_download_and_stage_binary_parent_swap_preserves_outside_scratch(
    tmp_path, monkeypatch, capsys
):
    import argparse

    runner = tmp_path / "runner"
    cache_dir = runner / "cache"
    cache_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    binary = b"verified-inso"
    raw = _make_tar_stream([("inso", binary, "file")]).getvalue()
    archive_digest = hashlib.sha256(raw).hexdigest()
    binary_digest = hashlib.sha256(binary).hexdigest()
    source = tmp_path / "source.tar.xz"
    source.write_bytes(raw)
    original_extract = verify_inso_release.extract_single_binary_from_stream
    outside_sentinel: Path | None = None

    def extract_then_swap(stream, extract_dir, **kwargs):
        nonlocal outside_sentinel
        result = original_extract(stream, extract_dir, **kwargs)
        mirrored = outside / extract_dir.name
        mirrored.mkdir()
        outside_sentinel = mirrored / "sentinel"
        outside_sentinel.write_bytes(b"keep")
        cache_dir.rename(runner / "previous")
        cache_dir.symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(
        verify_inso_release,
        "extract_single_binary_from_stream",
        extract_then_swap,
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=runner / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    with pytest.raises(ValueError, match="parent changed during writing"):
        verify_inso_release._install_cached_release(
            args, str(source), archive_digest, binary_digest=binary_digest
        )
    assert outside_sentinel is not None
    assert outside_sentinel.read_bytes() == b"keep"
    assert not (runner / "bin" / "inso").exists()
    assert not capsys.readouterr().out


def test_reuse_marker_rejects_bool_float_and_symlinked_install_dir(
    tmp_path, monkeypatch
):
    import json

    runner = tmp_path / "runner"
    real_bin = runner / "pkg" / "real_bin"
    real_bin.mkdir(parents=True)
    binary = real_bin / "inso"
    binary.write_bytes(b"#!/bin/sh\n")
    binary.chmod(0o755)
    link_bin = runner / "pkg" / "bin"
    link_bin.symlink_to(real_bin, target_is_directory=True)
    monkeypatch.setenv("RUNNER_TEMP", str(runner))

    with pytest.raises((OSError, ValueError)):
        verify_inso_release._record_reuse_marker(link_bin, "13.3.1")

    verify_inso_release._record_reuse_marker(real_bin, "13.3.1")
    st = binary.stat()
    marker = real_bin.parent / ".verified-official"
    marker.write_text(
        json.dumps(
            {
                "version": "13.3.1",
                "size": float(st.st_size),
                "mtime_ns": st.st_mtime_ns,
                "ctime_ns": st.st_ctime_ns,
                "ino": st.st_ino,
            }
        )
    )
    assert verify_inso_release._check_reuse_marker(real_bin, "13.3.1") is False


def test_invalidate_reuse_marker_ignores_eperm_directory_only(tmp_path, monkeypatch):
    import os

    runner = tmp_path / "runner"
    install_dir = runner / "pkg" / "bin"
    install_dir.mkdir(parents=True)
    marker_dir = install_dir.parent / ".verified-official"
    marker_dir.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    real_unlink = os.unlink

    def macos_eperm(path, *, dir_fd=None):
        if path == ".verified-official":
            raise PermissionError(1, "Operation not permitted")
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", macos_eperm)
    verify_inso_release._invalidate_reuse_marker(install_dir)
    assert marker_dir.is_dir()


def test_offline_legacy_archive_cache_satisfies_bundled_binary_digest(
    tmp_path, monkeypatch
):
    import argparse

    runner = tmp_path / "runner"
    cache_dir = runner / "cache"
    cache_dir.mkdir(parents=True)
    binary = b"verified-inso-legacy"
    raw = _make_tar_stream([("inso", binary, "file")]).getvalue()
    archive_digest = hashlib.sha256(raw).hexdigest()
    binary_digest = hashlib.sha256(binary).hexdigest()
    (cache_dir / "archive").write_bytes(raw)
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=runner / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=True,
    )
    verify_inso_release._install_cached_release(
        args,
        "https://example.invalid/inso.tar.xz",
        archive_digest,
        binary_digest=binary_digest,
    )
    assert (runner / "bin" / "inso").read_bytes() == binary
    assert (cache_dir / "inso").read_bytes() == binary
    assert not (cache_dir / "archive").exists()


def test_reuse_marker_accepts_execute_only_binary(tmp_path, monkeypatch):
    runner = tmp_path / "runner"
    install_dir = runner / "pkg" / "bin"
    install_dir.mkdir(parents=True)
    binary = install_dir / "inso"
    binary.write_bytes(b"#!/bin/sh\n")
    binary.chmod(0o111)
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    try:
        verify_inso_release._record_reuse_marker(install_dir, "13.3.1")
        assert verify_inso_release._check_reuse_marker(install_dir, "13.3.1") is True
    finally:
        binary.chmod(0o700)


def test_corrupt_legacy_archive_falls_back_to_download_online(tmp_path, monkeypatch):
    import argparse

    runner = tmp_path / "runner"
    cache_dir = runner / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "archive").write_bytes(b"corrupt")
    called = []
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(
        verify_inso_release,
        "_download_and_stage_binary",
        lambda *a, **kw: called.append(True),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=runner / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    verify_inso_release._install_cached_release(
        args,
        "https://example.invalid/inso.tar.xz",
        "0" * 64,
        binary_digest="1" * 64,
    )
    assert called == [True]


def test_regular_file_closes_fd_on_directory_input(tmp_path):
    import os

    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        pytest.skip("/proc/self/fd is required for fd leak check")
    target = tmp_path / "subdir"
    target.mkdir()
    before = len(os.listdir(fd_dir))
    with pytest.raises(IsADirectoryError), runtime_bundle.regular_file(target):
        pass
    assert len(os.listdir(fd_dir)) == before


def test_reuse_marker_rejects_unnormalized_dotdot_install_dir(tmp_path, monkeypatch):
    runner = tmp_path / "runner"
    bin_dir = runner / "pkg" / "bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    with pytest.raises(ValueError, match="normalized"):
        verify_inso_release._record_reuse_marker(bin_dir / "..", "13.3.1")
    with pytest.raises(ValueError, match="normalized"):
        verify_inso_release._record_reuse_marker(
            runner / "pkg" / "link" / ".." / "bin", "13.3.1"
        )


def test_valid_legacy_archive_does_not_download_on_bad_install_dir(
    tmp_path, monkeypatch
):
    import argparse

    runner = tmp_path / "runner"
    cache_dir = runner / "cache"
    cache_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    bad_install = runner / "bin"
    bad_install.symlink_to(outside, target_is_directory=True)
    binary = b"verified-inso-legacy"
    raw = _make_tar_stream([("inso", binary, "file")]).getvalue()
    archive_digest = hashlib.sha256(raw).hexdigest()
    binary_digest = hashlib.sha256(binary).hexdigest()
    (cache_dir / "archive").write_bytes(raw)
    called = []
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(
        verify_inso_release,
        "_download_and_stage_binary",
        lambda *a, **kw: called.append(True),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=bad_install,
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    with pytest.raises(ValueError, match="must not be a symlink"):
        verify_inso_release._install_cached_release(
            args,
            "https://example.invalid/inso.tar.xz",
            archive_digest,
            binary_digest=binary_digest,
        )
    assert called == []


def test_legacy_archive_wrong_binary_digest_falls_back_online(tmp_path, monkeypatch):
    import argparse

    runner = tmp_path / "runner"
    cache_dir = runner / "cache"
    cache_dir.mkdir(parents=True)
    binary = b"verified-inso-legacy"
    raw = _make_tar_stream([("inso", binary, "file")]).getvalue()
    archive_digest = hashlib.sha256(raw).hexdigest()
    (cache_dir / "archive").write_bytes(raw)
    called = []
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    monkeypatch.setattr(
        verify_inso_release,
        "_download_and_stage_binary",
        lambda *a, **kw: called.append(True),
    )
    args = argparse.Namespace(
        cache_directory=cache_dir,
        install_dir=runner / "bin",
        download_token_origin="",
        download_origin=[],
        offline_install=False,
    )
    verify_inso_release._install_cached_release(
        args,
        "https://example.invalid/inso.tar.xz",
        archive_digest,
        binary_digest="f" * 64,
    )
    assert called == [True]


def test_cleanup_scratch_subdir_closes_safely_and_removes_dir(
    tmp_path, monkeypatch, capsys
):
    import os

    runner = tmp_path / "runner"
    runner.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    parent = os.open(runner, os.O_RDONLY | os.O_DIRECTORY)
    try:
        name = ".closefail-test"
        os.mkdir(name, mode=0o700, dir_fd=parent)
        scratch_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent)
        real_close = os.close

        def fail_once(fd):
            if fd == scratch_fd:
                real_close(fd)
                raise OSError(5, "EIO on close")
            return real_close(fd)

        monkeypatch.setattr(os, "close", fail_once)
        verify_inso_release._cleanup_scratch_subdir(parent, name, scratch_fd)
    finally:
        os.close(parent)
    assert not (runner / ".closefail-test").exists()
    assert "EIO on close" in capsys.readouterr().err


def test_reuse_marker_rejects_same_basename_symlink_and_missing_dir(
    tmp_path, monkeypatch
):
    runner = tmp_path / "runner"
    other_bin = runner / "other" / "bin"
    other_bin.mkdir(parents=True)
    binary = other_bin / "inso"
    binary.write_bytes(b"#!/bin/sh\necho ok\n")
    binary.chmod(0o700)
    pkg = runner / "pkg"
    pkg.mkdir()
    link_bin = pkg / "bin"
    link_bin.symlink_to(other_bin, target_is_directory=True)
    monkeypatch.setenv("RUNNER_TEMP", str(runner))

    with pytest.raises(ValueError, match="normalized"):
        verify_inso_release._record_reuse_marker(link_bin, "13.3.1")
    with pytest.raises(ValueError, match="normalized"):
        verify_inso_release._check_reuse_marker(link_bin, "13.3.1")

    missing_bin = pkg / "missing"
    with pytest.raises(FileNotFoundError):
        verify_inso_release._record_reuse_marker(missing_bin, "13.3.1")
    with pytest.raises(FileNotFoundError):
        verify_inso_release._check_reuse_marker(missing_bin, "13.3.1")


def test_reuse_marker_rejects_writable_bin_dir_binary_and_marker(tmp_path, monkeypatch):
    runner = tmp_path / "runner"
    pkg = runner / "insomnia-run-inso"
    bin_dir = pkg / "bin"
    bin_dir.mkdir(parents=True)
    binary = bin_dir / "inso"
    binary.write_bytes(b"#!/bin/sh\necho ok\n")
    binary.chmod(0o700)
    monkeypatch.setenv("RUNNER_TEMP", str(runner))

    verify_inso_release._record_reuse_marker(bin_dir, "13.3.1")
    assert verify_inso_release._check_reuse_marker(bin_dir, "13.3.1") is True

    marker = pkg / ".verified-official"
    bin_dir.chmod(0o777)
    try:
        with pytest.raises(ValueError, match="writable"):
            verify_inso_release._check_reuse_marker(bin_dir, "13.3.1")
    finally:
        bin_dir.chmod(0o700)

    binary.chmod(0o777)
    try:
        with pytest.raises(ValueError, match="safe regular executable"):
            verify_inso_release._check_reuse_marker(bin_dir, "13.3.1")
    finally:
        binary.chmod(0o700)

    marker.chmod(0o666)
    try:
        assert verify_inso_release._check_reuse_marker(bin_dir, "13.3.1") is False
    finally:
        marker.chmod(0o600)


def test_reuse_cli_fails_closed_on_symlink_loop_runtime_error(tmp_path):
    import subprocess

    runner = tmp_path / "runner"
    loop_a = runner / "loop_a"
    loop_b = runner / "loop_b"
    runner.mkdir()
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    result = subprocess.run(
        [
            sys.executable,
            str(
                Path(__file__).resolve().parents[1]
                / "scripts"
                / "verify_inso_release.py"
            ),
            "--check-reuse",
            "--inso-version",
            "13.3.1",
            "--install-dir",
            str(loop_a / "bin"),
        ],
        env={**os.environ, "RUNNER_TEMP": str(runner)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "not reusable" in result.stderr
