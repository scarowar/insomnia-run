from pathlib import Path
import os
import re
import shlex
import subprocess
import sys

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted(
    path
    for pattern in ("*.yml", "*.yaml")
    for path in (ROOT / ".github" / "workflows").glob(pattern)
)
ACTION_FILES = [ROOT / "action.yml"]
CODEOWNERS = ROOT / ".github" / "CODEOWNERS"
PRE_COMMIT_CONFIG = ROOT / ".pre-commit-config.yaml"
ACTION_REF_RE = re.compile(r"@[0-9a-f]{40}$")
PR_CONCURRENCY_GROUP = "${{ github.workflow }}-${{ github.event_name }}-${{ github.event.pull_request.number || github.ref }}"


def load_yaml(path: Path):
    return yaml.safe_load(path.read_text())


def workflow_on(workflow: dict):
    return workflow.get("on", workflow.get(True))


def uses_references(path: Path):
    for line_number, line in enumerate(path.read_text().splitlines(), start=1):
        stripped = line.strip()
        if not stripped.startswith("uses: "):
            continue
        value = stripped.removeprefix("uses: ").split("#", 1)[0].strip()
        yield line_number, value


def workflow_steps():
    for path in WORKFLOWS:
        workflow = load_yaml(path)
        for job_name, job in workflow.get("jobs", {}).items():
            for step in job.get("steps", []):
                yield path, job_name, step


def test_privileged_pull_request_target_is_not_used():
    for path in WORKFLOWS:
        assert "pull_request_target" not in path.read_text(), path


def test_repository_has_codeowners():
    assert CODEOWNERS.read_text().strip() == "* @scarowar"


def test_release_security_workflows_exist():
    workflows = {path.name for path in WORKFLOWS}

    assert "security.yml" in workflows
    assert "codeql.yml" in workflows
    assert "dependency-review.yml" in workflows
    assert "scorecards.yml" in workflows


def test_third_party_actions_are_pinned_to_sha():
    for path in [*WORKFLOWS, *ACTION_FILES]:
        for line_number, ref in uses_references(path):
            if ref.startswith("./"):
                continue
            assert ACTION_REF_RE.search(ref), f"{path}:{line_number} uses {ref}"


def test_production_workflow_template_requires_reviewed_commit_pins():
    document = (ROOT / "docs/guides/secrets.md").read_text()
    examples = [
        yaml.safe_load(block)
        for block in re.findall(r"```yaml\n(.*?)\n```", document, re.DOTALL)
    ]
    production = next(
        example["jobs"]["production"]
        for example in examples
        if isinstance(example, dict) and "production" in example.get("jobs", {})
    )
    for step in production["steps"]:
        if "uses" in step:
            reference = step["uses"].replace("REVIEWED_RELEASE_SHA", "f" * 40)
            assert ACTION_REF_RE.search(reference), step["uses"]


def test_jobs_start_with_harden_runner_and_have_timeouts():
    for path in WORKFLOWS:
        workflow = load_yaml(path)
        for job_name, job in workflow.get("jobs", {}).items():
            steps = job.get("steps", [])
            if not steps:
                continue
            assert job.get("timeout-minutes"), f"{path}:{job_name} missing timeout"
            assert job["timeout-minutes"] <= 25, f"{path}:{job_name} timeout too high"
            if path.name == "e2e-test.yml" and job_name == "test-container":
                # Hosted container jobs cannot run the host-level security agent.
                assert re.fullmatch(
                    r"python:[^@]+@sha256:[0-9a-f]{64}", job["container"]["image"]
                )
                assert "options" not in job["container"]
                assert job.get("permissions", workflow["permissions"]) == {
                    "contents": "read"
                }
                continue
            assert (
                steps[0].get("uses", "").startswith("step-security/harden-runner@")
            ), f"{path}:{job_name} does not start with Harden-Runner"


def test_workflows_define_top_level_permissions():
    for path in WORKFLOWS:
        workflow = load_yaml(path)

        assert workflow.get("permissions"), f"{path} missing top-level permissions"


def test_checkout_does_not_persist_credentials():
    for path, job_name, step in workflow_steps():
        if not step.get("uses", "").startswith("actions/checkout@"):
            continue

        assert step.get("with", {}).get("persist-credentials") is False, (
            f"{path}:{job_name} checkout persists credentials"
        )


def test_setup_uv_pins_installed_uv_version():
    for path, job_name, step in workflow_steps():
        if not step.get("uses", "").startswith("astral-sh/setup-uv@"):
            continue

        assert step.get("with", {}).get("version") == "0.13.1", (
            f"{path}:{job_name} setup-uv does not pin uv version"
        )
        assert step["with"].get("checksum"), f"{path}:{job_name} uv digest missing"


def test_ci_checks_lockfile_freshness_before_installing():
    workflow = load_yaml(ROOT / ".github/workflows/ci.yml")
    steps = workflow["jobs"]["lint"]["steps"]
    check_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("run") == "uv lock --check"
    )
    install_index = next(
        index for index, step in enumerate(steps) if "uv sync" in step.get("run", "")
    )
    assert check_index < install_index


def test_release_validation_rejects_stale_project_metadata(tmp_path):
    workflow = load_yaml(ROOT / ".github/workflows/release-validation.yml")
    install = next(
        step["run"]
        for step in workflow["jobs"]["validate"]["steps"]
        if "uv sync" in step.get("run", "")
    )
    command = shlex.split(
        next(
            line.strip()
            for line in install.splitlines()
            if line.strip().startswith("uv sync ")
        )
    )
    binary = os.environ.get("INSOMNIA_RUN_UV_BINARY", "uv")
    command[0] = binary
    command.extend(["--offline", "--no-config", "--python", sys.executable])
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("UV_")
    }
    environment.update(
        UV_PROJECT_ENVIRONMENT=str(tmp_path / "environment"),
        UV_PYTHON_DOWNLOADS="never",
    )
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project]\nname = "lock-freshness-probe"\nversion = "0.0.0"\nrequires-python = ">=3.10"\n'
    )
    subprocess.run(
        [binary, "lock", "--offline", "--no-config", "--python", sys.executable],
        cwd=tmp_path,
        env=environment,
        check=True,
        capture_output=True,
    )
    lock = (tmp_path / "uv.lock").read_bytes()
    fresh = subprocess.run(
        command, cwd=tmp_path, env=environment, capture_output=True, text=True
    )
    assert fresh.returncode == 0, fresh.stderr
    project.write_text(
        project.read_text().replace('version = "0.0.0"', 'version = "0.0.1"')
    )
    stale = subprocess.run(
        command, cwd=tmp_path, env=environment, capture_output=True, text=True
    )
    assert stale.returncode != 0, "Release validation accepted a stale lockfile"
    assert (tmp_path / "uv.lock").read_bytes() == lock


def test_release_validation_checks_locked_metadata_before_building():
    workflow = load_yaml(ROOT / ".github/workflows/release-validation.yml")
    commands = [
        line.strip()
        for step in workflow["jobs"]["validate"]["steps"]
        for line in step.get("run", "").splitlines()
    ]
    sync = next(
        index
        for index, command in enumerate(commands)
        if command.startswith("uv sync ")
    )
    build = next(
        index
        for index, command in enumerate(commands)
        if command.startswith("uv build ")
    )
    assert sync < build


def test_pull_request_workflows_cancel_superseded_runs():
    for path in WORKFLOWS:
        workflow = load_yaml(path)
        triggers = workflow_on(workflow)
        has_pull_request = (
            triggers == "pull_request"
            or (isinstance(triggers, list) and "pull_request" in triggers)
            or (isinstance(triggers, dict) and "pull_request" in triggers)
        )
        if not has_pull_request:
            continue

        concurrency = workflow.get("concurrency")
        assert concurrency, f"{path} missing concurrency"
        assert concurrency["group"] == PR_CONCURRENCY_GROUP
        assert concurrency["cancel-in-progress"] is True


def test_expensive_bot_prs_are_cost_controlled():
    codeql = load_yaml(ROOT / ".github" / "workflows" / "codeql.yml")
    dependency_review = load_yaml(
        ROOT / ".github" / "workflows" / "dependency-review.yml"
    )
    e2e = load_yaml(ROOT / ".github" / "workflows" / "e2e-test.yml")
    security = load_yaml(ROOT / ".github" / "workflows" / "security.yml")

    assert "github.actor != 'dependabot[bot]'" in codeql["jobs"]["analyze"]["if"]
    assert "github.actor != 'pre-commit-ci[bot]'" in codeql["jobs"]["analyze"]["if"]
    assert dependency_review["jobs"]["dependency-review"]["if"] == (
        "github.actor != 'pre-commit-ci[bot]'"
    )

    for job in e2e["jobs"].values():
        assert "github.actor != 'dependabot[bot]'" in job["if"]
        assert "github.actor != 'pre-commit-ci[bot]'" in job["if"]

    assert (
        "github.actor != 'pre-commit-ci[bot]'"
        in security["jobs"]["deterministic-security"]["if"]
    )


def test_e2e_jobs_use_local_api_fixtures():
    e2e = load_yaml(ROOT / ".github" / "workflows" / "e2e-test.yml")

    for job_name, job in e2e["jobs"].items():
        step_names = {step.get("name") for step in job.get("steps", [])}
        assert "Start local API fixture" in step_names, (
            f"{job_name} does not start the deterministic API fixture"
        )

    fixture_text = "\n".join(
        path.read_text() for path in (ROOT / "tests" / "fixtures").glob("*.yaml")
    )
    assert "jsonplaceholder.typicode.com" not in fixture_text
    assert "httpbin.org" not in fixture_text


def test_e2e_checks_the_verified_binary_against_the_compatibility_suite():
    workflow = load_yaml(ROOT / ".github/workflows/e2e-test.yml")
    steps = workflow["jobs"]["test-test-command"]["steps"]
    compatibility = next(
        step
        for step in steps
        if "tests/test_inso_compatibility.py" in step.get("run", "")
    )
    assert (
        compatibility["env"]["INSOMNIA_RUN_INSO_BINARY"]
        == "${{ runner.temp }}/insomnia-run-inso/bin/inso"
    )
    assert "--no-build --no-install-project" in compatibility["run"]
    assert "--require-hashes" in compatibility["run"]
    assert "uv run --frozen --no-sync --no-build pytest" in compatibility["run"]
    assert (
        '--basetemp "${RUNNER_TEMP}/insomnia-run-compat-tests"' in compatibility["run"]
    )


def test_docs_deploy_runs_only_for_docs_surface_changes():
    workflow = load_yaml(ROOT / ".github" / "workflows" / "docs.yml")
    paths = workflow_on(workflow)["push"]["paths"]

    assert ".github/workflows/docs.yml" in paths
    assert "docs/**" in paths
    assert "overrides/**" in paths
    assert "mkdocs.yml" in paths
    assert "pyproject.toml" in paths
    assert "uv.lock" in paths


def test_pre_commit_ci_runs_fast_hygiene_only():
    config = load_yaml(PRE_COMMIT_CONFIG)
    ci_config = config["ci"]

    assert ci_config["autoupdate_schedule"] == "weekly"
    assert ci_config["autofix_commit_msg"] == "style: apply pre-commit fixes"
    assert ci_config["autoupdate_commit_msg"] == "chore: update pre-commit hooks"
    assert {
        "gitleaks",
        "bandit",
        "actionlint",
        "gitlint",
        "pip-audit",
        "zizmor",
    } <= set(ci_config["skip"])


def test_dependency_review_blocks_low_severity_and_above():
    workflow = load_yaml(ROOT / ".github" / "workflows" / "dependency-review.yml")
    steps = workflow["jobs"]["dependency-review"]["steps"]
    dependency_review = next(
        step for step in steps if "dependency-review-action" in step.get("uses", "")
    )

    assert dependency_review["with"]["fail-on-severity"] == "low"


def test_dependabot_updates_have_cooldown():
    config = load_yaml(ROOT / ".github" / "dependabot.yml")

    for update in config["updates"]:
        assert update["cooldown"]["default-days"] >= 7


def test_dependabot_updates_the_uv_lockfile_ecosystem():
    config = load_yaml(ROOT / ".github" / "dependabot.yml")
    ecosystems = {entry["package-ecosystem"]: entry for entry in config["updates"]}

    assert "pip" not in ecosystems
    assert ecosystems["uv"]["directory"] == "/"
    assert ecosystems["uv"]["allow"] == [{"dependency-type": "all"}]
    assert ecosystems["github-actions"]["directory"] == "/"


def test_security_workflow_runs_deterministic_scanners():
    workflow = load_yaml(ROOT / ".github" / "workflows" / "security.yml")
    steps = workflow["jobs"]["deterministic-security"]["steps"]
    steps_text = "\n".join(step.get("run", "") for step in steps)

    assert "uv run --frozen --no-sync --no-build pip-audit --strict" in steps_text
    assert (
        "uv run --frozen --no-sync --no-build bandit -r src/insomnia_run" in steps_text
    )
    assert "uv run --frozen --no-sync --no-build zizmor --offline ." in steps_text
    assert (
        "uv run --frozen --no-sync --no-build cyclonedx-py environment .venv"
        in steps_text
    )
    assert "/tmp/insomnia-run-pip-audit-requirements.txt" not in steps_text

    scanner_ids = {"pip_audit", "bandit", "zizmor", "linters", "sbom"}
    steps_by_id = {step["id"]: step for step in steps if "id" in step}
    assert scanner_ids <= steps_by_id.keys()
    for scanner_id in scanner_ids:
        assert steps_by_id[scanner_id].get("continue-on-error") is True

    upload_step = next(step for step in steps if step["name"] == "Upload SBOM")
    assert upload_step["if"] == "steps.sbom.outcome == 'success'"

    gate_step = next(
        step for step in steps if step["name"] == "Enforce deterministic security gate"
    )
    for scanner_id in scanner_ids:
        assert f"steps.{scanner_id}.outcome" in str(gate_step.get("env", {}))


def test_automatic_sonar_analysis_has_no_conflicting_ci_scanner():
    assert (ROOT / ".sonarcloud.properties").is_file()
    for _, _, step in workflow_steps():
        assert "sonarqube-scan-action" not in step.get("uses", "")


def test_ci_enforces_coverage_independently_of_automatic_analysis():
    ci = load_yaml(ROOT / ".github/workflows/ci.yml")
    commands = "\n".join(s.get("run", "") for s in ci["jobs"]["test"]["steps"])
    assert "--cov-fail-under=95" in commands
    assert '--basetemp "${RUNNER_TEMP}/insomnia-run-unit-tests"' in commands
    assert "pytest -q" in commands


def test_comment_publication_checks_trusted_and_denied_targets():
    workflow = load_yaml(ROOT / ".github/workflows/e2e-test.yml")
    verification = next(
        step
        for step in workflow["jobs"]["test-comment-upsert"]["steps"]
        if "FIRST_ID" in step.get("env", {})
    )
    cases = [
        ("dependabot[bot]", "", "", "skipped", "skipped", True),
        ("Dependabot-Preview[Bot]", "", "", "skipped", "skipped", True),
        ("maintainer", "123", "123", "created", "updated", True),
        ("maintainer", "123", "123", "updated", "unchanged", True),
        ("maintainer", "", "", "skipped", "skipped", False),
        ("maintainer", "123", "456", "created", "updated", False),
        ("dependabot[bot]", "123", "123", "created", "updated", False),
        ("dependabot[bot]", "123", "", "skipped", "skipped", False),
    ]
    for author, first, second, first_status, second_status, accepted in cases:
        environment = {
            **os.environ,
            "PR_AUTHOR": author,
            "FIRST_ID": first,
            "SECOND_ID": second,
            "FIRST_STATUS": first_status,
            "SECOND_STATUS": second_status,
        }
        result = subprocess.run(
            ["bash", "-e", "-c", verification["run"]],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) == accepted, (
            author,
            first,
            second,
            first_status,
            second_status,
            result.stderr,
        )


def test_compliance_workflow_checks_reuse_dco_and_osps():
    compliance_path = ROOT / ".github" / "workflows" / "compliance.yml"
    assert compliance_path.is_file()
    compliance = load_yaml(compliance_path)
    jobs = compliance["jobs"]

    reuse_steps = jobs["reuse"]["steps"]
    assert any(
        step.get("uses", "").startswith("fsfe/reuse-action@") for step in reuse_steps
    )

    assert jobs["dco"]["if"] == "github.event_name == 'pull_request'"
    dco_step = next(
        step
        for step in jobs["dco"]["steps"]
        if step.get("name") == "Verify Signed-off-by trailers"
    )
    assert dco_step["env"] == {
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    }
    assert "Signed-off-by:" in dco_step["run"]
    assert "--no-merges" not in dco_step["run"]
    assert "${{" not in dco_step["run"]

    install_step = next(
        step
        for step in jobs["osps-baseline"]["steps"]
        if step.get("name") == "Install Privateer and OSPS scanner"
    )
    assert install_step.get("continue-on-error") is not True
    assert "sha256sum -c -" in install_step["run"]
    assert "pvtr-github-repo-scanner" in install_step["run"]
    assert (
        'install --binaries-path "${workdir}/bin" --local "${plugin_bin}"'
        in install_step["run"]
    )
    assert "targets:" in install_step["run"]
    assert "services:" not in install_step["run"]
    verify_step = next(
        step
        for step in jobs["osps-baseline"]["steps"]
        if step.get("name") == "Verify scan produced evaluation output"
    )
    assert verify_step.get("continue-on-error") is not True
    assert "-name '*.yaml' -o -name '*.yml'" in verify_step["run"]
    assert "-size +0c" in verify_step["run"]
    upload_step = next(
        step
        for step in jobs["osps-baseline"]["steps"]
        if step.get("name") == "Upload OSPS Baseline results"
    )
    assert upload_step["with"]["if-no-files-found"] == "error"


def test_dco_script_enforces_human_and_merge_commits_and_scopes_bot(tmp_path):
    compliance = load_yaml(ROOT / ".github" / "workflows" / "compliance.yml")
    script = next(
        step["run"]
        for step in compliance["jobs"]["dco"]["steps"]
        if step.get("name") == "Verify Signed-off-by trailers"
    )
    bot_email = "66853113+pre-commit-ci[bot]@users.noreply.github.com"

    def init_repo(name):
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True)
        subprocess.run(
            ["git", "config", "user.name", "Test User"], cwd=repo, check=True
        )
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
        )
        (repo / "f.txt").write_text("base\n")
        subprocess.run(["git", "add", "f.txt"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "--no-gpg-sign", "-s", "-m", "base"],
            cwd=repo,
            check=True,
        )
        base_sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
        return repo, base_sha

    def commit_as(
        repo,
        fname,
        content,
        message,
        *,
        author_name=None,
        author_email=None,
        committer_name=None,
        committer_email=None,
        sign=False,
    ):
        (repo / fname).write_text(content)
        subprocess.run(["git", "add", fname], cwd=repo, check=True)
        cmd = ["git", "commit", "--no-gpg-sign"]
        if sign:
            cmd.append("-s")
        cmd.extend(["-m", message])
        env = {**os.environ}
        if author_name:
            env["GIT_AUTHOR_NAME"] = author_name
        if author_email:
            env["GIT_AUTHOR_EMAIL"] = author_email
        if committer_name:
            env["GIT_COMMITTER_NAME"] = committer_name
        if committer_email:
            env["GIT_COMMITTER_EMAIL"] = committer_email
        subprocess.run(cmd, cwd=repo, env=env, check=True)

    def run_dco(repo, base_sha, head_sha=None):
        if head_sha is None:
            head_sha = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo, text=True
            ).strip()
        return subprocess.run(
            ["bash", "-c", script],
            cwd=repo,
            env={**os.environ, "BASE_SHA": base_sha, "HEAD_SHA": head_sha},
            capture_output=True,
            text=True,
            check=False,
        )

    r1, b1 = init_repo("signed")
    commit_as(r1, "a.txt", "1\n", "feat: signed", sign=True)
    assert run_dco(r1, b1).returncode == 0
    assert run_dco(r1, "0" * 40).returncode != 0
    assert run_dco(r1, "", "").returncode != 0

    r2, b2 = init_repo("unsigned")
    commit_as(r2, "a.txt", "1\n", "feat: unsigned", sign=False)
    assert run_dco(r2, b2).returncode == 1

    r3, b3 = init_repo("unsigned_merge")
    subprocess.run(["git", "checkout", "-b", "side"], cwd=r3, check=True)
    commit_as(r3, "side.txt", "s\n", "feat: side signed", sign=True)
    subprocess.run(["git", "checkout", "main"], cwd=r3, check=True)
    commit_as(r3, "main.txt", "m\n", "feat: main signed", sign=True)
    subprocess.run(
        ["git", "merge", "--no-ff", "--no-gpg-sign", "-m", "merge side", "side"],
        cwd=r3,
        check=True,
    )
    assert run_dco(r3, b3).returncode == 1

    r4, b4 = init_repo("signed_plus_bot")
    commit_as(r4, "a.txt", "1\n", "feat: signed", sign=True)
    commit_as(
        r4,
        "b.txt",
        "2\n",
        "style: apply pre-commit fixes",
        author_name="pre-commit-ci[bot]",
        author_email=bot_email,
        committer_name="pre-commit-ci[bot]",
        committer_email=bot_email,
    )
    assert run_dco(r4, b4).returncode == 0

    r5, b5 = init_repo("unsigned_plus_bot")
    commit_as(r5, "a.txt", "1\n", "feat: unsigned", sign=False)
    commit_as(
        r5,
        "b.txt",
        "2\n",
        "style: apply pre-commit fixes",
        author_name="pre-commit-ci[bot]",
        author_email=bot_email,
        committer_name="pre-commit-ci[bot]",
        committer_email=bot_email,
    )
    assert run_dco(r5, b5).returncode == 1

    r6, b6 = init_repo("spoofed_committer_name")
    commit_as(
        r6,
        "a.txt",
        "1\n",
        "feat: spoofed",
        author_name="pre-commit-ci[bot]",
        author_email=bot_email,
        committer_name="Evil Human",
        committer_email=bot_email,
    )
    assert run_dco(r6, b6).returncode == 1

    r7, b7 = init_repo("prose_signoff")
    commit_as(
        r7,
        "a.txt",
        "1\n",
        "feat: prose\n\nExample:\nSigned-off-by: Fake <fake@example.com>\n\nNot a trailer.",
        sign=False,
    )
    assert run_dco(r7, b7).returncode == 1


def test_osps_verify_script_requires_non_empty_yaml_report(tmp_path):
    compliance = load_yaml(ROOT / ".github" / "workflows" / "compliance.yml")
    script = next(
        step["run"]
        for step in compliance["jobs"]["osps-baseline"]["steps"]
        if step.get("name") == "Verify scan produced evaluation output"
    )

    def run_verify(runner_temp, outcome="failure"):
        return subprocess.run(
            ["bash", "-c", script],
            env={
                **os.environ,
                "RUNNER_TEMP": str(runner_temp),
                "SCAN_OUTCOME": outcome,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    missing_result = run_verify(missing_dir)
    assert missing_result.returncode == 1
    assert "::error::" in missing_result.stdout

    log_only = tmp_path / "log_only"
    log_dir = log_only / "pvtr" / "evaluation_results" / "insomnia-run"
    log_dir.mkdir(parents=True)
    (log_dir / "insomnia-run.log").write_text("error log\n")
    assert run_verify(log_only).returncode == 1

    comment_only = tmp_path / "comment_only"
    comment_dir = comment_only / "pvtr" / "evaluation_results" / "insomnia-run"
    comment_dir.mkdir(parents=True)
    (comment_dir / "a.yaml").write_text("   \n\t\n")
    (comment_dir / "b.yml").write_text("# comment only\n")
    assert run_verify(comment_only).returncode == 1

    empty_then_valid = tmp_path / "empty_then_valid"
    mixed_dir = empty_then_valid / "pvtr" / "evaluation_results"
    mixed_dir.mkdir(parents=True)
    (mixed_dir / "a_empty.yaml").write_text("   \n")
    (mixed_dir / "b_valid.yaml").write_text("results: []\n")
    assert run_verify(empty_then_valid, outcome="success").returncode == 0

    valid_only = tmp_path / "valid_only"
    valid_dir = valid_only / "pvtr" / "evaluation_results" / "insomnia-run"
    valid_dir.mkdir(parents=True)
    (valid_dir / "insomnia-run.yaml").write_text("results: []\n")
    assert run_verify(valid_only, outcome="success").returncode == 0


def test_ci_and_docs_workflows_build_docs_strictly():
    ci = load_yaml(ROOT / ".github" / "workflows" / "ci.yml")
    docs = load_yaml(ROOT / ".github" / "workflows" / "docs.yml")
    ci_commands = "\n".join(step.get("run", "") for step in ci["jobs"]["lint"]["steps"])
    docs_commands = "\n".join(
        step.get("run", "") for step in docs["jobs"]["build"]["steps"]
    )
    assert "zensical build --strict" in ci_commands
    assert "zensical build --strict" in docs_commands


def _extract_shell_assignment(script: str, name: str) -> str:
    all_assignments = re.findall(rf"^\s*{name}=", script, re.MULTILINE)
    assert len(all_assignments) == 1, (
        f"Expected one {name} assignment, found {len(all_assignments)}"
    )
    matches = re.findall(rf'^\s*{name}="([^"]+)"$', script, re.MULTILINE)
    assert len(matches) == 1, f"Expected double-quoted {name} assignment"
    return matches[0]


def _pre_commit_rev(repo_url: str) -> str:
    config = load_yaml(PRE_COMMIT_CONFIG)
    entry = next(repo for repo in config["repos"] if repo["repo"] == repo_url)
    return entry["rev"].removeprefix("v")


def _pre_commit_gitleaks_ci_args() -> str:
    config = load_yaml(PRE_COMMIT_CONFIG)
    scanner = next(
        repo
        for repo in config["repos"]
        if repo["repo"] == "https://github.com/gitleaks/gitleaks"
    )
    hook = next(item for item in scanner["hooks"] if item.get("alias") == "gitleaks-ci")
    command, *args = shlex.split(hook["entry"])
    assert command == "gitleaks"
    return " ".join(args)


def _assert_verified_tool_download(script: str, tool: str) -> None:
    expected_lines = (
        f'curl --proto \'=https\' --tlsv1.2 -fsSL "${tool}_url" -o "${{tool_dir}}/{tool}.tar.gz"',
        f'printf \'%s  %s\\n\' "${tool}_sha256" "${{tool_dir}}/{tool}.tar.gz" | sha256sum -c --strict -',
        f'tar -xzf "${{tool_dir}}/{tool}.tar.gz" -C "$tool_dir" --no-same-owner --no-same-permissions {tool}',
        f'chmod 0755 "${{tool_dir}}/{tool}"',
    )
    script_lines = [line.strip() for line in script.splitlines()]
    indices = []
    for line in expected_lines:
        assert script_lines.count(line) == 1, f"Missing exact line for {tool}: {line}"
        indices.append(script_lines.index(line))
    assert indices == sorted(indices), f"Out-of-order install lines for {tool}"


def test_security_workflow_uses_verified_prebuilt_scanners():
    workflow = load_yaml(ROOT / ".github" / "workflows" / "security.yml")
    steps = workflow["jobs"]["deterministic-security"]["steps"]
    linters = next(step for step in steps if step.get("id") == "linters")
    script = linters["run"]
    script_lines = [line.strip() for line in script.splitlines()]
    gitleaks_args = _pre_commit_gitleaks_ci_args()

    assert "pre-commit run" not in script
    assert "GITHUB_PATH" not in script
    assert "GITHUB_ENV" not in script
    assert "set -euo pipefail" in script
    assert script_lines.count("trap 'rm -rf \"$tool_dir\"' EXIT") == 1
    assert 'mktemp -d "${RUNNER_TEMP}/' in script
    _assert_verified_tool_download(script, "gitleaks")
    _assert_verified_tool_download(script, "actionlint")
    assert script_lines.count(f'"${{tool_dir}}/gitleaks" {gitleaks_args}') == 1
    assert script_lines.count('"${tool_dir}/actionlint"') == 1
    assert (
        'INSOMNIA_RUN_GITLEAKS_BINARY="${tool_dir}/gitleaks" '
        "uv run --frozen --no-sync --no-build pytest -q -rs tests/test_secret_scanning.py"
        in script
    )

    gitleaks_version = _extract_shell_assignment(script, "gitleaks_version")
    gitleaks_sha256 = _extract_shell_assignment(script, "gitleaks_sha256")
    gitleaks_url = _extract_shell_assignment(script, "gitleaks_url")
    assert gitleaks_version == _pre_commit_rev("https://github.com/gitleaks/gitleaks")
    assert re.fullmatch(r"[0-9a-f]{64}", gitleaks_sha256) is not None
    assert (
        gitleaks_url == "https://github.com/gitleaks/gitleaks/releases/download/"
        "v${gitleaks_version}/gitleaks_${gitleaks_version}_linux_x64.tar.gz"
    )

    actionlint_version = _extract_shell_assignment(script, "actionlint_version")
    actionlint_sha256 = _extract_shell_assignment(script, "actionlint_sha256")
    actionlint_url = _extract_shell_assignment(script, "actionlint_url")
    assert actionlint_version == _pre_commit_rev("https://github.com/rhysd/actionlint")
    assert re.fullmatch(r"[0-9a-f]{64}", actionlint_sha256) is not None
    assert (
        actionlint_url == "https://github.com/rhysd/actionlint/releases/download/"
        "v${actionlint_version}/actionlint_${actionlint_version}_linux_amd64.tar.gz"
    )


def test_release_validation_uses_verified_prebuilt_gitleaks():
    security = load_yaml(ROOT / ".github" / "workflows" / "security.yml")
    security_linters = next(
        step
        for step in security["jobs"]["deterministic-security"]["steps"]
        if step.get("id") == "linters"
    )["run"]
    release = load_yaml(ROOT / ".github" / "workflows" / "release-validation.yml")
    steps = release["jobs"]["validate"]["steps"]
    install = next(step for step in steps if step.get("id") == "install_tools")
    script = install["run"]
    script_lines = [line.strip() for line in script.splitlines()]
    gitleaks_args = _pre_commit_gitleaks_ci_args()

    assert "pre-commit run" not in script
    assert "GITHUB_PATH" not in script
    assert "GITHUB_ENV" not in script
    assert "set -euo pipefail" in script
    assert 'mktemp -d "${RUNNER_TEMP}/' in script
    _assert_verified_tool_download(script, "gitleaks")
    assert script_lines.count(f'"${{tool_dir}}/gitleaks" {gitleaks_args}') == 1
    assert (
        'printf \'gitleaks=%s\\n\' "${tool_dir}/gitleaks" >> "$GITHUB_OUTPUT"' in script
    )

    gitleaks_version = _extract_shell_assignment(script, "gitleaks_version")
    gitleaks_sha256 = _extract_shell_assignment(script, "gitleaks_sha256")
    gitleaks_url = _extract_shell_assignment(script, "gitleaks_url")
    assert gitleaks_version == _pre_commit_rev("https://github.com/gitleaks/gitleaks")
    assert gitleaks_version == _extract_shell_assignment(
        security_linters, "gitleaks_version"
    )
    assert gitleaks_sha256 == _extract_shell_assignment(
        security_linters, "gitleaks_sha256"
    )
    assert gitleaks_url == _extract_shell_assignment(security_linters, "gitleaks_url")

    validate_step = next(
        step
        for step in steps
        if step.get("name")
        == "Validate installed wheel, real integrations, and rendered reports"
    )
    assert (
        validate_step["env"]["INSOMNIA_RUN_GITLEAKS_BINARY"]
        == "${{ steps.install_tools.outputs.gitleaks }}"
    )


def test_compliance_workflow_keeps_pinned_reuse_action():
    workflow = load_yaml(ROOT / ".github" / "workflows" / "compliance.yml")
    uses = [
        step.get("uses", "")
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
    ]
    assert "fsfe/reuse-action@676e2d560c9a403aa252096d99fcab3e1132b0f5" in uses
