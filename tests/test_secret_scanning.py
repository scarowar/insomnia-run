"""Exercise secret scanning with the configured Gitleaks binary or pre-commit store."""

import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def _resolve_configured_gitleaks_binary(raw_value: str) -> Path:
    if not raw_value or not raw_value.strip():
        raise ValueError("INSOMNIA_RUN_GITLEAKS_BINARY must not be empty")
    path = Path(raw_value)
    if not path.is_file():
        raise ValueError(f"INSOMNIA_RUN_GITLEAKS_BINARY is not a file: {path}")
    if not os.access(path, os.X_OK):
        raise ValueError(f"INSOMNIA_RUN_GITLEAKS_BINARY is not executable: {path}")
    return path.resolve()


def _gitleaks_pre_commit_repo() -> dict:
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    return next(
        repo
        for repo in config["repos"]
        if repo["repo"] == "https://github.com/gitleaks/gitleaks"
    )


def _gitleaks_ci_entry_args() -> list[str]:
    scanner = _gitleaks_pre_commit_repo()
    hook = next(item for item in scanner["hooks"] if item.get("alias") == "gitleaks-ci")
    entry_args = shlex.split(hook["entry"])
    assert entry_args[0] == "gitleaks"
    return entry_args[1:]


def _pre_commit_gitleaks_repo_dir(scanner: dict) -> Path | None:
    try:
        import pre_commit.store as store_module
    except ImportError:
        return None
    cache = Path(store_module.Store.get_default_directory())
    database = cache / "db.db"
    if not database.is_file():
        return None
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT path FROM repos WHERE repo = ? AND ref = ?",
            (scanner["repo"], scanner["rev"]),
        ).fetchone()
    return Path(row[0]) if row else None


_PINNED_GITLEAKS_HOOK_ARGS = {
    "v8.30.0": ["git", "--pre-commit", "--redact", "--staged", "--verbose"],
}


def _upstream_gitleaks_hook_args(scanner: dict) -> list[str] | None:
    repo_dir = _pre_commit_gitleaks_repo_dir(scanner)
    if repo_dir is None:
        return None
    manifest = repo_dir / ".pre-commit-hooks.yaml"
    if not manifest.is_file():
        return None
    hooks = yaml.safe_load(manifest.read_text())
    upstream = next((item for item in hooks if item.get("id") == "gitleaks"), None)
    assert upstream is not None, f"No gitleaks hook in {manifest}"
    command, *args = [*shlex.split(upstream["entry"]), *upstream.get("args", [])]
    assert command == "gitleaks", f"Unexpected gitleaks hook command: {command}"
    return args


def _gitleaks_local_entry_args() -> list[str]:
    scanner = _gitleaks_pre_commit_repo()
    local_hooks = [
        item
        for item in scanner["hooks"]
        if item.get("id") == "gitleaks" and not item.get("alias")
    ]
    assert len(local_hooks) == 1
    hook = local_hooks[0]
    for override in ("entry", "args", "pass_filenames", "stages"):
        assert override not in hook, f"Unexpected local gitleaks override: {override}"
    pinned = _PINNED_GITLEAKS_HOOK_ARGS.get(scanner["rev"])
    assert pinned is not None, (
        f"Record upstream gitleaks hook args for {scanner['rev']}"
    )
    upstream = _upstream_gitleaks_hook_args(scanner)
    if upstream is not None:
        assert upstream == pinned, f"Upstream gitleaks hook args changed: {upstream}"
    return pinned


def _find_gitleaks_binary() -> Path:
    if "INSOMNIA_RUN_GITLEAKS_BINARY" in os.environ:
        return _resolve_configured_gitleaks_binary(
            os.environ["INSOMNIA_RUN_GITLEAKS_BINARY"]
        )

    pytest.importorskip(
        "pre_commit.store", reason="Secret scanning requires installed pre-commit"
    )
    repo_dir = _pre_commit_gitleaks_repo_dir(_gitleaks_pre_commit_repo())
    if repo_dir is not None:
        for path in sorted(repo_dir.glob("golangenv-*/bin/gitleaks")):
            if path.is_file() and os.access(path, os.X_OK):
                return path.resolve()
    pytest.skip("The pinned Gitleaks pre-commit environment is not installed")


@pytest.fixture
def secret_repository(tmp_path):
    binary = _find_gitleaks_binary()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "GITLEAKS_")) and key != "SKIP"
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Scanner regression",
        GIT_AUTHOR_EMAIL="scanner@example.invalid",
        GIT_COMMITTER_NAME="Scanner regression",
        GIT_COMMITTER_EMAIL="scanner@example.invalid",
    )

    def git(*args):
        return subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )

    git("init", "--quiet")
    shutil.copyfile(ROOT / ".gitleaksignore", tmp_path / ".gitleaksignore")
    (tmp_path / "example.txt").write_text("A harmless scanner fixture.\n")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Clean fixture")

    def scan(*args, cwd=tmp_path):
        return subprocess.run(
            [str(binary), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    return tmp_path, git, scan


def ci_scanner_args():
    expected_args = _gitleaks_ci_entry_args()
    workflow = yaml.safe_load((ROOT / ".github/workflows/security.yml").read_text())
    matches = []
    for step in workflow["jobs"]["deterministic-security"]["steps"]:
        for line in step.get("run", "").splitlines():
            args = shlex.split(line)
            if args and "=" not in args[0] and args[0].endswith("/gitleaks"):
                matches.append(args[1:])
    assert len(matches) == 1, f"Expected one gitleaks call, found {len(matches)}"
    assert matches[0] == expected_args
    return matches[0]


def write_synthetic_key(path):
    # Assemble a non-issued test token so this test's source is not itself a leak.
    token = "ghp_" + "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0iL3oR6"
    path.write_text(f'github_token = "{token}"\n')
    return token


def assert_redacted_detection(result, token, rule="github-pat"):
    output = result.stdout + result.stderr
    if token in output:
        pytest.fail("The secret scanner exposed the synthetic token", pytrace=False)
    if result.returncode != 1 or rule not in output or "REDACTED" not in output:
        pytest.fail("Expected a redacted secret finding:\n" + output, pytrace=False)


@pytest.mark.parametrize("line_number", [461, 470, 471])
def test_historical_fixture_exceptions_do_not_hide_new_findings(
    secret_repository, line_number
):
    root, git, scan = secret_repository
    path = root / "tests/test_runner.py"
    path.parent.mkdir()
    token = "abcdef" + "123456"
    path.write_text("\n" * (line_number - 1) + f"X-Api-Key: {token}\n")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Reintroduced fixture")

    assert_redacted_detection(scan(*ci_scanner_args()), token, rule="generic-api-key")


def test_ci_detects_committed_secret_with_clean_index(secret_repository):
    root, git, scan = secret_repository
    token = write_synthetic_key(root / "committed-key.txt")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Synthetic key")
    assert git("status", "--porcelain").stdout == ""

    assert_redacted_detection(scan(*ci_scanner_args()), token)


def test_ci_checkout_detects_a_secret_deleted_before_the_current_tree(
    secret_repository,
):
    root, git, scan = secret_repository
    key_file = root / "removed-key.txt"
    token = write_synthetic_key(key_file)
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Synthetic key")
    git("rm", "--quiet", key_file.name)
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Remove key")
    assert git("status", "--porcelain").stdout == ""

    workflow = yaml.safe_load((ROOT / ".github/workflows/security.yml").read_text())
    checkout = next(
        step
        for step in workflow["jobs"]["deterministic-security"]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    )
    depth = checkout.get("with", {}).get("fetch-depth", 1)
    checkout_dir = root / "workflow-checkout"
    args = ["clone", "--quiet"]
    if depth:
        args += ["--depth", str(depth)]
    git(*args, root.as_uri(), str(checkout_dir))
    assert not (checkout_dir / key_file.name).exists()

    assert_redacted_detection(scan(*ci_scanner_args(), cwd=checkout_dir), token)


def test_ci_accepts_clean_repository(secret_repository):
    _, git, scan = secret_repository
    assert git("status", "--porcelain").stdout == ""

    result = scan(*ci_scanner_args())

    assert result.returncode == 0, result.stdout + result.stderr


def test_local_hook_scans_only_staged_changes(secret_repository):
    root, git, scan = secret_repository
    token = write_synthetic_key(root / "committed-key.txt")
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Synthetic key")
    (root / "example.txt").write_text("Another harmless change.\n")
    git("add", "example.txt")

    staged_args = _gitleaks_local_entry_args()
    result = scan(*staged_args)

    assert result.returncode == 0, result.stdout + result.stderr
    write_synthetic_key(root / "staged-key.txt")
    git("add", "staged-key.txt")
    assert_redacted_detection(scan(*staged_args), token)


def test_ci_scanner_args_match_pre_commit_gitleaks_ci_entry():
    scanner_args = ci_scanner_args()
    assert scanner_args == _gitleaks_ci_entry_args()
    assert scanner_args == ["git", "--redact", "--verbose", "--log-opts=HEAD"]


def test_ci_scanner_ignores_unrelated_branches_while_scanning_head_history(
    secret_repository,
):
    root, git, scan = secret_repository
    clean_branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    git("checkout", "-b", "unrelated-dirty", "--quiet")
    key_file = root / "branch-key.txt"
    token = write_synthetic_key(key_file)
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Branch secret")

    git("checkout", clean_branch, "--quiet")
    clean_result = scan(*ci_scanner_args())
    assert clean_result.returncode == 0, clean_result.stdout + clean_result.stderr

    git("checkout", "unrelated-dirty", "--quiet")
    git("rm", "--quiet", key_file.name)
    git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Remove branch secret")
    assert_redacted_detection(scan(*ci_scanner_args()), token)


@pytest.mark.parametrize("bad_value", ["", "   "])
def test_configured_gitleaks_binary_rejects_empty_value(bad_value):
    with pytest.raises(ValueError, match="must not be empty"):
        _resolve_configured_gitleaks_binary(bad_value)


def test_configured_gitleaks_binary_rejects_missing_directory_and_non_executable(
    tmp_path,
):
    missing = tmp_path / "does-not-exist"
    with pytest.raises(ValueError, match="is not a file"):
        _resolve_configured_gitleaks_binary(str(missing))

    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(ValueError, match="is not a file"):
        _resolve_configured_gitleaks_binary(str(directory))

    non_exec = tmp_path / "gitleaks"
    non_exec.write_text("#!/bin/sh\nexit 0\n")
    non_exec.chmod(0o644)
    with pytest.raises(ValueError, match="is not executable"):
        _resolve_configured_gitleaks_binary(str(non_exec))


def test_configured_gitleaks_binary_accepts_executable_file(tmp_path):
    binary = tmp_path / "gitleaks"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)

    assert _resolve_configured_gitleaks_binary(str(binary)) == binary.resolve()


def _write_hook_manifest(tmp_path, hooks):
    (tmp_path / ".pre-commit-hooks.yaml").write_text(yaml.safe_dump(hooks))


def test_local_gitleaks_entry_args_match_pinned_record_and_manifest(
    tmp_path, monkeypatch
):
    pinned = ["git", "--pre-commit", "--redact", "--staged", "--verbose"]
    monkeypatch.setitem(
        globals(), "_pre_commit_gitleaks_repo_dir", lambda _scanner: None
    )
    assert _gitleaks_local_entry_args() == pinned

    monkeypatch.setitem(
        globals(), "_pre_commit_gitleaks_repo_dir", lambda _scanner: tmp_path
    )
    _write_hook_manifest(
        tmp_path,
        [
            {
                "id": "gitleaks",
                "entry": "gitleaks git --pre-commit --redact --staged",
                "args": ["--verbose"],
            }
        ],
    )
    assert _gitleaks_local_entry_args() == pinned

    _write_hook_manifest(
        tmp_path,
        [{"id": "gitleaks", "entry": "gitleaks git --pre-commit --no-banner"}],
    )
    with pytest.raises(AssertionError, match="Upstream gitleaks hook args changed"):
        _gitleaks_local_entry_args()

    _write_hook_manifest(
        tmp_path,
        [{"id": "gitleaks", "entry": f"zricethezav/gitleaks {' '.join(pinned)}"}],
    )
    with pytest.raises(AssertionError, match="Unexpected gitleaks hook command"):
        _gitleaks_local_entry_args()

    _write_hook_manifest(tmp_path, [{"id": "gitleaks-docker", "entry": "x"}])
    with pytest.raises(AssertionError, match="No gitleaks hook in"):
        _gitleaks_local_entry_args()


def test_local_gitleaks_entry_args_reject_unrecorded_rev_and_overrides(monkeypatch):
    def scanner(rev, hooks):
        return lambda: {
            "repo": "https://github.com/gitleaks/gitleaks",
            "rev": rev,
            "hooks": hooks,
        }

    monkeypatch.setitem(
        globals(), "_pre_commit_gitleaks_repo_dir", lambda _scanner: None
    )
    monkeypatch.setitem(
        globals(), "_gitleaks_pre_commit_repo", scanner("v9.0.0", [{"id": "gitleaks"}])
    )
    with pytest.raises(AssertionError, match="Record upstream gitleaks hook args"):
        _gitleaks_local_entry_args()

    monkeypatch.setitem(
        globals(),
        "_gitleaks_pre_commit_repo",
        scanner("v8.30.0", [{"id": "gitleaks", "entry": "gitleaks dir"}]),
    )
    with pytest.raises(
        AssertionError, match="Unexpected local gitleaks override: entry"
    ):
        _gitleaks_local_entry_args()
