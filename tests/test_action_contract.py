"""Public metadata and executable bootstrap contracts of the composite action."""

import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml


ACTION_YAML = Path(__file__).resolve().parents[1] / "action.yml"
ROOT = ACTION_YAML.parent


def load_action():
    return yaml.safe_load(ACTION_YAML.read_text())


def step_by_name(action, name):
    return next(step for step in action["runs"]["steps"] if step.get("name") == name)


def run_step(step, tmp_path, **overrides):
    env = {
        **os.environ,
        **{key: str(value) for key, value in step.get("env", {}).items()},
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "HOME": str(tmp_path),
        "RUNTIME_BUNDLE": "",
        "RUNTIME_BUNDLE_SHA256": "",
    }
    env.update(overrides)
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def executable(tmp_path, name, script):
    path = tmp_path / name
    path.write_text("#!/bin/bash\n" + script)
    path.chmod(0o755)
    return path


def test_external_actions_are_pinned_to_immutable_commits():
    for step in load_action()["runs"]["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", step["uses"])


def test_shell_inputs_are_passed_through_environment_not_inline_expressions():
    for step in load_action()["runs"]["steps"]:
        if "run" in step:
            assert "${{" not in step["run"]


def test_uv_bootstrap_version_matches_the_first_party_build_backend():
    action = load_action()
    setup = step_by_name(action, "Setup uv")
    check = step_by_name(action, "Check uv")
    version = str(setup["with"]["version"])

    assert check["env"]["INSOMNIA_RUN_UV_VERSION"] == version
    assert (
        f'"uv_build=={version}"' in (ACTION_YAML.parent / "pyproject.toml").read_text()
    )
    assert setup["with"].get("checksum")
    assert "github-com-token" in setup["with"]["github-token"]
    assert "inputs.github-token" not in setup["with"]["github-token"]
    assert "github.server_url == 'https://github.com'" in setup["with"]["github-token"]
    assert "offline-install" in setup["with"]["enable-cache"]
    for untrusted_event in ("issue_comment", "pull_request_target"):
        assert untrusted_event in setup["with"]["save-cache"]


@pytest.mark.parametrize(
    "bundle,expected", [("", "system"), ("runtime.tar.gz", "3.14.8")]
)
def test_bundle_bootstrap_selects_compatible_python(tmp_path, bundle, expected):
    step = step_by_name(load_action(), "Check uv")
    version = step["env"]["INSOMNIA_RUN_UV_VERSION"]
    executable(tmp_path, "uv", f"printf 'uv {version}\\n'\n")
    result = run_step(
        step,
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        OFFLINE_INSTALL="false",
        PYTHON_VERSION="system",
        RUNTIME_BUNDLE=bundle,
        RUNTIME_BUNDLE_SHA256="a" * 64 if bundle else "",
    )
    assert result.returncode == 0, result.stderr
    lines = (tmp_path / "output").read_text().splitlines()
    assert f"python-version={expected}" in lines
    assert f"needs-venv={'true' if bundle else 'false'}" in lines
    assert (
        step_by_name(load_action(), "Verify Python Requirements")["env"][
            "PYTHON_VERSION"
        ]
        == "${{ steps.check-uv.outputs.python-version }}"
    )


@pytest.mark.parametrize("offline", ["TRUE", "False", "", "typo"])
def test_invalid_offline_setting_fails_before_bootstrap(tmp_path, offline):
    result = run_step(
        step_by_name(load_action(), "Check uv"),
        tmp_path,
        OFFLINE_INSTALL=offline,
        PYTHON_VERSION="system",
    )
    assert result.returncode != 0
    assert "offline-install must be true or false" in result.stdout
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("matching", [True, False])
@pytest.mark.parametrize("offline", ["true", "false"])
def test_uv_bootstrap_uses_exact_preinstalled_version_or_fails_offline(
    tmp_path, matching, offline
):
    step = step_by_name(load_action(), "Check uv")
    wanted = step["env"]["INSOMNIA_RUN_UV_VERSION"]
    executable(tmp_path, "uv", f"printf 'uv {wanted if matching else '0.0.1'}\\n'\n")

    result = run_step(
        step,
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        OFFLINE_INSTALL=offline,
        PYTHON_VERSION="3.14.8",
        RUNNER_OS="Linux",
        RUNNER_ARCH="X64",
    )

    if offline == "true" and not matching:
        assert result.returncode != 0
        assert not (tmp_path / "output").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "output").read_text().splitlines() == [
            f"needs-setup={str(not matching).lower()}",
            "needs-venv=true",
            "python-version=3.14.8",
        ]


def test_default_system_path_skips_uv_probe_and_venv(tmp_path):
    action = load_action()
    step = step_by_name(action, "Check uv")
    install = step_by_name(action, "Install insomnia-run")
    assert install.get("if") == "steps.check-uv.outputs.needs-venv == 'true'"

    no_uv_dir = tmp_path / "no-uv"
    no_uv_dir.mkdir()
    uv_called = tmp_path / "uv_called"
    executable(no_uv_dir, "uv", f'touch "{uv_called}"\nexit 99\n')
    result = run_step(
        step,
        tmp_path,
        PATH=f"{no_uv_dir}:{os.environ['PATH']}",
        OFFLINE_INSTALL="true",
        PYTHON_VERSION="system",
        RUNTIME_BUNDLE="",
        RUNTIME_BUNDLE_SHA256="",
        RUNNER_OS="Linux",
        RUNNER_ARCH="ARM64",
    )
    assert result.returncode == 0, result.stderr
    assert not uv_called.exists()
    assert (tmp_path / "output").read_text().splitlines() == [
        "needs-setup=false",
        "needs-venv=false",
        "python-version=system",
    ]


@pytest.mark.parametrize(
    "bundle,digest",
    [
        ("runtime.tar.gz", ""),
        ("", "a" * 64),
        ("runtime.tar.gz", "not-a-digest"),
        ("runtime.tar.gz", "a" * 63),
        ("runtime.tar.gz", "z" * 64),
    ],
)
def test_check_uv_validates_runtime_bundle_sha256_pairing(tmp_path, bundle, digest):
    step = step_by_name(load_action(), "Check uv")
    result = run_step(
        step,
        tmp_path,
        OFFLINE_INSTALL="false",
        PYTHON_VERSION="system",
        RUNTIME_BUNDLE=bundle,
        RUNTIME_BUNDLE_SHA256=digest,
        RUNNER_OS="Linux",
        RUNNER_ARCH="X64",
    )
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert not (tmp_path / "output").exists()


def test_setup_uv_checksum_qualifies_os_and_arch():
    setup = step_by_name(load_action(), "Setup uv")
    checksum = setup["with"]["checksum"]
    assert "runner.os == 'Linux' && runner.arch == 'X64'" in checksum
    assert "runner.os == 'macOS' && runner.arch == 'ARM64'" in checksum
    assert "runner.os == 'macOS' && runner.arch == 'X64'" in checksum
    assert checksum.rstrip().endswith("|| '' }}")


def test_post_pr_comment_direct_python_branch_when_venv_empty(tmp_path):
    step = step_by_name(load_action(), "Post PR Comment")
    args_log = tmp_path / "args.txt"
    action_dir = tmp_path / "action dir"
    action_dir.mkdir()
    fake_python = executable(
        tmp_path,
        "python3",
        f'printf \'%s\\n\' "$@" > "{args_log}"\n',
    )
    result = run_step(
        step,
        tmp_path,
        INSOMNIA_RUN_VENV="",
        PYTHON_BIN=str(fake_python),
        ACTION_PATH=str(action_dir),
        ACTION_COMMENT_ENABLED="true",
        ACTION_COMMENT_TOKEN="tok",
    )
    assert result.returncode == 0, result.stderr
    recorded = args_log.read_text().splitlines()
    assert recorded[0] == "-IB"
    assert recorded[1] == "-c"
    assert "insomnia_run.publication" in recorded[2]
    assert recorded[3] == str(action_dir)


@pytest.mark.parametrize("version", ["13.3.1", "13.3.1-beta.1"])
def test_inso_version_validation_accepts_release_identifiers(tmp_path, version):
    step = step_by_name(load_action(), "Validate Inso Version")
    assert run_step(step, tmp_path, INSO_VERSION=version).returncode == 0


@pytest.mark.parametrize(
    "version",
    ["latest", "13.3", "../13.3.1", "13.3.1\n::error::FORGED", "$(touch FORGED)"],
)
def test_inso_version_validation_rejects_untrusted_paths_without_echoing_them(
    tmp_path, version
):
    result = run_step(
        step_by_name(load_action(), "Validate Inso Version"),
        tmp_path,
        INSO_VERSION=version,
    )
    assert result.returncode != 0
    assert "FORGED" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "installed,found", [("13.3.1", True), ("13.2.0", False), ("unknown", False)]
)
def test_preinstalled_inso_must_match_the_requested_version(tmp_path, installed, found):
    executable(tmp_path, "inso", f"printf '{installed}\\n'\n")
    result = run_step(
        step_by_name(load_action(), "Detect Inso CLI"),
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="",
        PYTHON_BIN=sys.executable,
        ACTION_PATH=str(ROOT),
    )
    assert result.returncode == 0, result.stderr
    outputs = dict(
        line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines()
    )
    assert outputs["found"] == str(found).lower()
    if found:
        assert outputs["version"] == "13.3.1"
        assert outputs["use-installed-inso"] == "false"


def test_verify_inso_step_is_skipped_when_detect_matched_and_run_reads_both():
    action = load_action()
    verify = step_by_name(action, "Verify Inso CLI")
    assert verify["if"] == "steps.detect-inso.outputs.found != 'true'"
    run_cli = step_by_name(action, "Run Insomnia")
    assert (
        run_cli["env"]["INSOMNIA_RUN_INSO_VERSION"]
        == "${{ steps.detect-inso.outputs.version || steps.verify-inso.outputs.version }}"
    )
    assert (
        run_cli["env"]["USE_INSTALLED_INSO"]
        == "${{ steps.detect-inso.outputs.found != 'true' || steps.detect-inso.outputs.use-installed-inso == 'true' }}"
    )


def test_detect_inso_reuses_verified_runner_temp_binary_without_spawning_inso(
    tmp_path,
):
    install_dir = tmp_path / "insomnia-run-inso" / "bin"
    install_dir.mkdir(parents=True)
    probe = tmp_path / "spawned"
    inso = executable(install_dir, "inso", f"touch '{probe}'\nprintf '13.3.1\\n'\n")
    inso.chmod(0o700)
    action = load_action()

    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "verify_inso_release.py"),
            "--record-reuse",
            "--inso-version",
            "13.3.1",
            "--install-dir",
            str(install_dir),
        ],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
        check=True,
    )
    result = run_step(
        step_by_name(action, "Detect Inso CLI"),
        tmp_path,
        PATH="/usr/bin:/bin",
        RUNNER_TEMP=str(tmp_path),
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="",
        PYTHON_BIN=sys.executable,
        ACTION_PATH=str(ROOT),
    )
    assert result.returncode == 0, result.stderr
    outputs = dict(
        line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines()
    )
    assert outputs == {
        "found": "true",
        "version": "13.3.1",
        "use-installed-inso": "true",
    }
    assert not probe.exists()

    (tmp_path / "output").write_text("")
    result = run_step(
        step_by_name(action, "Detect Inso CLI"),
        tmp_path,
        PATH="/usr/bin:/bin",
        RUNNER_TEMP=str(tmp_path),
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="a" * 64,
        PYTHON_BIN=sys.executable,
        ACTION_PATH=str(ROOT),
    )
    assert result.returncode == 0, result.stderr
    assert "found=false" in (tmp_path / "output").read_text()

    marker = tmp_path / "insomnia-run-inso" / ".verified-official"
    real_marker = tmp_path / "real-marker"
    real_marker.write_bytes(marker.read_bytes())
    marker.unlink()
    marker.symlink_to(real_marker)
    (tmp_path / "output").write_text("")
    result = run_step(
        step_by_name(action, "Detect Inso CLI"),
        tmp_path,
        PATH="/usr/bin:/bin",
        RUNNER_TEMP=str(tmp_path),
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="",
        PYTHON_BIN=sys.executable,
        ACTION_PATH=str(ROOT),
    )
    assert result.returncode == 0, result.stderr
    assert "found=false" in (tmp_path / "output").read_text()
    assert not probe.exists()


@pytest.mark.parametrize("installed", ["13.2.0", "unknown"])
def test_detect_inso_falls_back_to_reuse_marker_after_preinstalled_mismatch(
    tmp_path, installed
):
    fake_path = tmp_path / "path"
    fake_path.mkdir()
    executable(fake_path, "inso", f"printf '{installed}\\n'\n")
    install_dir = tmp_path / "insomnia-run-inso" / "bin"
    install_dir.mkdir(parents=True)
    probe = tmp_path / "spawned"
    executable(install_dir, "inso", f"touch '{probe}'\nprintf '13.3.1\\n'\n").chmod(
        0o700
    )
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "verify_inso_release.py"),
            "--record-reuse",
            "--inso-version",
            "13.3.1",
            "--install-dir",
            str(install_dir),
        ],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
        check=True,
    )
    result = run_step(
        step_by_name(load_action(), "Detect Inso CLI"),
        tmp_path,
        PATH=f"{fake_path}:/usr/bin:/bin",
        RUNNER_TEMP=str(tmp_path),
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="",
        INSO_SHA256="",
        PYTHON_BIN=sys.executable,
        ACTION_PATH=str(ROOT),
    )
    assert result.returncode == 0, result.stderr
    lines = (tmp_path / "output").read_text().splitlines()
    assert lines == [
        "found=true",
        "version=13.3.1",
        "use-installed-inso=true",
    ]
    assert not probe.exists()


@pytest.mark.parametrize(
    "inso_sha256,inso_archive,recorded",
    [("", "", True), ("a" * 64, "", False), ("", "/mirror/inso.tar.xz", False)],
)
def test_verify_inso_records_reuse_only_for_bundled_installs(
    tmp_path, inso_sha256, inso_archive, recorded
):
    install_dir = tmp_path / "insomnia-run-inso" / "bin"
    install_dir.mkdir(parents=True)
    executable(install_dir, "inso", "printf '13.3.1\\n'\n").chmod(0o700)
    result = run_step(
        step_by_name(load_action(), "Verify Inso CLI"),
        tmp_path,
        RUNNER_TEMP=str(tmp_path),
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE=inso_archive,
        INSO_SHA256=inso_sha256,
        PYTHON_BIN=sys.executable,
        ACTION_PATH=str(ROOT),
        USE_INSTALLED_INSO="true",
    )
    assert result.returncode == 0, result.stderr
    marker = tmp_path / "insomnia-run-inso" / ".verified-official"
    assert marker.exists() is recorded


def test_explicit_archive_is_verified_even_when_inso_is_preinstalled(tmp_path):
    probe = tmp_path / "probe"
    executable(tmp_path, "inso", f"touch '{probe}'\nprintf '13.3.1\\n'\n")
    result = run_step(
        step_by_name(load_action(), "Detect Inso CLI"),
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        INSO_VERSION="13.3.1",
        INSO_ARCHIVE="/mirror/inso.tar.xz",
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "output").read_text().strip() == "found=false"
    assert not probe.exists()


@pytest.mark.parametrize(
    "version,exit_code,succeeds",
    [
        ("13.3.1", 0, True),
        ("13.2.0", 0, False),
        ("unknown", 0, False),
        ("13.3.1", 1, False),
    ],
)
def test_installed_inso_is_rechecked_before_running_collections(
    tmp_path, version, exit_code, succeeds
):
    executable(tmp_path, "inso", f"printf '{version}\\n'\nexit {exit_code}\n")
    result = run_step(
        step_by_name(load_action(), "Verify Inso CLI"),
        tmp_path,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        INSO_VERSION="13.3.1",
        USE_INSTALLED_INSO="false",
    )
    assert (result.returncode == 0) is succeeds


def test_installer_preserves_archive_digest_and_separate_token_inputs():
    action = load_action()
    install = step_by_name(action, "Install Inso CLI")
    assert install["env"]["INSO_SHA256"] == "${{ inputs.inso-sha256 }}"
    assert install["env"]["INSO_ARCHIVE"] == "${{ inputs.inso-archive }}"
    assert install["env"]["CUSTOM_DOWNLOAD_TOKEN"] == "${{ inputs.download-token }}"
    assert (
        install["env"]["CUSTOM_DOWNLOAD_ORIGIN"]
        == "${{ inputs.download-token-origin }}"
    )
    assert "inputs.github-token" not in install["env"]["PUBLIC_DOWNLOAD_TOKEN"]
    assert "inputs.github-com-token" in install["env"]["PUBLIC_DOWNLOAD_TOKEN"]
    for step in action["runs"]["steps"]:
        if step.get("uses", "").startswith("actions/cache/"):
            assert "inputs.offline-install != 'true'" in step["if"]
            assert step["with"]["key"] == "${{ steps.inso-identity.outputs.key }}"
            assert "restore-keys" not in step["with"]


def test_runtime_install_supports_explicit_bundle_and_offline_inputs():
    step = step_by_name(load_action(), "Install insomnia-run")
    for key, name in {
        "RUNTIME_BUNDLE": "runtime-bundle",
        "RUNTIME_BUNDLE_SHA256": "runtime-bundle-sha256",
        "OFFLINE_INSTALL": "offline-install",
    }.items():
        assert step["env"][key] == "${{ inputs." + name + " }}"
    assert step["env"]["ACTION_PATH"] == "${{ github.action_path }}"


def test_action_exposes_report_files_counts_and_comment_state():
    outputs = load_action()["outputs"]
    report_outputs = [
        "report-directory",
        "json-file",
        "raw-file",
        "json-output-omitted",
        "total",
        "passed",
        "failed",
        "skipped",
        "requests",
        "run-error",
        "markdown",
        "json-output",
        "junit-file",
        "exit-code",
    ]
    for name in report_outputs:
        assert outputs[name]["value"] == "${{ steps.run-cli.outputs." + name + " }}"
    for name in ("comment-id", "comment-status"):
        assert outputs[name]["value"] == "${{ steps.comment.outputs." + name + " }}"


def test_publication_preserves_failure_policy_after_other_step_failures():
    action = load_action()
    final = step_by_name(action, "Check for Failures")
    assert "!cancelled()" in final["if"]
    assert final["env"]["EXIT_CODE"] == "${{ steps.run-cli.outputs.exit-code }}"
    assert final["env"]["FAIL_ON_ERROR"] == "${{ inputs.fail-on-error }}"
    upload = step_by_name(action, "Upload report artifact")
    assert "inputs.upload-artifact == 'true'" in upload["if"]
    assert upload["with"]["path"] == "${{ steps.run-cli.outputs.report-directory }}"
    assert upload["with"]["retention-days"] == "${{ inputs.artifact-retention-days }}"


def test_comment_adapter_receives_explicit_target_and_scoped_identity():
    comment = step_by_name(load_action(), "Post PR Comment")
    assert comment["env"]["ACTION_COMMENT_ENABLED"] == "${{ inputs.pr-comment }}"
    assert (
        comment["env"]["ACTION_COMMENT_NUMBER"] == "${{ inputs.comment-issue-number }}"
    )
    assert (
        comment["env"]["ACTION_COMMENT_TOKEN"]
        == "${{ inputs.github-token || github.token }}"
    )
    assert comment["env"]["ACTION_COMMENT_TAG"] == "${{ inputs.comment-tag }}"
    assert comment["env"]["ACTION_COMMENT_MATRIX"] == "${{ toJSON(matrix) }}"


def test_defaults_keep_sensitive_data_and_optional_install_modes_disabled():
    inputs = load_action()["inputs"]
    for name in ("include-raw-output", "upload-artifact", "offline-install"):
        assert inputs[name]["default"] == "false"
    for name in ("junit-report", "cache-inso", "progress", "annotations"):
        assert inputs[name]["default"] == "true"
    assert inputs["python-version"]["default"] == "system"
    for name in (
        "runtime-bundle",
        "runtime-bundle-sha256",
        "inso-archive",
        "inso-sha256",
        "capture-response-headers",
    ):
        assert inputs[name].get("default", "") == ""


def test_inso_config_is_auto_detected_without_global_path_modification():
    action = load_action()
    assert "config-file" not in action["inputs"]
    assert "install-inso" not in action["inputs"]
    assert "GITHUB_PATH" not in ACTION_YAML.read_text()
    assert "Kong/setup-inso" not in ACTION_YAML.read_text()


def test_verify_python_uses_single_isolated_spawn_and_rejects_invalid_executable(
    tmp_path,
):
    import sys

    step = step_by_name(load_action(), "Verify Python Requirements")
    assert step["run"].count('"$python_bin" -I') == 1

    calls_log = tmp_path / "calls"
    wrapper_dir = tmp_path / "bin"
    wrapper_dir.mkdir()
    executable(
        wrapper_dir,
        "python3",
        f'echo call >> "{calls_log}"\nexec "{sys.executable}" "$@"\n',
    )
    ok_result = run_step(
        step,
        tmp_path,
        PATH=f"{wrapper_dir}:{os.environ['PATH']}",
        PYTHON_VERSION="system",
        RUNNER_TEMP=str(tmp_path),
        OFFLINE_INSTALL="false",
        ACTION_PATH=str(ACTION_YAML.parent),
        RUNNER_OS="Linux",
        RUNNER_ARCH="X64",
    )
    assert ok_result.returncode == 0, ok_result.stdout + ok_result.stderr
    assert len(calls_log.read_text().splitlines()) == 1
    out_lines = (tmp_path / "output").read_text().splitlines()
    assert out_lines == [f"executable={sys.executable}"]

    bad_version_dir = tmp_path / "bad_ver"
    bad_version_dir.mkdir()
    bad_ver_output = tmp_path / "bad_ver_output"
    executable(
        bad_version_dir,
        "python3",
        (
            f'exec "{sys.executable}" -c '
            '\'import sys; sys.version_info = (3, 9, 0, "final", 0); '
            "exec(sys.stdin.read())'\n"
        ),
    )
    bad_ver_result = run_step(
        step,
        tmp_path,
        PATH=f"{bad_version_dir}:{os.environ['PATH']}",
        GITHUB_OUTPUT=str(bad_ver_output),
        PYTHON_VERSION="system",
        RUNNER_TEMP=str(tmp_path),
        OFFLINE_INSTALL="false",
        ACTION_PATH=str(ACTION_YAML.parent),
        RUNNER_OS="Linux",
        RUNNER_ARCH="X64",
    )
    assert bad_ver_result.returncode != 0
    assert "::error::" in bad_ver_result.stdout
    assert not bad_ver_output.exists()

    for label, bad_exe in (
        ("empty", ""),
        ("lf", "invalid/bad\nline"),
        ("cr", "invalid/bad\rline"),
    ):
        bad_exe_dir = tmp_path / f"bad_exe_{label}"
        bad_exe_dir.mkdir()
        bad_exe_output = bad_exe_dir / "output"
        executable(
            bad_exe_dir,
            "python3",
            (
                f'exec "{sys.executable}" -c '
                '\'import os, sys; sys.executable = os.environ["FAKE_EXE"]; '
                "exec(sys.stdin.read())'\n"
            ),
        )
        bad_exe_result = run_step(
            step,
            tmp_path,
            PATH=f"{bad_exe_dir}:{os.environ['PATH']}",
            FAKE_EXE=bad_exe,
            GITHUB_OUTPUT=str(bad_exe_output),
            PYTHON_VERSION="system",
            RUNNER_TEMP=str(tmp_path),
            OFFLINE_INSTALL="false",
            ACTION_PATH=str(ACTION_YAML.parent),
            RUNNER_OS="Linux",
            RUNNER_ARCH="X64",
        )
        assert bad_exe_result.returncode != 0
        assert "::error::Invalid Python executable path" in bad_exe_result.stdout
        assert not bad_exe_output.exists()


def _fake_comment_venv(tmp_path, exit_code=99):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    marker = tmp_path / "python_spawned"
    executable(venv / "bin", "python", f'touch "{marker}"\nexit {exit_code}\n')
    return venv, marker


def _run_step_without_vars(step, tmp_path, drop_keys, **overrides):
    env = {
        **os.environ,
        **{key: str(value) for key, value in step.get("env", {}).items()},
        "HOME": str(tmp_path),
        "RUNTIME_BUNDLE": "",
        **overrides,
    }
    for key in drop_keys:
        env.pop(key, None)
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize(
    "enabled,token",
    [
        (None, "tok"),
        ("false", "tok"),
        ("FALSE", "tok"),
        ("", "tok"),
        ("yes", "tok"),
        ("true", ""),
    ],
)
def test_post_pr_comment_short_circuits_in_bash_without_spawning_python(
    tmp_path, enabled, token
):
    step = step_by_name(load_action(), "Post PR Comment")
    venv, marker = _fake_comment_venv(tmp_path, exit_code=99)
    output = tmp_path / "output"
    overrides = {
        "INSOMNIA_RUN_VENV": str(venv),
        "ACTION_COMMENT_TOKEN": token,
        "GITHUB_OUTPUT": str(output),
    }
    if enabled is None:
        result = _run_step_without_vars(
            step, tmp_path, ("ACTION_COMMENT_ENABLED",), **overrides
        )
    else:
        result = run_step(step, tmp_path, ACTION_COMMENT_ENABLED=enabled, **overrides)

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert output.read_text().splitlines() == [
        "comment-status=skipped",
        "comment-id=",
    ]


@pytest.mark.parametrize("output_path", [None, "", "missing_dir/output"])
def test_post_pr_comment_skip_warns_without_failing_on_output_error(
    tmp_path, output_path
):
    from insomnia_run.publication import COMMENT_WARNING

    step = step_by_name(load_action(), "Post PR Comment")
    venv, marker = _fake_comment_venv(tmp_path, exit_code=99)
    if output_path is None:
        result = _run_step_without_vars(
            step,
            tmp_path,
            ("GITHUB_OUTPUT",),
            INSOMNIA_RUN_VENV=str(venv),
            ACTION_COMMENT_ENABLED="false",
            ACTION_COMMENT_TOKEN="tok",
        )
    else:
        target = str(tmp_path / output_path) if output_path else ""
        result = run_step(
            step,
            tmp_path,
            INSOMNIA_RUN_VENV=str(venv),
            ACTION_COMMENT_ENABLED="false",
            ACTION_COMMENT_TOKEN="tok",
            GITHUB_OUTPUT=target,
        )

    assert result.returncode == 0
    assert f"::warning::{COMMENT_WARNING}" in result.stdout
    assert not marker.exists()


def test_post_pr_comment_invokes_python_when_enabled_case_insensitive(tmp_path):
    step = step_by_name(load_action(), "Post PR Comment")
    venv, marker = _fake_comment_venv(tmp_path, exit_code=0)

    result = run_step(
        step,
        tmp_path,
        INSOMNIA_RUN_VENV=str(venv),
        ACTION_COMMENT_ENABLED="TRUE",
        ACTION_COMMENT_TOKEN="tok",
    )

    assert result.returncode == 0
    assert marker.exists()


def test_run_insomnia_step_isolates_github_and_download_tokens():
    action = load_action()
    steps = action["runs"]["steps"]
    names = [step.get("name") for step in steps]
    run_insomnia = step_by_name(action, "Run Insomnia")
    env = run_insomnia.get("env", {})
    run_body = run_insomnia.get("run", "").lower()
    forbidden = (
        "github-token",
        "github_token",
        "gh_token",
        "github.token",
        "github['token']",
        "github-com-token",
        "download-token",
        "download_token",
        "secrets.",
        "action_comment_token",
    )
    for key, value in env.items():
        combined = f"{key}={value}".lower()
        for token in forbidden:
            assert token not in combined
    for token in forbidden:
        assert token not in run_body
    assert names.index("Run Insomnia") < names.index("Post PR Comment")
    assert names.index("Upload report artifact") < names.index("Post PR Comment")
