"""Install an Inso binary only from an explicitly verified release archive."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import tarfile
from typing import BinaryIO, Callable
import zipfile

from install_runtime import download_archive
from runtime_bundle import (
    extract_single_binary_from_stream,
    require_digest,
    runner_path,
    sha256_file,
    open_directory,
    regular_file,
    require_directory_identity,
    snapshot_verified_fileobj,
    snapshot_verified_stream,
    staged_single_binary_from_stream,
)

MANIFEST = Path(__file__).resolve().parents[1] / "inso-checksums.json"


def expected_digest(asset: str, manifest: Path, supplied: str = "") -> str:
    with regular_file(manifest) as stream:
        contents = stream.read(64 * 1024 + 1)
    if len(contents) > 64 * 1024:
        raise ValueError("Bundled SHA-256 manifest is too large")
    checksums = json.loads(contents)
    if not isinstance(checksums, dict):
        raise ValueError("Invalid bundled SHA-256 manifest")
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


def cache_identity(version: str, platform: str, digest: str, archive: str = "") -> str:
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
    if os.environ.get("RUNNER_TEMP"):
        root = Path(os.environ["RUNNER_TEMP"])
        runner_path(archive_path, root)
        if install_dir:
            runner_path(install_dir, root)


def _try_install_from_cache(
    parent: int, args: argparse.Namespace, digest: str
) -> bool | None:
    archive = Path("archive")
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
            if str(error) not in (
                "Archive failed SHA-256 verification",
                "Archive size limit exceeded",
            ):
                raise
            return True
        require_directory_identity(args.cache_directory, parent)
        extract_single_binary_from_stream(stream, args.install_dir)
        return None


def _install_cached_release(
    args: argparse.Namespace, location: str, digest: str
) -> None:
    with open_directory(args.cache_directory, create=True) as parent:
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
                args.cache_directory / "archive",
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset", required=True)
    parser.add_argument("--inso-sha256", default="")
    parser.add_argument("--inso-archive", default="")
    parser.add_argument("--cache-directory", type=Path, required=True)
    parser.add_argument("--install-dir", type=Path)
    parser.add_argument("--download-token-origin", default="")
    parser.add_argument("--download-origin", action="append", default=[])
    parser.add_argument("--offline-install", action="store_true")
    parser.add_argument("--cache-key", action="store_true")
    args = parser.parse_args()
    try:
        match = re.fullmatch(
            r"inso-(linux-x64|macos)-(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\.(?:tar\.xz|zip)",
            args.asset,
        )
        if not match:
            raise ValueError("Invalid Inso release asset name")
        _check_runner_paths(args.cache_directory, args.install_dir)
        digest = expected_digest(args.asset, MANIFEST, args.inso_sha256)
        if args.inso_archive and not args.inso_sha256:
            raise ValueError("A custom inso-archive requires explicit inso-sha256")
        if args.cache_key:
            print(cache_identity(match[2], match[1], digest, args.inso_archive))
            return
        location = (
            args.inso_archive
            or f"https://github.com/Kong/insomnia/releases/download/core%40{match[2]}/{args.asset}"
        )
        _install_cached_release(args, location, digest)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        parser.exit(1, f"Inso installation failed: {reason}\n")


if __name__ == "__main__":
    main()
