"""Install an Inso binary only from an explicitly verified release archive."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, BinaryIO, Callable

from runtime_bundle import (
    ARCHIVE_SIZE_ERROR,
    BINARY_SHA_ERROR,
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
_ARCHIVE_SHA_ERROR = "Archive failed SHA-256 verification"
_RUNNER_TEMP_ENV = "RUNNER_TEMP"
_DOWNLOAD_ARCHIVE_ATTR = "download_archive"
_STORE_TRUE = "store_true"


def __getattr__(name: str) -> Any:
    if name == _DOWNLOAD_ARCHIVE_ATTR:
        from install_runtime import download_archive

        return download_archive
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _download_archive(*args: Any, **kwargs: Any) -> None:
    fn = globals().get(_DOWNLOAD_ARCHIVE_ATTR) or __getattr__(_DOWNLOAD_ARCHIVE_ATTR)
    fn(*args, **kwargs)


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


def _try_cache_hit(
    parent: int,
    args: argparse.Namespace,
    entry_name: str,
    digest: str,
    *,
    is_binary: bool,
) -> bool | None:
    entry = Path(entry_name)
    if args.install_dir is None:
        try:
            cached = sha256_file(entry, dir_fd=parent)
        except FileNotFoundError:
            return False
        if cached == digest:
            require_directory_identity(args.cache_directory, parent)
            return None
        return True
    sha_error = BINARY_SHA_ERROR if is_binary else _ARCHIVE_SHA_ERROR
    with ExitStack() as stack:
        try:
            source = stack.enter_context(regular_file(entry, dir_fd=parent))
        except FileNotFoundError:
            return False
        try:
            if is_binary:
                commit = stack.enter_context(
                    staged_verified_binary_file(source, digest, args.install_dir)
                )
                require_directory_identity(args.cache_directory, parent)
                commit()
            else:
                stream = stack.enter_context(snapshot_verified_fileobj(source, digest))
                require_directory_identity(args.cache_directory, parent)
                extract_single_binary_from_stream(stream, args.install_dir)
        except ValueError as error:
            if str(error) not in (sha_error, ARCHIVE_SIZE_ERROR):
                raise
            return True
        return None


def _unlink_legacy_archive(parent: int) -> None:
    try:
        os.unlink(_ARCHIVE_CACHE_NAME, dir_fd=parent)
    except (FileNotFoundError, IsADirectoryError):
        pass
    except OSError as error:
        if isinstance(error, PermissionError) and _is_directory_entry(
            _ARCHIVE_CACHE_NAME, dir_fd=parent
        ):
            return
        print(
            f"Warning: failed to remove legacy archive cache: {error}", file=sys.stderr
        )


def _commit_verified_binary(
    parent: int,
    args: argparse.Namespace,
    cache_commit: Callable[[], Path],
    binary_digest: str,
) -> None:
    with ExitStack() as stack:
        install_fd: int | None = None
        if args.install_dir is not None:
            if args.install_dir.is_symlink():
                raise ValueError("Inso destination must not be a symlink")
            install_fd = stack.enter_context(
                open_directory(args.install_dir, create=True)
            )
        require_directory_identity(args.cache_directory, parent)
        cache_commit()
        if args.install_dir is not None:
            source = stack.enter_context(
                regular_file(Path(_INSO_BINARY_NAME), dir_fd=parent)
            )
            commit = stack.enter_context(
                staged_verified_binary_file(
                    source,
                    binary_digest,
                    args.install_dir,
                    parent_fd=install_fd,
                )
            )
            require_directory_identity(args.cache_directory, parent)
            if install_fd is not None:
                require_directory_identity(args.install_dir, install_fd)
            commit()
    _unlink_legacy_archive(parent)


def _download_and_stage_binary(
    parent: int,
    args: argparse.Namespace,
    location: str,
    archive_digest: str,
    binary_digest: str,
) -> None:
    import secrets

    temp_archive = args.cache_directory / f".insomnia-archive-{secrets.token_hex(12)}"
    with ExitStack() as stack:
        cache_commit: Callable[[], Path] | None = None

        def _extract_and_verify(stream: BinaryIO) -> None:
            nonlocal cache_commit
            cache_commit = stack.enter_context(
                staged_single_binary_from_stream(
                    stream,
                    args.cache_directory,
                    expected_digest=binary_digest,
                    destination_dir_fd=parent,
                )
            )

        try:
            _download_archive(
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
            if cache_commit is None:
                raise ValueError(BINARY_SHA_ERROR)
            _commit_verified_binary(parent, args, cache_commit, binary_digest)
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
        entry_stat = os.stat(archive, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(entry_stat.st_mode):
        raise ValueError("Installer input must be a regular file")
    committing = False
    try:
        with (
            snapshot_verified_stream(archive, digest, archive_dir_fd=parent) as stream,
            ExitStack() as stack,
        ):
            committing = True
            try:
                cache_commit = stack.enter_context(
                    staged_single_binary_from_stream(
                        stream,
                        args.cache_directory,
                        expected_digest=binary_digest,
                        destination_dir_fd=parent,
                    )
                )
            except ValueError as error:
                if not args.offline_install and str(error) == BINARY_SHA_ERROR:
                    return False
                raise
            _commit_verified_binary(parent, args, cache_commit, binary_digest)
        return True
    except (OSError, ValueError):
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
    with open_directory(args.cache_directory, create=True) as parent:
        if binary_digest:
            cache_exists = _try_cache_hit(
                parent, args, _INSO_BINARY_NAME, binary_digest, is_binary=True
            )
            if cache_exists is None:
                return
            if _try_install_legacy_archive(parent, args, digest, binary_digest):
                return
            if cache_exists and args.offline_install:
                raise ValueError(BINARY_SHA_ERROR)
            _download_and_stage_binary(parent, args, location, digest, binary_digest)
            return
        cache_exists = _try_cache_hit(
            parent, args, _ARCHIVE_CACHE_NAME, digest, is_binary=False
        )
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
            _download_archive(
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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", required=True)
    parser.add_argument("--inso-sha256", default="")
    parser.add_argument("--inso-archive", default="")
    parser.add_argument("--cache-directory", type=Path, required=True)
    parser.add_argument("--install-dir", type=Path)
    parser.add_argument("--download-token-origin", default="")
    parser.add_argument("--download-origin", action="append", default=[])
    parser.add_argument("--offline-install", action=_STORE_TRUE)
    parser.add_argument("--cache-key", action=_STORE_TRUE)
    parser.add_argument("--emit-output", action=_STORE_TRUE)
    parser.add_argument("--verify-file", type=Path)
    return parser


def _run_verify_file(
    args: argparse.Namespace, parser: argparse.ArgumentParser, version: str
) -> None:
    import hashlib

    _check_runner_paths(args.cache_directory, args.verify_file.parent)
    expected_digest(args.asset, MANIFEST, args.inso_sha256)
    binary_digest = expected_binary_digest(
        args.asset, MANIFEST, inso_archive=args.inso_archive
    )
    if not binary_digest:
        parser.exit(1, "")
    entry_name = args.verify_file.name
    with ExitStack() as stack:
        parent_fd = stack.enter_context(open_directory(args.verify_file.parent))
        source = stack.enter_context(regular_file(Path(entry_name), dir_fd=parent_fd))
        entry_stat = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(entry_stat.st_mode)
            or (entry_stat.st_mode & 0o022)
            or (hasattr(os, "getuid") and entry_stat.st_uid not in (0, os.getuid()))
        ):
            parser.exit(1, "")
        hasher = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
        require_directory_identity(args.verify_file.parent, parent_fd)
        if hasher.hexdigest() != binary_digest:
            parser.exit(1, "")
    print(version)


def _run_main(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    match = re.fullmatch(
        r"inso-(linux-x64|macos)-(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\.(?:tar\.xz|zip)",
        args.asset,
    )
    if not match:
        raise ValueError("Invalid Inso release asset name")
    version, platform_name = match[2], match[1]
    if args.verify_file is not None:
        _run_verify_file(args, parser, version)
        return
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
                version,
                platform_name,
                digest,
                args.inso_archive,
                binary_digest=binary_digest,
            )
        )
        return
    location = (
        args.inso_archive
        or f"https://github.com/Kong/insomnia/releases/download/core%40{version}/{args.asset}"
    )
    _install_cached_release(args, location, digest, binary_digest=binary_digest)
    if args.emit_output:
        lines = (
            ["verified-binary=true", f"version={version}"]
            if binary_digest
            else ["verified-binary=false"]
        )
        print("\n".join(lines))


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    try:
        _run_main(args, parser)
    except (OSError, ValueError, RuntimeError) as error:
        reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        parser.exit(1, f"Inso installation failed: {reason}\n")
    except Exception as error:
        import tarfile
        import zipfile

        if isinstance(error, (tarfile.TarError, zipfile.BadZipFile)):
            parser.exit(1, f"Inso installation failed: {type(error).__name__}\n")
        raise


if __name__ == "__main__":
    main()
