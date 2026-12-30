"""Verify runtime identities and extract only bounded regular archive files."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import io
import json
from itertools import chain
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile
from typing import TYPE_CHECKING, Any, IO, BinaryIO, Callable, Iterator

if TYPE_CHECKING:
    import tarfile


MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 10_000
SNAPSHOT_MEMORY_LIMIT = 128 * 1024 * 1024
_O_NOFOLLOW_ATTR = "O_NOFOLLOW"
_RUNNER_TEMP_ENV = "RUNNER_TEMP"
_UTF8 = "utf-8"
ARCHIVE_SIZE_ERROR = "Archive size limit exceeded"
BINARY_SHA_ERROR = "Inso binary failed SHA-256 verification"
MANIFEST_NAME = "manifest.json"
LOCK_NAME = "uv.lock"
REQUIREMENTS_NAME = "requirements.txt"


def runner_path(path: Path, runner_temp: Path) -> Path:
    root = runner_temp.resolve(strict=True)
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError("Installer-managed files must stay inside RUNNER_TEMP")
    return resolved


def require_digest(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError(
            "A trusted SHA-256 digest (64 hexadecimal characters) is required"
        )
    return value.lower()


def _check_directory_permissions(
    descriptor: int, *, temporary_anchor: bool, runner_anchor: bool = False
) -> None:
    metadata = os.fstat(descriptor)
    container_mount = runner_anchor and os.getuid() == 0
    if metadata.st_uid not in (0, os.getuid()) and not container_mount:
        raise ValueError("Installer directory must belong to the current user or root")
    shared_sticky = (
        temporary_anchor
        and metadata.st_uid == 0
        and bool(metadata.st_mode & stat.S_ISVTX)
    )
    if metadata.st_mode & 0o022 and not shared_sticky:
        raise ValueError("Installer directory must not be writable by other users")


def _anchor_candidates() -> list[Path]:
    primary: list[Path] = []
    for value in (os.environ.get(_RUNNER_TEMP_ENV, ""), tempfile.gettempdir()):
        if value:
            candidate = Path(os.path.abspath(value))
            primary.append(candidate)
            primary.append(candidate.resolve())
    darwin_aliases = (
        [Path(os.sep, "tmp"), Path(os.sep, "var", "tmp")]
        if sys.platform == "darwin"
        else []
    )
    parents = [parent for path in tuple(primary) for parent in path.parents]
    return list(dict.fromkeys((*primary, *darwin_aliases, *parents)))


def _directory_anchor(path: Path) -> tuple[Path, Path, bool]:
    absolute = Path(os.path.abspath(path))
    roots = _anchor_candidates()
    root = Path(absolute.anchor)
    relative = absolute.relative_to(root)
    for candidate in roots:
        candidate = Path(os.path.abspath(candidate))
        if absolute.is_relative_to(candidate):
            root = candidate.resolve(strict=True)
            relative = absolute.relative_to(candidate)
            break
    temporary_anchor = root in {candidate.resolve() for candidate in roots}
    return root, relative, temporary_anchor


def _open_child_directory(parent: int, name: str, flags: int, *, create: bool) -> int:
    try:
        return os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
        os.mkdir(name, mode=0o700, dir_fd=parent)
        return os.open(name, flags, dir_fd=parent)


@contextmanager
def open_directory(path: Path, *, create: bool = False) -> Iterator[int]:
    root, relative, temporary_anchor = _directory_anchor(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        runner_temp = os.environ.get(_RUNNER_TEMP_ENV)
        runner_anchor = bool(runner_temp and root == Path(runner_temp).resolve())
        _check_directory_permissions(
            descriptor, temporary_anchor=temporary_anchor, runner_anchor=runner_anchor
        )
        system_walk = root == Path(path.absolute().anchor)
        for index, part in enumerate(relative.parts):
            child = _open_child_directory(descriptor, part, flags, create=create)
            old_fd = descriptor
            descriptor = child
            os.close(old_fd)
            _check_directory_permissions(
                descriptor,
                temporary_anchor=system_walk and index < len(relative.parts) - 1,
            )
            if os.fstat(descriptor).st_mode & stat.S_ISVTX:
                system_walk = False
        yield descriptor
    finally:
        os.close(descriptor)


def require_directory_identity(path: Path, descriptor: int) -> None:
    if not os.path.samestat(os.fstat(descriptor), path.stat(follow_symlinks=False)):
        raise ValueError("Installer destination parent changed during writing")


@contextmanager
def regular_file(path: Path, *, dir_fd: int | None = None) -> Iterator[BinaryIO]:
    if dir_fd is not None and (path.name != str(path) or path.name in ("", ".", "..")):
        raise ValueError("Managed file must name a single directory entry")
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, _O_NOFOLLOW_ATTR, 0) | getattr(os, "O_NONBLOCK", 0),
        dir_fd=dir_fd,
    )
    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Installer input must be a regular file")
        yield stream


def sha256_stream(stream: IO[bytes]) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def sha256_file(path: Path, *, dir_fd: int | None = None) -> str:
    with regular_file(path, dir_fd=dir_fd) as stream:
        return sha256_stream(stream)


def read_json_object(
    path: Path,
    *,
    max_bytes: int = 64 * 1024,
    label: str = "manifest",
    unique_keys: bool = False,
    utf8_strict: bool = True,
) -> dict[str, Any]:
    with regular_file(path) as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"{label} is too large")
    kwargs: dict[str, Any] = (
        {"object_pairs_hook": _unique_object} if unique_keys else {}
    )
    payload: str | bytes = raw.decode(_UTF8) if utf8_strict else raw
    parsed = json.loads(payload, **kwargs)
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid {label}")
    return parsed


def _member_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (
        not name
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or ":" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        or path == PurePosixPath(".")
    ):
        raise ValueError("Unsafe archive member path")
    return path


def _copy_bounded_stream(
    stream: IO[bytes],
    size: int,
    output: IO[bytes] | None = None,
    digest: Any = None,
) -> None:
    remaining = size
    while remaining:
        block = stream.read(min(remaining, 1024 * 1024))
        if not block:
            raise ValueError("Archive member is shorter than its declared size")
        if digest is not None:
            digest.update(block)
        if output is not None:
            output.write(block)
        remaining -= len(block)
    if stream.read(1):
        raise ValueError("Archive member exceeds its declared size")


def _write_member(stream: IO[bytes], destination: Path, size: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with destination.open("xb") as output:
        os.chmod(destination, 0o600)
        _copy_bounded_stream(stream, size, output=output)


def _walk_zip_stream(
    stream: BinaryIO,
    register: Callable[[str, int, bool], PurePosixPath],
    on_dir: Callable[[PurePosixPath], None],
    on_file: Callable[[PurePosixPath, IO[bytes], int], None],
    max_members: int,
) -> None:
    import zipfile

    with zipfile.ZipFile(stream) as source:
        for count, member in enumerate(source.infolist(), 1):
            if count > max_members:
                raise ValueError("Archive member limit exceeded")
            if member.is_dir() and member.filename in (".", "./"):
                continue
            mode = member.external_attr >> 16
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(
                    "Archives may contain only directories and regular files"
                )
            path = register(member.filename, member.file_size, member.is_dir())
            if member.is_dir():
                on_dir(path)
            else:
                with source.open(member) as member_stream:
                    on_file(path, member_stream, member.file_size)


def _validate_tar_member(member: tarfile.TarInfo) -> bool:
    if member.isdir() and member.name in (".", "./"):
        return True
    if not member.isdir() and not member.isfile():
        raise ValueError("Archives may contain only directories and regular files")
    if member.sparse is not None:
        raise ValueError("Sparse archive members are not supported")
    return False


def _walk_tar_stream(
    stream: BinaryIO,
    register: Callable[[str, int, bool], PurePosixPath],
    on_dir: Callable[[PurePosixPath], None],
    on_file: Callable[[PurePosixPath, IO[bytes], int], None],
    max_members: int,
) -> None:
    import tarfile

    with tarfile.open(fileobj=stream, mode="r|*", bufsize=1024 * 1024) as source:
        for count, member in enumerate(source, 1):
            if count > max_members:
                raise ValueError("Archive member limit exceeded")
            if _validate_tar_member(member):
                continue
            path = register(member.name, member.size, member.isdir())
            if member.isdir():
                on_dir(path)
                continue
            member_stream = source.extractfile(member)
            if member_stream is None:
                raise ValueError("Missing archive member data")
            with member_stream:
                on_file(path, member_stream, member.size)


def _walk_archive_stream(
    stream: BinaryIO,
    *,
    max_bytes: int,
    max_members: int,
    on_dir: Callable[[PurePosixPath], None],
    on_file: Callable[[PurePosixPath, IO[bytes], int], None],
) -> None:
    seen: dict[str, bool] = {}
    total = 0

    def register(name: str, size: int, directory: bool) -> PurePosixPath:
        nonlocal total
        path = _member_path(name)
        key = path.as_posix().casefold()
        if key in seen:
            raise ValueError("Duplicate archive member path")
        if any(
            seen.get(parent.as_posix().casefold()) is False for parent in path.parents
        ):
            raise ValueError("Archive file conflicts with a directory")
        if not directory and any(item.startswith(key + "/") for item in seen):
            raise ValueError("Archive file conflicts with a directory")
        seen[key] = directory
        total += size
        if size < 0 or total > max_bytes:
            raise ValueError("Archive size or member limit exceeded")
        return path

    import zipfile

    stream.seek(0)
    is_zip = zipfile.is_zipfile(stream)
    stream.seek(0)
    if is_zip:
        _walk_zip_stream(stream, register, on_dir, on_file, max_members)
    else:
        _walk_tar_stream(stream, register, on_dir, on_file, max_members)


def _check_existing_binary(parent: int, binary_name: str) -> None:
    try:
        existing = os.stat(binary_name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(existing.st_mode):
        raise ValueError("Inso destination must be a regular file, not a symlink")


def _open_staged_writer(parent: int, staged: str) -> int:
    return os.open(
        staged,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, _O_NOFOLLOW_ATTR, 0),
        0o600,
        dir_fd=parent,
    )


def _stage_binary_file(
    parent: int,
    staged: str,
    member_stream: IO[bytes],
    size: int,
    expected_digest: str = "",
) -> int:
    descriptor = _open_staged_writer(parent, staged)
    digest = hashlib.sha256() if expected_digest else None
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as output:
            os.fchmod(descriptor, 0o600)
            _copy_bounded_stream(member_stream, size, output=output, digest=digest)
            output.flush()
        if digest is not None and digest.hexdigest() != expected_digest:
            raise ValueError(BINARY_SHA_ERROR)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _validate_binary_name(binary_name: str) -> None:
    if (
        PurePosixPath(binary_name).name != binary_name
        or binary_name in ("", ".", "..")
        or "\\" in binary_name
        or ":" in binary_name
        or any(ord(char) < 32 or ord(char) == 127 for char in binary_name)
    ):
        raise ValueError("Binary name must be a single filename")


def _finalize_staged_binary(staged_fd: int) -> None:
    os.fchmod(staged_fd, 0o700)
    if not os.environ.get(_RUNNER_TEMP_ENV):
        os.fsync(staged_fd)


@contextmanager
def _atomic_binary_staging(
    destination: Path, binary_name: str, parent_fd: int | None
) -> Iterator[tuple[int, str, Callable[[], Path]]]:
    import secrets

    _validate_binary_name(binary_name)
    if parent_fd is None and destination.is_symlink():
        raise ValueError("Inso destination must not be a symlink")
    staged = f".{binary_name}-{secrets.token_hex(12)}"
    parent_cm = (
        open_directory(destination, create=True)
        if parent_fd is None
        else nullcontext(parent_fd)
    )
    with parent_cm as parent:
        _check_existing_binary(parent, binary_name)

        def commit() -> Path:
            if parent_fd is None:
                require_directory_identity(destination, parent)
            os.replace(staged, binary_name, src_dir_fd=parent, dst_dir_fd=parent)
            return destination / binary_name

        try:
            yield parent, staged, commit
        finally:
            try:
                os.unlink(staged, dir_fd=parent)
            except FileNotFoundError:
                pass


def _hash_or_copy(
    source: BinaryIO,
    expected: str,
    max_bytes: int,
    output: IO[bytes] | None = None,
) -> None:
    digest = hashlib.sha256()
    total = 0
    for block in iter(lambda: source.read(1024 * 1024), b""):
        total += len(block)
        if total > max_bytes:
            raise ValueError(ARCHIVE_SIZE_ERROR)
        digest.update(block)
        if output is not None:
            output.write(block)
    if output is not None:
        output.flush()
    if digest.hexdigest() != expected:
        raise ValueError(BINARY_SHA_ERROR)


@contextmanager
def staged_verified_binary_file(
    source: BinaryIO,
    expected_digest: str,
    destination: Path,
    *,
    binary_name: str = "inso",
    max_bytes: int = MAX_ARCHIVE_BYTES,
    parent_fd: int | None = None,
) -> Iterator[Callable[[], Path]]:
    """Copy a binary into a private staged inode, verify SHA-256, and yield commit."""
    expected = require_digest(expected_digest)
    with _atomic_binary_staging(destination, binary_name, parent_fd) as (
        parent,
        staged,
        commit,
    ):
        fd = _open_staged_writer(parent, staged)
        staged_fd: int | None = fd
        try:
            with os.fdopen(fd, "wb", closefd=False) as output:
                os.fchmod(fd, 0o600)
                _hash_or_copy(source, expected, max_bytes, output=output)
            _finalize_staged_binary(fd)
            staged_fd = None
            os.close(fd)
            yield commit
        finally:
            if staged_fd is not None:
                os.close(staged_fd)


@contextmanager
def staged_single_binary_from_stream(
    stream: BinaryIO,
    destination: Path,
    *,
    binary_name: str = "inso",
    expected_digest: str = "",
    max_bytes: int = MAX_ARCHIVE_BYTES,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    destination_dir_fd: int | None = None,
) -> Iterator[Callable[[], Path]]:
    """Validate an archive stream, stage one binary, and yield a commit callable."""
    expected = require_digest(expected_digest) if expected_digest else ""
    with _atomic_binary_staging(destination, binary_name, destination_dir_fd) as (
        parent,
        staged,
        commit,
    ):
        staged_fd: int | None = None

        def on_file(path: PurePosixPath, member_stream: IO[bytes], size: int) -> None:
            nonlocal staged_fd
            if path.name != binary_name:
                _copy_bounded_stream(member_stream, size)
                return
            if staged_fd is not None:
                raise ValueError(
                    "Verified archive must contain exactly one inso binary"
                )
            staged_fd = _stage_binary_file(
                parent, staged, member_stream, size, expected_digest=expected
            )

        try:
            _walk_archive_stream(
                stream,
                max_bytes=max_bytes,
                max_members=max_members,
                on_dir=lambda _path: None,
                on_file=on_file,
            )
            if staged_fd is None:
                raise ValueError(
                    "Verified archive must contain exactly one inso binary"
                )
            _finalize_staged_binary(staged_fd)
            fd = staged_fd
            staged_fd = None
            os.close(fd)
            yield commit
        finally:
            if staged_fd is not None:
                os.close(staged_fd)


def extract_single_binary_from_stream(
    stream: BinaryIO,
    destination: Path,
    *,
    binary_name: str = "inso",
    expected_digest: str = "",
    max_bytes: int = MAX_ARCHIVE_BYTES,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    destination_dir_fd: int | None = None,
) -> Path:
    """Validate an entire archive stream and atomically install one binary."""
    with staged_single_binary_from_stream(
        stream,
        destination,
        binary_name=binary_name,
        expected_digest=expected_digest,
        max_bytes=max_bytes,
        max_members=max_members,
        destination_dir_fd=destination_dir_fd,
    ) as commit:
        return commit()


def _open_snapshot_file(
    scratch_dir: Path | None,
) -> tuple[tempfile.TemporaryDirectory[str], BinaryIO]:
    scratch = tempfile.TemporaryDirectory(prefix=".insomnia-verify-", dir=scratch_dir)
    descriptor: int | None = None
    output: BinaryIO | None = None
    try:
        snapshot = Path(scratch.name) / "archive"
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, _O_NOFOLLOW_ATTR, 0)
        descriptor = os.open(snapshot, flags, 0o600)
        output = os.fdopen(descriptor, "w+b")
        descriptor = None
        os.fchmod(output.fileno(), 0o600)
        return scratch, output
    except BaseException:
        if output is not None:
            output.close()
        elif descriptor is not None:
            os.close(descriptor)
        scratch.cleanup()
        raise


@contextmanager
def snapshot_verified_fileobj(
    source: BinaryIO,
    checksum: str,
    *,
    scratch_dir: Path | None = None,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    memory_limit: int = SNAPSHOT_MEMORY_LIMIT,
) -> Iterator[BinaryIO]:
    """Buffer or spill an open archive stream, verify SHA-256, and yield at offset 0."""
    expected = require_digest(checksum)
    scratch: tempfile.TemporaryDirectory[str] | None = None
    initial_buf = io.BytesIO()
    memory_buf: io.BytesIO | None = initial_buf
    output: BinaryIO = initial_buf
    try:
        digest = hashlib.sha256()
        size = 0
        for block in iter(lambda: source.read(1024 * 1024), b""):
            size += len(block)
            if size > max_bytes:
                raise ValueError(ARCHIVE_SIZE_ERROR)
            if memory_buf is not None and size > memory_limit:
                scratch, disk_output = _open_snapshot_file(scratch_dir)
                old_buf = memory_buf
                memory_buf = None
                output = disk_output
                try:
                    with old_buf.getbuffer() as view:
                        disk_output.write(view)
                finally:
                    old_buf.close()
            digest.update(block)
            output.write(block)
        if digest.hexdigest() != expected:
            raise ValueError("Archive failed SHA-256 verification")
        output.flush()
        if scratch is not None:
            rw_stat = os.fstat(output.fileno())
            output.close()
            with regular_file(Path(scratch.name) / "archive") as ro_output:
                if not os.path.samestat(rw_stat, os.fstat(ro_output.fileno())):
                    raise ValueError("Archive snapshot changed before reading")
                yield ro_output
            return
        output.seek(0)
        yield output
    finally:
        output.close()
        if scratch is not None:
            scratch.cleanup()


@contextmanager
def snapshot_verified_stream(
    archive: Path,
    checksum: str,
    *,
    scratch_dir: Path | None = None,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    archive_dir_fd: int | None = None,
    memory_limit: int = SNAPSHOT_MEMORY_LIMIT,
) -> Iterator[BinaryIO]:
    """Buffer or spill a regular archive, verify SHA-256, and yield at offset 0."""
    require_digest(checksum)
    with (
        regular_file(archive, dir_fd=archive_dir_fd) as source,
        snapshot_verified_fileobj(
            source,
            checksum,
            scratch_dir=scratch_dir,
            max_bytes=max_bytes,
            memory_limit=memory_limit,
        ) as stream,
    ):
        yield stream


def extract_verified(
    archive: Path,
    checksum: str,
    destination: Path,
    *,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    archive_dir_fd: int | None = None,
) -> None:
    """Hash a private snapshot, then atomically expose its validated contents."""
    checksum = require_digest(checksum)
    if destination.exists() or destination.is_symlink():
        raise ValueError("Extraction destination must not exist")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".insomnia-verify-", dir=destination.parent
    ) as scratch:
        extracted = Path(scratch) / "contents"
        extracted.mkdir(mode=0o700)

        def on_dir(path: PurePosixPath) -> None:
            extracted.joinpath(*path.parts).mkdir(
                parents=True, exist_ok=True, mode=0o700
            )

        with snapshot_verified_stream(
            archive,
            checksum,
            scratch_dir=Path(scratch),
            max_bytes=max_bytes,
            archive_dir_fd=archive_dir_fd,
        ) as stream:
            _walk_archive_stream(
                stream,
                max_bytes=max_bytes,
                max_members=max_members,
                on_dir=on_dir,
                on_file=lambda p, s, n: _write_member(
                    s, extracted.joinpath(*p.parts), n
                ),
            )
        if destination.exists() or destination.is_symlink():
            raise ValueError("Extraction destination must not exist")
        extracted.rename(destination)


def source_digest(project: Path) -> str:
    paths = [project / "pyproject.toml"]
    source_paths = list((project / "src").rglob("*"))
    if any(path.is_symlink() for path in source_paths):
        raise ValueError("Source identity must not include symlinks")
    paths.extend(
        path
        for path in source_paths
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    )
    digest = hashlib.sha256()
    for path in sorted(paths):
        if any(
            parent.is_symlink()
            for parent in (path, *path.parents)
            if parent.is_relative_to(project)
        ):
            raise ValueError("Source identity must not include symlinks")
        relative = path.relative_to(project).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(bytes.fromhex(sha256_file(path)))
    return digest.hexdigest()


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate runtime manifest key")
        result[key] = value
    return result


@dataclass(frozen=True)
class VerifiedBundle:
    root: Path
    requirements: Path
    application: Path


def _load_manifest(root: Path) -> dict:
    manifest = read_json_object(
        root / MANIFEST_NAME,
        max_bytes=1024 * 1024,
        label="Runtime manifest",
        unique_keys=True,
    )
    expected = {
        "schema_version",
        "source_sha256",
        "lock_sha256",
        "python_tag",
        "platform",
        "application",
        "files",
    }
    if (
        set(manifest) != expected
        or type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != 1
    ):
        raise ValueError("Unsupported runtime manifest schema")
    return manifest


def _verify_bundle_files(root: Path, files: dict) -> None:
    if not isinstance(files, dict) or not files or len(files) > MAX_ARCHIVE_MEMBERS:
        raise ValueError("Invalid runtime bundle file manifest")
    actual = {
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    }
    if any(path.is_symlink() for path in root.rglob("*")):
        raise ValueError("Runtime bundle must not contain symlinks")
    if actual != set(files) | {MANIFEST_NAME}:
        raise ValueError("Runtime bundle contains missing or unlisted files")
    for name, digest in files.items():
        path = _member_path(name)
        if path.as_posix() != name or (
            name != REQUIREMENTS_NAME
            and (
                len(path.parts) != 2
                or path.parts[0] != "wheels"
                or not name.endswith(".whl")
            )
        ):
            raise ValueError("Unexpected runtime bundle file")
        if not isinstance(digest, str) or sha256_file(root / name) != require_digest(
            digest
        ):
            raise ValueError("Runtime bundle file failed SHA-256 verification")


def _wheel_hashes(files: dict) -> dict[tuple[str, str], str]:
    wheels = {}
    for name in files:
        if name.endswith(".whl"):
            parts = PurePosixPath(name).name.split("-")
            if len(parts) not in (5, 6):
                raise ValueError("Invalid wheel filename")
            key = (re.sub(r"[-_.]+", "-", parts[0]).lower(), parts[1])
            if key in wheels:
                raise ValueError("Duplicate runtime wheel package")
            wheels[key] = files[name]
    return wheels


def _requirement_hashes(requirements: Path) -> dict[tuple[str, str], str]:
    entries = {}
    for line in requirements.read_text(encoding=_UTF8).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.!+_-]*) --hash=sha256:([a-f0-9]{64})",
            line,
        )
        if not match:
            raise ValueError(
                "Runtime requirements must be exact hashed wheel requirements"
            )
        key = (re.sub(r"[-_.]+", "-", match[1]).lower(), match[2])
        if key in entries:
            raise ValueError("Duplicate runtime requirement")
        entries[key] = match[3]
    return entries


def verify_bundle(
    root: Path, project: Path, python_tag: str, platform_tag: str, *, uv: str = "uv"
) -> VerifiedBundle:
    manifest = _load_manifest(root)
    if manifest["source_sha256"] != source_digest(project) or manifest[
        "lock_sha256"
    ] != sha256_file(project / LOCK_NAME):
        raise ValueError("Runtime bundle source/lock identity mismatch")
    if manifest["python_tag"] != python_tag or manifest["platform"] != platform_tag:
        raise ValueError("Runtime bundle Python/platform identity mismatch")
    files = manifest["files"]
    _verify_bundle_files(root, files)
    application = manifest["application"]
    if (
        not isinstance(application, str)
        or application not in files
        or not application.startswith("wheels/insomnia_run-")
    ):
        raise ValueError("Runtime bundle application wheel is missing")
    requirements = root / REQUIREMENTS_NAME
    if REQUIREMENTS_NAME not in files or requirements.stat().st_size > 1024 * 1024:
        raise ValueError("Runtime bundle requirements are missing or too large")
    wheels = _wheel_hashes(files)
    if _requirement_hashes(requirements) != wheels:
        raise ValueError("Runtime requirements do not match the wheelhouse")
    _verify_locked_wheels(project, files, application, uv)
    return VerifiedBundle(root, requirements, root / application)


def _verify_locked_wheels(
    project: Path, files: dict, application: str, uv: str
) -> None:
    import subprocess  # nosec B404 # bundle builds invoke the selected uv executable
    from urllib.parse import unquote, urlsplit

    dependencies = {
        (PurePosixPath(name).name, digest)
        for name, digest in files.items()
        if name.endswith(".whl") and name != application
    }
    if not dependencies:
        return
    # The operator selects uv; it is not collection or downloaded metadata.
    # Execute that program directly with fixed arguments, binding the absolute
    # project path to one option. See test_bundle_lock_binding.py injection cases.
    result = subprocess.run(  # nosec B603 # NOSONAR(S8701, S8705)
        [
            uv,
            "--offline",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--python",
            sys.executable,
            "--format",
            "cyclonedx1.5",
            "--preview-features",
            "sbom-export",
            f"--project={project.resolve(strict=True)}",
        ],
        check=True,
        shell=False,
        capture_output=True,
        text=True,
        env=tool_environment(offline=True),
    )
    exported = json.loads(result.stdout)
    references = chain.from_iterable(
        component.get("externalReferences", [])
        for component in exported.get("components", [])
    )
    authorized = {
        (
            PurePosixPath(unquote(urlsplit(reference["url"]).path)).name,
            digest["content"],
        )
        for reference in references
        if reference.get("type") == "distribution"
        for digest in reference.get("hashes", [])
        if digest.get("alg") == "SHA-256"
    }
    if not dependencies <= authorized:
        raise ValueError("Runtime dependency wheel is not authorized by uv.lock")


def tool_environment(*, offline: bool = False) -> dict[str, str]:
    environment = dict(os.environ, UV_PYTHON_DOWNLOADS="never")
    for name in (
        "INSOMNIA_RUN_DOWNLOAD_TOKEN",
        "INPUT_DOWNLOAD_TOKEN",
        "INSO_DOWNLOAD_TOKEN",
    ):
        environment.pop(name, None)
    if offline:
        environment["UV_OFFLINE"] = "1"
    return environment


def _select_locked_wheel(requirement, lock: dict, supported: dict) -> tuple[str, dict]:
    from urllib.parse import unquote, urlsplit
    from packaging.utils import canonicalize_name, parse_wheel_filename

    if requirement.url or requirement.extras or len(requirement.specifier) != 1:
        raise ValueError("Bundle dependencies must use exact registry wheel versions")
    specifier = next(iter(requirement.specifier))
    if specifier.operator != "==" or "*" in specifier.version:
        raise ValueError("Bundle dependencies must use exact registry wheel versions")
    packages = [
        package
        for package in lock["package"]
        if canonicalize_name(package["name"]) == canonicalize_name(requirement.name)
        and package["version"] == specifier.version
    ]
    if len(packages) != 1:
        raise ValueError(
            "Runtime dependency does not match exactly one lockfile package"
        )
    candidates = []
    for wheel in packages[0].get("wheels", []):
        filename = unquote(PurePosixPath(urlsplit(wheel["url"]).path).name)
        name, version, _, tags = parse_wheel_filename(filename)
        ranks = [supported[tag] for tag in tags if tag in supported]
        if (
            ranks
            and name == canonicalize_name(requirement.name)
            and str(version) == specifier.version
        ):
            candidates.append((min(ranks), filename, wheel))
    if not candidates:
        raise ValueError(
            "Locked runtime dependency has no wheel for the build platform"
        )
    _, filename, selected = min(candidates, key=lambda item: (item[0], item[1]))
    return filename, selected


def _download_dependency_wheels(selection: str, lock: dict, wheels: Path) -> None:
    from packaging.requirements import Requirement
    from packaging.tags import sys_tags
    from install_runtime import download_archive

    supported = {tag: rank for rank, tag in enumerate(sys_tags())}
    for line in selection.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        filename, selected = _select_locked_wheel(requirement, lock, supported)
        wheel_path = wheels / filename
        if PurePosixPath(filename).name != filename or "\\" in filename:
            raise ValueError("Invalid locked wheel filename")
        download_archive(
            selected["url"],
            wheel_path,
            download_origins=("https://files.pythonhosted.org",),
        )
        if sha256_file(wheel_path) != require_digest(
            selected["hash"].removeprefix("sha256:")
        ):
            raise ValueError("Locked dependency wheel failed SHA-256 verification")


def _build_application_wheel(
    project: Path, wheels: Path, uv: str, environment: dict[str, str]
) -> Path:
    import shutil
    import subprocess  # nosec B404 # bundle builds invoke the selected uv executable

    build_dir = wheels.parent / "application"
    subprocess.run(  # nosec B603 # first-party build with fixed uv options
        [
            uv,
            "build",
            "--wheel",
            "--project",
            str(project),
            "--out-dir",
            str(build_dir),
            "--python",
            sys.executable,
            "--no-python-downloads",
        ],
        check=True,
        env=environment,
    )
    application_wheels = list(build_dir.glob("insomnia_run-*.whl"))
    if len(application_wheels) != 1:
        raise ValueError("Bundle build must produce exactly one application wheel")
    application = wheels / application_wheels[0].name
    shutil.copyfile(application_wheels[0], application)
    shutil.rmtree(build_dir)
    return application


def _write_bundle_metadata(
    root: Path, application: Path, source_hash: str, lock_hash: str
) -> dict:
    import sysconfig
    from packaging.utils import parse_wheel_filename

    wheels = sorted((root / "wheels").iterdir())
    requirements = []
    for wheel in wheels:
        name, version, _, _ = parse_wheel_filename(wheel.name)
        requirements.append(f"{name}=={version} --hash=sha256:{sha256_file(wheel)}\n")
    (root / REQUIREMENTS_NAME).write_text("".join(requirements), encoding=_UTF8)
    files = {
        path.relative_to(root).as_posix(): sha256_file(path)
        for path in [root / REQUIREMENTS_NAME, *wheels]
    }
    manifest = {
        "schema_version": 1,
        "source_sha256": source_hash,
        "lock_sha256": lock_hash,
        "python_tag": sys.implementation.cache_tag,
        "platform": sysconfig.get_platform(),
        "application": application.relative_to(root).as_posix(),
        "files": files,
    }
    (root / MANIFEST_NAME).write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding=_UTF8
    )
    return files


def _archive_bundle(root: Path, files: dict, output: Path) -> Path:
    import gzip
    import sysconfig
    import tarfile

    output.mkdir(parents=True, exist_ok=True)
    filename = f"insomnia-run-runtime-{sys.implementation.cache_tag}-{sysconfig.get_platform()}.tar.gz"
    destination = output / filename
    with (
        destination.open("xb") as stream,
        gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for name in sorted([MANIFEST_NAME, *files]):
            path = root / name
            member = tarfile.TarInfo(name)
            member.size = path.stat().st_size
            member.mode = 0o600
            with path.open("rb") as source:
                archive.addfile(member, source)
    return destination


def build_bundle(project: Path, output: Path, *, uv: str = "uv") -> Path:
    """Build a native wheelhouse from the frozen runtime dependency selection."""
    import subprocess  # nosec B404 # bundle builds invoke the selected uv executable
    import sysconfig
    import tomllib

    project = project.resolve(strict=True)
    source_hash = source_digest(project)
    lock_hash = sha256_file(project / LOCK_NAME)
    lock = tomllib.loads((project / LOCK_NAME).read_text(encoding=_UTF8))
    environment = tool_environment()
    selection = subprocess.run(  # nosec B603 # frozen export from the selected project
        [
            uv,
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--no-annotate",
            "--no-header",
            "--format",
            REQUIREMENTS_NAME,
            "--project",
            str(project),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    ).stdout
    with tempfile.TemporaryDirectory(prefix="insomnia-bundle-build-") as scratch:
        root = Path(scratch)
        wheels = root / "wheels"
        wheels.mkdir(mode=0o700)
        _download_dependency_wheels(selection, lock, wheels)
        application = _build_application_wheel(project, wheels, uv, environment)
        files = _write_bundle_metadata(root, application, source_hash, lock_hash)
        verify_bundle(
            root, project, sys.implementation.cache_tag, sysconfig.get_platform(), uv=uv
        )
        return _archive_bundle(root, files, output)
