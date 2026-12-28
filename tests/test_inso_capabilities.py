import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from insomnia_run.models import InsoCollectionOptions
from insomnia_run.runner import InsoConfigurationError, InsoRunner


@pytest.mark.parametrize("version", ["12.2.0", "12.6.0", "13.1.0", "13.3.1"])
def test_verified_bundled_version_does_not_start_a_help_process(monkeypatch, version):
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        assert "--help" not in cmd
        Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps({"executions": []}))
        return CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    report = InsoRunner(verified_version=version).run_collection(
        InsoCollectionOptions(working_dir="fixture")
    )
    assert report.complete
    assert report.source == "native"
    assert len(calls) == 1


@pytest.mark.parametrize("version", [None, "11.0.0", "13.3.2", "unknown"])
def test_unknown_version_keeps_capability_discovery(monkeypatch, version):
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    assert InsoRunner(verified_version=version)._supports_native_report()
    assert calls == [["inso", "run", "collection", "--help"]]


def test_output_capability_accepts_a_short_option_alias(monkeypatch):
    monkeypatch.setattr(
        InsoRunner,
        "_run_command",
        staticmethod(
            lambda cmd, timeout: CompletedProcess(cmd, 0, "  -o, --output <file>\n", "")
        ),
    )
    assert InsoRunner()._supports_native_report()


def test_capability_cache_reuses_probe_and_invalidates_on_binary_change(
    tmp_path, monkeypatch
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho '  --output <file>'\n")
    inso.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    cache_dir = tmp_path / "insomnia-run-inso"
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    first = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=tmp_path,
    )
    assert first._supports_native_report() is True
    assert len(calls) == 1
    cache_file = cache_dir / ".capability-cache.json"
    assert (cache_file.stat().st_mode & 0o777) == 0o600

    second = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=tmp_path,
    )
    assert second._supports_native_report() is True
    assert len(calls) == 1

    inso.write_text("#!/bin/sh\necho '  --output <file> updated'\n")
    inso.chmod(0o755)
    assert second._supports_native_report() is True
    assert len(calls) == 2


def test_capability_cache_fails_open_on_symlink_escape_or_corrupt_json(
    tmp_path, monkeypatch
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho '  --output <file>'\n")
    inso.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    root = tmp_path / "runner"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    escape = root / "insomnia-run-inso"
    escape.symlink_to(outside)
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=escape,
        capability_cache_root=root,
    )
    assert runner._supports_native_report() is True
    assert len(calls) == 1
    assert not list(outside.iterdir())

    safe_dir = root / "safe"
    safe_dir.mkdir()
    (safe_dir / ".capability-cache.json").write_text("{corrupt")
    runner2 = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=safe_dir,
        capability_cache_root=root,
    )
    assert runner2._supports_native_report() is True
    assert len(calls) == 2


def test_capability_cache_rejects_deeply_nested_json_and_fifo(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho '  --output <file>'\n")
    inso.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    cache_dir = tmp_path / "insomnia-run-inso"
    cache_dir.mkdir()
    cache_file = cache_dir / ".capability-cache.json"
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=tmp_path,
    )

    cache_file.write_text("[" * 1100 + "0" + "]" * 1100)
    assert runner._supports_native_report() is True
    assert len(calls) == 1

    cache_file.unlink()
    import os

    os.mkfifo(cache_file)
    assert runner._supports_native_report() is True
    assert len(calls) == 2


def test_capability_cache_resists_directory_swap_to_outside_root(tmp_path, monkeypatch):
    import os

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho '  --output <file>'\n")
    inso.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    root = tmp_path / "runner"
    cache_dir = root / "insomnia-run-inso"
    cache_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )
    fingerprint = runner._inso_fingerprint()
    (outside / ".capability-cache.json").write_text(
        json.dumps({"fingerprint": fingerprint, "native_report": False})
    )
    original_open_child_dir = InsoRunner._open_child_dir
    swapped = False

    def swap_then_open(parent_fd, name, flags, *, create):
        nonlocal swapped
        if not swapped and name == cache_dir.name:
            swapped = True
            cache_dir.rename(root / "moved")
            cache_dir.symlink_to(outside, target_is_directory=True)
        return original_open_child_dir(parent_fd, name, flags, create=create)

    monkeypatch.setattr(InsoRunner, "_open_child_dir", staticmethod(swap_then_open))

    assert runner._supports_native_report() is True
    assert swapped is True
    assert len(calls) == 1
    assert (
        json.loads((outside / ".capability-cache.json").read_text())["native_report"]
        is False
    )
    assert os.path.islink(cache_dir)


def test_capability_cache_invalidates_on_same_size_update_with_restored_mtime(
    tmp_path, monkeypatch
):
    import os
    import time

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho old-bin\n")
    inso.chmod(0o755)
    orig_stat = inso.stat()
    root = tmp_path / "runner_temp"
    cache_dir = root / "cache"
    root.mkdir()
    monkeypatch.setenv("PATH", str(fake_bin))

    outputs = iter(["no native flag\n", "  --output <file>\n"])
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, next(outputs), "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )
    assert runner._supports_native_report() is False
    assert len(calls) == 1

    # Sleep briefly so ctime_ns advances while size and mtime_ns stay identical.
    time.sleep(0.01)
    inso.write_text("#!/bin/sh\necho new-bin\n")
    inso.chmod(0o755)
    os.utime(inso, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    new_stat = inso.stat()
    assert new_stat.st_size == orig_stat.st_size
    assert new_stat.st_mtime_ns == orig_stat.st_mtime_ns
    assert new_stat.st_ctime_ns != orig_stat.st_ctime_ns

    assert runner._supports_native_report() is True
    assert len(calls) == 2
    assert runner._supports_native_report() is True
    assert len(calls) == 2


def test_capability_probe_raises_when_binary_changes_mid_probe(tmp_path, monkeypatch):
    import time

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho old-bin\n")
    inso.chmod(0o755)
    root = tmp_path / "runner_temp"
    cache_dir = root / "cache"
    root.mkdir()
    monkeypatch.setenv("PATH", str(fake_bin))

    def execute(cmd, timeout):
        time.sleep(0.01)
        inso.write_text("#!/bin/sh\necho replaced-binary\n")
        inso.chmod(0o755)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )
    with pytest.raises(InsoConfigurationError, match="changed during capability"):
        runner._supports_native_report()
    assert not (cache_dir / ".capability-cache.json").exists()


def test_capability_cache_rejects_bool_float_fingerprint_and_world_writable_dir(
    tmp_path, monkeypatch
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho ok\n")
    inso.chmod(0o755)
    root = tmp_path / "runner_temp"
    cache_dir = root / "cache"
    cache_dir.mkdir(parents=True)
    monkeypatch.setenv("PATH", str(fake_bin))

    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )
    fp = runner._inso_fingerprint()
    assert fp is not None
    spoofed = list(fp)
    spoofed[4] = float(fp[4])
    (cache_dir / ".capability-cache.json").write_text(
        json.dumps({"fingerprint": spoofed, "native_report": True})
    )
    assert runner._read_capability_cache(fp) is None

    (cache_dir / ".capability-cache.json").write_text(
        json.dumps({"fingerprint": fp, "native_report": True})
    )
    cache_dir.chmod(0o777)
    try:
        assert runner._read_capability_cache(fp) is None
    finally:
        cache_dir.chmod(0o700)


def test_capability_cache_handles_symlinked_root_and_rejects_writable_root(
    tmp_path, monkeypatch
):
    import os

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho ok\n")
    inso.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))

    real_parent = tmp_path / "private" / "var"
    real_parent.mkdir(parents=True)
    link_parent = tmp_path / "var"
    link_parent.symlink_to(real_parent, target_is_directory=True)
    root = link_parent / "runner"
    root.mkdir()
    cache_dir = root / "cache"
    monkeypatch.setattr(
        InsoRunner,
        "_run_command",
        staticmethod(
            lambda cmd, timeout: CompletedProcess(cmd, 0, "  --output <file>\n", "")
        ),
    )
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )
    assert runner._supports_native_report() is True
    assert (cache_dir / ".capability-cache.json").is_file()

    root.chmod(0o777)
    try:
        assert runner._open_capability_cache_dir(create=False) is None
    finally:
        root.chmod(0o700)

    real_parent.chmod(0o777)
    try:
        fd = runner._open_capability_cache_dir(create=False)
        if fd is not None:
            os.close(fd)
        assert fd is None
    finally:
        real_parent.chmod(0o700)


def test_capability_cache_distinguishes_launcher_aliases(tmp_path, monkeypatch):
    alias_a = tmp_path / "alias_a"
    alias_b = tmp_path / "alias_b"
    alias_a.mkdir()
    alias_b.mkdir()
    launcher = tmp_path / "launcher.sh"
    launcher.write_text('#!/bin/sh\necho "  --output <file>"\n')
    launcher.chmod(0o755)
    (alias_a / "inso").symlink_to(launcher)
    (alias_b / "inso").symlink_to(launcher)

    root = tmp_path / "runner_temp"
    cache_dir = root / "cache"
    cache_dir.mkdir(parents=True)
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )

    monkeypatch.setenv("PATH", str(alias_a))
    fp_a = runner._inso_fingerprint()
    assert runner._supports_native_report() is True
    assert len(calls) == 1

    monkeypatch.setenv("PATH", str(alias_b))
    fp_b = runner._inso_fingerprint()
    assert fp_a is not None
    assert fp_b is not None
    assert fp_a[0] != fp_b[0]
    assert fp_a[1] != fp_b[1]
    assert fp_a[2:] == fp_b[2:]
    assert runner._supports_native_report() is True
    assert len(calls) == 2

    holder = tmp_path / "holder"
    holder.mkdir()
    env_a = tmp_path / "env_a"
    env_b = tmp_path / "env_b"
    (env_a / "sub").mkdir(parents=True)
    (env_b / "sub").mkdir(parents=True)
    (env_a / "inso").symlink_to(launcher)
    (env_b / "inso").symlink_to(launcher)
    (holder / "link_a").symlink_to(env_a / "sub", target_is_directory=True)
    (holder / "link_b").symlink_to(env_b / "sub", target_is_directory=True)
    monkeypatch.setenv("PATH", str(holder / "link_a" / ".."))
    dotdot_a = runner._inso_fingerprint()
    monkeypatch.setenv("PATH", str(holder / "link_b" / ".."))
    dotdot_b = runner._inso_fingerprint()
    assert dotdot_a is not None
    assert dotdot_b is not None
    assert dotdot_a[0] == dotdot_b[0]
    assert dotdot_a[1] != dotdot_b[1]

    dyn = tmp_path / "dyn"
    dyn.symlink_to(env_a, target_is_directory=True)
    monkeypatch.setenv("PATH", str(dyn))
    dyn_a = runner._inso_fingerprint()
    dyn.unlink()
    dyn.symlink_to(env_b, target_is_directory=True)
    dyn_b = runner._inso_fingerprint()
    assert dyn_a is not None
    assert dyn_b is not None
    assert dyn_a[0] == dyn_b[0]
    assert dyn_a[1] != dyn_b[1]


def test_capability_cache_ignores_symlink_loop_runtime_error_and_writable_file(
    tmp_path, monkeypatch
):
    from pathlib import Path

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    inso = fake_bin / "inso"
    inso.write_text("#!/bin/sh\necho ok\n")
    inso.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))

    root = tmp_path / "runner_temp"
    cache_dir = root / "cache"
    cache_dir.mkdir(parents=True)
    calls = []

    def execute(cmd, timeout):
        calls.append(cmd)
        return CompletedProcess(cmd, 0, "  --output <file>\n", "")

    monkeypatch.setattr(InsoRunner, "_run_command", staticmethod(execute))
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )
    fp = runner._inso_fingerprint()
    assert fp is not None
    cache_file = cache_dir / ".capability-cache.json"
    cache_file.write_text(json.dumps({"fingerprint": fp, "native_report": True}))
    cache_file.chmod(0o666)
    try:
        assert runner._read_capability_cache(fp) is None
    finally:
        cache_file.chmod(0o600)

    def raise_loop(self, strict=False):
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", raise_loop)
    assert runner._open_capability_cache_dir(create=False) is None
    assert runner._supports_native_report() is True
    assert len(calls) == 1


def test_walk_capability_parts_avoids_double_close_and_child_leak_on_close_error(
    tmp_path, monkeypatch
):
    import os

    root = tmp_path / "runner_temp"
    cache_dir = root / "cache"
    cache_dir.mkdir(parents=True)
    runner = InsoRunner(
        verified_version="13.4.0",
        capability_cache_dir=cache_dir,
        capability_cache_root=root,
    )
    real_open = os.open
    real_close = os.close
    opened_fds: list[int] = []
    close_counts: dict[int, int] = {}

    def tracked_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        opened_fds.append(fd)
        return fd

    def fail_first_close(fd):
        close_counts[fd] = close_counts.get(fd, 0) + 1
        real_close(fd)
        if len(close_counts) == 1:
            raise OSError(5, "Simulated EIO on close")

    monkeypatch.setattr(os, "open", tracked_open)
    monkeypatch.setattr(os, "close", fail_first_close)
    with pytest.raises(OSError, match="Simulated EIO"):
        runner._open_capability_cache_dir(create=False)
    assert all(count == 1 for count in close_counts.values())
    assert set(opened_fds) == set(close_counts)
