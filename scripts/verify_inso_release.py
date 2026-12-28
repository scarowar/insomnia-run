"""Install an Inso binary only from an explicitly verified release archive."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tarfile
from typing import BinaryIO, Callable, Iterator
import zipfile

from install_runtime import download_archive
from runtime_bundle import (
    ARCHIVE_SIZE_ERROR,
    BINARY_SHA_ERROR,
    check_directory_permissions,
    extract_single_binary_from_stream,
    open_directory,
    regular_file,
    require_digest,
    require_directory_identity,
    runner_path,
    sha256_file,
    snapshot_verified_fileobj,
    snapshot_verified_stream,
    staged_single_binary_from_stream,
    staged_verified_binary_file,
)

MANIFEST = Path(__file__).resolve().parents[1] / "inso-checksums.json"
_INSO_BINARY_NAME = "inso"
_ARCHIVE_CACHE_NAME = "archive"
_REUSE_MARKER = ".verified-official"
_REUSE_MARKER_MAX_BYTES = 4096
_ARCHIVE_SHA_ERROR = "Archive failed SHA-256 verification"
_RUNNER_TEMP_ENV = "RUNNER_TEMP"
_STORE_TRUE = "store_true"
_O_NOFOLLOW_ATTR = "O_NOFOLLOW"
_VERSION_KEY = "version"


def binary_asset_key(asset: str) -> str:
    if asset.endswith(".tar.xz"):
        return asset[: -len(".tar.xz")] + ".bin"
    if asset.endswith(".zip"):
        return asset[: -len(".zip")] + ".bin"
    raise ValueError("Invalid Inso release asset name")


def _load_manifest(manifest: Path) -> dict[str, object]:
    with regular_file(manifest) as stream:
        contents = stream.read(64 * 1024 + 1)
    if len(contents) > 64 * 1024:
        raise ValueError("Bundled SHA-256 manifest is too large")
    checksums = json.loads(contents)
    if not isinstance(checksums, dict):
        raise ValueError("Invalid bundled SHA-256 manifest")
    return checksums


def expected_digest(asset: str, manifest: Path, supplied: str = "") -> str:
    checksums = _load_manifest(manifest)
    bundled = checksums.get(asset, "")
    if not isinstance(bundled, str) or not isinstance(supplied, str):
        raise ValueError("Invalid SHA-256 digest")
    bundled = require_digest(bundled) if bundled else ""
    explicit = require_digest(supplied) if supplied else ""
    if bundled and explicit and bundled != explicit:
        raise ValueError("inso-sha256 conflicts with the bundled release digest")
    if not (bundled or explicit):
        raise ValueError(
            "Unbundled Inso releases require an explicit trusted inso-sha256"
        )
    return bundled or explicit


def expected_binary_digest(
    asset: str, manifest: Path, *, inso_archive: str = ""
) -> str:
    if inso_archive:
        return ""
    checksums = _load_manifest(manifest)
    bundled = checksums.get(binary_asset_key(asset), "")
    if not isinstance(bundled, str):
        raise ValueError("Invalid SHA-256 digest")
    return require_digest(bundled) if bundled else ""


def cache_identity(
    version: str,
    platform: str,
    digest: str,
    archive: str = "",
    *,
    binary_digest: str = "",
) -> str:
    if binary_digest:
        identity = json.dumps(
            [
                "bin-v1",
                version,
                platform,
                require_digest(digest),
                require_digest(binary_digest),
                archive,
            ],
            separators=(",", ":"),
        )
        return (
            "insomnia-run-inso-bin-v1-" + hashlib.sha256(identity.encode()).hexdigest()
        )
    identity = json.dumps(
        [version, platform, require_digest(digest), archive], separators=(",", ":")
    )
    return "insomnia-run-inso-v3-" + hashlib.sha256(identity.encode()).hexdigest()


def install_inso(
    archive: Path,
    digest: str,
    destination: Path,
    *,
    archive_dir_fd: int | None = None,
) -> Path:
    # Explicit archives always take precedence over preinstalled executables.
    if destination.is_symlink():
        raise ValueError("Inso destination must not be a symlink")
    with snapshot_verified_stream(
        archive, digest, archive_dir_fd=archive_dir_fd
    ) as stream:
        return extract_single_binary_from_stream(stream, destination)


def _check_runner_paths(archive_path: Path, install_dir: Path | None) -> None:
    if os.environ.get(_RUNNER_TEMP_ENV):
        root = Path(os.environ[_RUNNER_TEMP_ENV])
        runner_path(archive_path, root)
        if install_dir:
            runner_path(install_dir, root)


def _is_directory_entry(name: str, *, dir_fd: int) -> bool:
    try:
        return stat.S_ISDIR(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _invalidate_reuse_marker(install_dir: Path | None) -> None:
    if install_dir is None:
        return
    marker_dir = install_dir.parent
    if os.environ.get(_RUNNER_TEMP_ENV):
        root = Path(os.environ[_RUNNER_TEMP_ENV])
        try:
            runner_path(marker_dir, root)
        except ValueError:
            return
    try:
        with open_directory(marker_dir, create=False) as parent:
            try:
                os.unlink(_REUSE_MARKER, dir_fd=parent)
            except PermissionError:
                if not _is_directory_entry(_REUSE_MARKER, dir_fd=parent):
                    raise
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError, ValueError):
        pass


def _is_executable_mode(st: os.stat_result) -> bool:
    mode = st.st_mode
    if not stat.S_ISREG(mode):
        return False
    uid = os.geteuid() if hasattr(os, "geteuid") else os.getuid()
    if uid == 0:
        return bool(mode & 0o111)
    if st.st_uid == uid:
        return bool(mode & stat.S_IXUSR)
    groups = set(os.getgroups()) if hasattr(os, "getgroups") else set()
    if st.st_gid in groups or st.st_gid == (
        os.getegid() if hasattr(os, "getegid") else os.getgid()
    ):
        return bool(mode & stat.S_IXGRP)
    return bool(mode & stat.S_IXOTH)


@contextmanager
def _open_reuse_parent_and_stat(
    install_dir: Path,
) -> Iterator[tuple[int, os.stat_result]]:
    if not os.environ.get(_RUNNER_TEMP_ENV):
        raise ValueError("RUNNER_TEMP is required for reuse verification")
    root = Path(os.environ[_RUNNER_TEMP_ENV])
    resolved_root = root.resolve(strict=True)
    resolved_install = runner_path(install_dir, root)
    resolved_parent = runner_path(install_dir.parent, root)
    if (
        install_dir.name in {"", ".", ".."}
        or ".." in install_dir.parts
        or not resolved_install.is_relative_to(resolved_root)
        or resolved_install.parent != resolved_parent
        or resolved_install.name != install_dir.name
    ):
        raise ValueError("Inso install directory must be a normalized path")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, _O_NOFOLLOW_ATTR, 0)
    with open_directory(install_dir.parent, create=False) as parent:
        child_name = next(
            (entry for entry in os.listdir(parent) if entry == resolved_install.name),
            None,
        )
        if child_name is None:
            raise FileNotFoundError(install_dir)
        bin_fd = os.open(child_name, dir_flags, dir_fd=parent)
        try:
            check_directory_permissions(bin_fd, temporary_anchor=False)
            st = os.stat(_INSO_BINARY_NAME, dir_fd=bin_fd, follow_symlinks=False)
        finally:
            os.close(bin_fd)
        if (
            not _is_executable_mode(st)
            or st.st_uid not in (0, os.getuid())
            or bool(st.st_mode & 0o022)
        ):
            raise ValueError("Inso binary is not a safe regular executable")
        yield parent, st


def _record_reuse_marker(install_dir: Path, version: str) -> None:
    temp_name = f".verified-{secrets.token_hex(8)}"
    with _open_reuse_parent_and_stat(install_dir) as (parent, st):
        payload = json.dumps(
            {
                _VERSION_KEY: version,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "ctime_ns": st.st_ctime_ns,
                "ino": st.st_ino,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, _O_NOFOLLOW_ATTR, 0)
        descriptor = os.open(temp_name, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(descriptor, "wb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(payload)
                output.flush()
            require_directory_identity(install_dir.parent, parent)
            os.replace(temp_name, _REUSE_MARKER, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temp_name, dir_fd=parent)
            except FileNotFoundError:
                pass


def _exact_int_eq(value: object, expected: int) -> bool:
    return type(value) is int and value == expected


def _check_reuse_marker(install_dir: Path, version: str) -> bool:
    with (
        _open_reuse_parent_and_stat(install_dir) as (parent, st),
        regular_file(Path(_REUSE_MARKER), dir_fd=parent) as stream,
    ):
        marker_stat = os.fstat(stream.fileno())
        if marker_stat.st_uid not in (0, os.getuid()) or bool(
            marker_stat.st_mode & 0o022
        ):
            return False
        raw = stream.read(_REUSE_MARKER_MAX_BYTES + 1)
    if len(raw) > _REUSE_MARKER_MAX_BYTES:
        return False
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(data, dict)
        and type(data.get(_VERSION_KEY)) is str
        and data[_VERSION_KEY] == version
        and _exact_int_eq(data.get("size"), st.st_size)
        and _exact_int_eq(data.get("mtime_ns"), st.st_mtime_ns)
        and _exact_int_eq(data.get("ctime_ns"), st.st_ctime_ns)
        and _exact_int_eq(data.get("ino"), st.st_ino)
    )


def _try_install_from_cache(
    parent: int, args: argparse.Namespace, digest: str
) -> bool | None:
    archive = Path(_ARCHIVE_CACHE_NAME)
    if args.install_dir is None:
        try:
            cached = sha256_file(archive, dir_fd=parent)
        except FileNotFoundError:
            return False
        if cached == digest:
            require_directory_identity(args.cache_directory, parent)
            return None
        return True
    with ExitStack() as stack:
        try:
            source = stack.enter_context(regular_file(archive, dir_fd=parent))
        except FileNotFoundError:
            return False
        try:
            stream = stack.enter_context(snapshot_verified_fileobj(source, digest))
        except ValueError as error:
            if str(error) not in (_ARCHIVE_SHA_ERROR, ARCHIVE_SIZE_ERROR):
                raise
            return True
        require_directory_identity(args.cache_directory, parent)
        extract_single_binary_from_stream(stream, args.install_dir)
        return None


def _try_install_binary_from_cache(
    parent: int, args: argparse.Namespace, binary_digest: str
) -> bool | None:
    target = Path(_INSO_BINARY_NAME)
    if args.install_dir is None:
        try:
            cached = sha256_file(target, dir_fd=parent)
        except FileNotFoundError:
            return False
        if cached == binary_digest:
            require_directory_identity(args.cache_directory, parent)
            return None
        return True
    with ExitStack() as stack:
        try:
            source = stack.enter_context(regular_file(target, dir_fd=parent))
        except FileNotFoundError:
            return False
        try:
            commit = stack.enter_context(
                staged_verified_binary_file(source, binary_digest, args.install_dir)
            )
        except ValueError as error:
            if str(error) not in (BINARY_SHA_ERROR, ARCHIVE_SIZE_ERROR):
                raise
            return True
        require_directory_identity(args.cache_directory, parent)
        commit()
        return None


def _cleanup_scratch_subdir(parent: int, name: str, scratch_fd: int) -> None:
    try:
        with os.scandir(scratch_fd) as entries:
            for entry in entries:
                try:
                    os.unlink(entry.name, dir_fd=scratch_fd)
                except FileNotFoundError:
                    pass
                except OSError as error:
                    print(
                        f"Warning: failed to remove scratch entry '{entry.name}': {error}",
                        file=sys.stderr,
                    )
    except OSError as error:
        print(
            f"Warning: failed to scan scratch directory '{name}': {error}",
            file=sys.stderr,
        )
    try:
        os.close(scratch_fd)
    except OSError as error:
        print(
            f"Warning: failed to close scratch directory '{name}': {error}",
            file=sys.stderr,
        )
    try:
        os.rmdir(name, dir_fd=parent)
    except FileNotFoundError:
        pass
    except OSError as error:
        print(
            f"Warning: failed to remove scratch directory '{name}': {error}",
            file=sys.stderr,
        )


@contextmanager
def _scratch_subdir(parent: int, prefix: str) -> Iterator[tuple[str, int]]:
    name = f"{prefix}{secrets.token_hex(12)}"
    os.mkdir(name, mode=0o700, dir_fd=parent)
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, _O_NOFOLLOW_ATTR, 0)
    try:
        scratch_fd = os.open(name, flags, dir_fd=parent)
    except BaseException:
        try:
            os.rmdir(name, dir_fd=parent)
        except FileNotFoundError:
            pass
        except OSError as error:
            print(
                f"Warning: failed to remove scratch directory '{name}': {error}",
                file=sys.stderr,
            )
        raise
    try:
        yield name, scratch_fd
    finally:
        _cleanup_scratch_subdir(parent, name, scratch_fd)


def _unlink_legacy_archive(parent: int) -> None:
    try:
        os.unlink(_ARCHIVE_CACHE_NAME, dir_fd=parent)
    except (FileNotFoundError, IsADirectoryError):
        pass
    except PermissionError as error:
        if not _is_directory_entry(_ARCHIVE_CACHE_NAME, dir_fd=parent):
            print(
                f"Warning: failed to remove legacy archive cache: {error}",
                file=sys.stderr,
            )
    except OSError as error:
        print(
            f"Warning: failed to remove legacy archive cache: {error}",
            file=sys.stderr,
        )


def _download_and_stage_binary(
    parent: int,
    args: argparse.Namespace,
    location: str,
    archive_digest: str,
    binary_digest: str,
) -> None:
    temp_archive = args.cache_directory / f".insomnia-archive-{secrets.token_hex(12)}"
    with ExitStack() as stack:
        scratch_name, scratch_fd = stack.enter_context(
            _scratch_subdir(parent, ".insomnia-extract-")
        )
        extract_dir = args.cache_directory / scratch_name
        cache_commit: Callable[[], Path] | None = None
        install_commit: Callable[[], Path] | None = None
        extracted: Path | None = None

        def _extract_and_verify(stream: BinaryIO) -> None:
            nonlocal cache_commit, extracted, install_commit
            extracted = extract_single_binary_from_stream(
                stream, extract_dir, destination_dir_fd=scratch_fd
            )
            source = stack.enter_context(
                regular_file(Path(_INSO_BINARY_NAME), dir_fd=scratch_fd)
            )
            cache_commit = stack.enter_context(
                staged_verified_binary_file(
                    source,
                    binary_digest,
                    args.cache_directory,
                    parent_fd=parent,
                )
            )
            if args.install_dir is not None:
                source.seek(0)
                install_commit = stack.enter_context(
                    staged_verified_binary_file(source, binary_digest, args.install_dir)
                )

        try:
            download_archive(
                location,
                temp_archive,
                token=os.environ.get("INSOMNIA_RUN_DOWNLOAD_TOKEN", ""),
                origin=args.download_token_origin,
                offline=args.offline_install,
                download_origins=tuple(args.download_origin),
                expected_sha256=archive_digest,
                dir_fd=parent,
                on_verified_stream=_extract_and_verify,
            )
            require_directory_identity(args.cache_directory, parent)
            if extracted is None or cache_commit is None:
                raise ValueError(BINARY_SHA_ERROR)
            cache_commit()
            if install_commit is not None:
                install_commit()
            _unlink_legacy_archive(parent)
        finally:
            try:
                os.unlink(temp_archive.name, dir_fd=parent)
            except FileNotFoundError:
                pass


def _try_install_legacy_archive(
    parent: int, args: argparse.Namespace, digest: str, binary_digest: str
) -> bool:
    archive = Path(_ARCHIVE_CACHE_NAME)
    try:
        os.stat(archive, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    committing = False
    try:
        with (
            snapshot_verified_stream(archive, digest, archive_dir_fd=parent) as stream,
            ExitStack() as stack,
        ):
            scratch_name, scratch_fd = stack.enter_context(
                _scratch_subdir(parent, ".insomnia-extract-")
            )
            extract_single_binary_from_stream(
                stream,
                args.cache_directory / scratch_name,
                destination_dir_fd=scratch_fd,
            )
            source = stack.enter_context(
                regular_file(Path(_INSO_BINARY_NAME), dir_fd=scratch_fd)
            )
            committing = True
            try:
                cache_commit = stack.enter_context(
                    staged_verified_binary_file(
                        source,
                        binary_digest,
                        args.cache_directory,
                        parent_fd=parent,
                    )
                )
            except ValueError as error:
                if not args.offline_install and str(error) == BINARY_SHA_ERROR:
                    return False
                raise
            install_commit: Callable[[], Path] | None = None
            if args.install_dir is not None:
                source.seek(0)
                install_commit = stack.enter_context(
                    staged_verified_binary_file(source, binary_digest, args.install_dir)
                )
            require_directory_identity(args.cache_directory, parent)
            cache_commit()
            if install_commit is not None:
                install_commit()
            _unlink_legacy_archive(parent)
        return True
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile):
        if committing or args.offline_install:
            raise
        return False


def _install_cached_release(
    args: argparse.Namespace,
    location: str,
    digest: str,
    *,
    binary_digest: str = "",
) -> None:
    _invalidate_reuse_marker(args.install_dir)
    with open_directory(args.cache_directory, create=True) as parent:
        if binary_digest:
            cache_exists = _try_install_binary_from_cache(parent, args, binary_digest)
            if cache_exists is None:
                return
            if not cache_exists and _try_install_legacy_archive(
                parent, args, digest, binary_digest
            ):
                return
            if cache_exists and args.offline_install:
                raise ValueError(BINARY_SHA_ERROR)
            _download_and_stage_binary(parent, args, location, digest, binary_digest)
            return
        cache_exists = _try_install_from_cache(parent, args, digest)
        if cache_exists is None:
            return
        if cache_exists and args.offline_install:
            raise ValueError("Inso archive failed SHA-256 verification")
        with ExitStack() as stack:
            commit: Callable[[], Path] | None = None
            callback: Callable[[BinaryIO], None] | None = None
            if args.install_dir:
                install_dir = args.install_dir

                def _extract_callback(stream: BinaryIO) -> None:
                    nonlocal commit
                    commit = stack.enter_context(
                        staged_single_binary_from_stream(stream, install_dir)
                    )

                callback = _extract_callback
            download_archive(
                location,
                args.cache_directory / _ARCHIVE_CACHE_NAME,
                token=os.environ.get("INSOMNIA_RUN_DOWNLOAD_TOKEN", ""),
                origin=args.download_token_origin,
                offline=args.offline_install,
                download_origins=tuple(args.download_origin),
                expected_sha256=digest,
                replace=cache_exists,
                dir_fd=parent,
                on_verified_stream=callback,
            )
            require_directory_identity(args.cache_directory, parent)
            if commit is not None:
                commit()


def _handle_reuse_mode(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> bool:
    if not (args.record_reuse or args.check_reuse):
        return False
    if not args.install_dir or not args.inso_version:
        parser.exit(1, "Reuse verification requires --install-dir and --inso-version\n")
    try:
        if args.record_reuse:
            _record_reuse_marker(args.install_dir, args.inso_version)
            return True
        if not _check_reuse_marker(args.install_dir, args.inso_version):
            parser.exit(1, "Verified Inso binary is not reusable\n")
        return True
    except (OSError, ValueError, RuntimeError):
        parser.exit(1, "Verified Inso binary is not reusable\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", default="")
    parser.add_argument("--inso-sha256", default="")
    parser.add_argument("--inso-archive", default="")
    parser.add_argument("--inso-version", default="")
    parser.add_argument("--cache-directory", type=Path)
    parser.add_argument("--install-dir", type=Path)
    parser.add_argument("--download-token-origin", default="")
    parser.add_argument("--download-origin", action="append", default=[])
    parser.add_argument("--offline-install", action=_STORE_TRUE)
    parser.add_argument("--cache-key", action=_STORE_TRUE)
    parser.add_argument("--record-reuse", action=_STORE_TRUE)
    parser.add_argument("--check-reuse", action=_STORE_TRUE)
    return parser


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    if _handle_reuse_mode(args, parser):
        return
    if not args.asset or not args.cache_directory:
        parser.exit(1, "Inso installation requires --asset and --cache-directory\n")
    try:
        match = re.fullmatch(
            r"inso-(linux-x64|macos)-(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\.(?:tar\.xz|zip)",
            args.asset,
        )
        if not match:
            raise ValueError("Invalid Inso release asset name")
        _check_runner_paths(args.cache_directory, args.install_dir)
        digest = expected_digest(args.asset, MANIFEST, args.inso_sha256)
        binary_digest = expected_binary_digest(
            args.asset, MANIFEST, inso_archive=args.inso_archive
        )
        if args.inso_archive and not args.inso_sha256:
            raise ValueError("A custom inso-archive requires explicit inso-sha256")
        if args.cache_key:
            print(
                cache_identity(
                    match[2],
                    match[1],
                    digest,
                    args.inso_archive,
                    binary_digest=binary_digest,
                )
            )
            return
        location = (
            args.inso_archive
            or f"https://github.com/Kong/insomnia/releases/download/core%40{match[2]}/{args.asset}"
        )
        _install_cached_release(args, location, digest, binary_digest=binary_digest)
    except (
        OSError,
        ValueError,
        RuntimeError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as error:
        reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        parser.exit(1, f"Inso installation failed: {reason}\n")


if __name__ == "__main__":
    main()
