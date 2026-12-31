import ast
import importlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_benchmark_module(name: str) -> Any:
    path = ROOT / "benchmarks" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"benchmarks.{name}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run_bench = _load_benchmark_module("run_bench")
collect_ci_telemetry = _load_benchmark_module("collect_ci_telemetry")


def _imported_top_level_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".", 1)[0])
    return names


@pytest.mark.parametrize(
    "script",
    [
        ROOT / "benchmarks" / "run_bench.py",
        ROOT / "benchmarks" / "collect_ci_telemetry.py",
    ],
)
def test_benchmark_scripts_use_only_stdlib_imports(script: Path) -> None:
    allowed = sys.stdlib_module_names | {"benchmarks", "insomnia_run"}
    found = _imported_top_level_modules(script)
    assert found <= allowed, f"Unexpected non-stdlib imports: {sorted(found - allowed)}"


def test_summarize_samples_computes_median_iqr_and_range() -> None:
    summary = run_bench.summarize_samples([10.0, 2.0, 4.0, 6.0, 8.0])
    assert summary.n == 5
    assert summary.median == 6.0
    assert summary.min == 2.0
    assert summary.max == 10.0
    assert summary.iqr == pytest.approx(4.0)


def test_compare_ab_verdicts_and_markdown_table() -> None:
    base = run_bench.summarize_samples([100.0, 102.0, 98.0, 101.0, 99.0])
    faster = run_bench.summarize_samples([70.0, 72.0, 68.0, 71.0, 69.0])
    slower = run_bench.summarize_samples([130.0, 132.0, 128.0, 131.0, 129.0])
    noisy = run_bench.summarize_samples([99.5, 101.5, 98.5, 100.5, 99.0])
    small = run_bench.summarize_samples([70.0, 71.0, 69.0])

    res_faster = run_bench.compare_ab(base, faster, errors_a=0, errors_b=0)
    assert res_faster.verdict == "faster"
    assert res_faster.delta_pct == pytest.approx(-30.0)

    res_slower = run_bench.compare_ab(base, slower, errors_a=0, errors_b=0)
    assert res_slower.verdict == "slower"
    assert res_slower.delta_pct == pytest.approx(30.0)

    res_noisy = run_bench.compare_ab(base, noisy, errors_a=0, errors_b=0)
    assert res_noisy.verdict == "no measurable difference"

    assert (
        run_bench.compare_ab(base, small, errors_a=0, errors_b=0).verdict
        == "inconclusive"
    )
    assert (
        run_bench.compare_ab(base, faster, errors_a=0, errors_b=1).verdict
        == "inconclusive"
    )

    table = run_bench.format_markdown_table(
        [run_bench.TableRow("cli_help", base, faster, 0, 0, res_faster, "importtime")]
    )
    assert "Errors (A/B)" in table
    assert "0 / 0" in table
    assert "faster" in table


def test_parse_pytest_summary_preserves_counts_skipped_only_and_durations() -> None:
    output = "\n".join(
        [
            "=== slowest 3 durations ===",
            "15.01s call     tests/test_runtime_boundaries.py::test_timeout[True]",
            "13.03s call     tests/test_release_tools.py::test_sbom[changed]",
            "0.50s setup     tests/test_cli.py::test_help",
            "=== 1833 passed, 33 skipped, 2 warnings in 145.55s ===",
            "RuntimeError: error in cleanup",
        ]
    )
    parsed = run_bench.parse_pytest_summary(output)
    assert parsed["passed"] == 1833
    assert parsed["skipped"] == 33
    assert parsed["failed"] == 0
    assert parsed["errors"] == 0
    assert len(parsed["durations"]) == 3

    skipped_only = run_bench.parse_pytest_summary("33 skipped in 0.12s")
    assert skipped_only["skipped"] == 33


def test_run_bench_cli_rejects_invalid_inputs() -> None:
    with pytest.raises(SystemExit):
        run_bench.main(["--suite", "nonexistent"])
    with pytest.raises(SystemExit):
        run_bench.main(["--suite", "a1", "--runs", "0"])
    with pytest.raises(SystemExit):
        run_bench.main(["--suite", "a2", "--a2-size-mb", "0"])


def test_run_diagnostics_raises_on_nonzero_exit(tmp_path: Path) -> None:
    fake_py = tmp_path / "fail_py"
    fake_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_py.chmod(0o755)
    with pytest.raises(RuntimeError, match="importtime diagnostic failed"):
        run_bench.run_diagnostics(python_bin=str(fake_py), repo_root=tmp_path)


def test_run_a1_startup_passes_cleanly() -> None:
    result = run_bench.run_a1_startup(python_bin=sys.executable, runs=1, repo_root=ROOT)
    assert result["benchmarks"]["python_noop"]["errors"] == 0
    assert result["benchmarks"]["python_noop"]["samples_ms"][0] > 0
    assert result["benchmarks"]["cli_help"]["errors"] == 0


@pytest.mark.parametrize("fmt", ["tar.xz", "zip"])
def test_run_a2_archive_extraction_verifies_binary_and_detects_tamper(
    tmp_path: Path, fmt: str
) -> None:
    result = run_bench.run_a2_archive(
        python_bin=sys.executable,
        repo_root=ROOT,
        size_mb=2,
        runs=1,
        formats=(fmt,),
        work_dir=tmp_path,
    )
    for scenario in ("cache_miss", "cache_hit"):
        key = f"a2_{fmt}_{scenario}"
        assert result["benchmarks"][key]["errors"] == 0
        assert result["benchmarks"][key]["samples_ms"][0] > 0
        assert result["benchmarks"][key]["verified_sha256_ok"] is True
        assert result["benchmarks"][key]["archive_bytes"] > 700_000

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    fixture, digest, payload_digest = run_bench.create_synthetic_inso_archive(
        bad_dir, fmt=fmt, size_mb=1
    )
    tampered_error = run_bench.run_single_a2_extract(
        python_bin=sys.executable,
        repo_root=ROOT,
        asset=fixture.name,
        archive_path=fixture,
        expected_sha256="0" * 64,
        cache_dir=bad_dir / "cache",
        install_dir=bad_dir / "bin",
        expected_payload_sha256=payload_digest,
    )
    assert tampered_error["ok"] is False


def test_run_a3_report_small_validates_roundtrip_and_bounds() -> None:
    result = run_bench.run_a3_reports(repo_root=ROOT, runs=1, tiers=("small",))
    small = result["tiers"]["small"]
    assert small["errors"] == 0
    assert small["comment_bytes"] <= 60_000
    assert small["summary_bytes"] <= 1_048_576
    assert small["junit_counts"]["tests"] == 30
    assert small["junit_counts"]["failures"] == 2
    assert small["junit_counts"]["errors"] == 0
    assert small["junit_counts"]["skipped"] == 0


@pytest.mark.parametrize("repo", ["scarowar/insomnia-run", "org-name/repo.name_1"])
def test_validate_repo_slug_accepts_valid(repo: str) -> None:
    assert collect_ci_telemetry.validate_repo_slug(repo) == repo


@pytest.mark.parametrize(
    "repo",
    ["../evil/repo", "owner/repo/extra", "owner/repo;rm", "owner only", ""],
)
def test_validate_repo_slug_rejects_invalid(repo: str) -> None:
    with pytest.raises(ValueError):
        collect_ci_telemetry.validate_repo_slug(repo)


def test_validate_branch_and_workflow_names() -> None:
    assert collect_ci_telemetry.validate_workflow_name("ci.yml") == "ci.yml"
    with pytest.raises(ValueError):
        collect_ci_telemetry.validate_workflow_name("../ci.yml")
    assert collect_ci_telemetry.validate_branch_name("release/1.0") == "release/1.0"
    with pytest.raises(ValueError):
        collect_ci_telemetry.validate_branch_name("")
    with pytest.raises(ValueError):
        collect_ci_telemetry.validate_branch_name("main\r\nX-Inject: 1")


def test_resolve_api_endpoint_supports_cloud_ghe_ghes_and_rejects_hostile() -> None:
    assert collect_ci_telemetry.resolve_api_endpoint("https://github.com", None) == (
        "api.github.com",
        "",
    )
    assert collect_ci_telemetry.resolve_api_endpoint("https://acme.ghe.com", None) == (
        "api.acme.ghe.com",
        "",
    )
    assert collect_ci_telemetry.resolve_api_endpoint(
        "https://ghe.internal.corp", None
    ) == ("ghe.internal.corp", "/api/v3")
    assert collect_ci_telemetry.resolve_api_endpoint(
        "https://ghe.internal.corp", "https://api.custom.ghe.com"
    ) == ("api.custom.ghe.com", "")

    bad_inputs = [
        ("http://github.com", None),
        ("https://user:pass@ghe.internal.corp", None),
        ("https://user@api.github.com", None),
        ("https://api.acme.ghe.com", None),
        ("https://github.com:8443", None),
        ("https://acme.ghe.com:8443", None),
        ("https://ghe.internal/subpath", None),
        ("https://ghe.internal?foo=bar", None),
        ("https://ghe.internal\r\nX-Evil: 1", None),
        (None, "https://api.github.com//evil.com"),
        (None, "https://api.github.com/v3?a=1#b"),
    ]
    for server_url, api_url in bad_inputs:
        with pytest.raises(ValueError):
            collect_ci_telemetry.resolve_api_endpoint(server_url, api_url)


def test_compute_job_metrics_self_hosted_and_summarize_runs() -> None:
    run_meta = {"id": 100, "run_number": 7, "head_sha": "8732e328f07aa6b47d"}
    linux_job = {
        "name": "Lint",
        "conclusion": "success",
        "runner_name": "r1",
        "labels": ["ubuntu-latest"],
        "created_at": "2026-12-21T10:00:00Z",
        "started_at": "2026-12-21T10:00:05Z",
        "completed_at": "2026-12-21T10:00:26Z",
        "steps": [
            {
                "name": "Run lint",
                "conclusion": "success",
                "started_at": "2026-12-21T10:00:10Z",
                "completed_at": "2026-12-21T10:00:15Z",
            }
        ],
    }
    mac_job = {
        "name": "E2E (macos-26)",
        "conclusion": "success",
        "runner_name": "m1",
        "labels": ["macos-26"],
        "created_at": "2026-12-21T10:00:00Z",
        "started_at": "2026-12-21T10:00:02Z",
        "completed_at": "2026-12-21T10:01:35Z",
        "steps": [],
    }
    self_hosted_mac = {**mac_job, "labels": ["self-hosted", "macos-26"]}
    linux_rec = collect_ci_telemetry.compute_job_metrics(run_meta, linux_job)
    mac_rec = collect_ci_telemetry.compute_job_metrics(run_meta, mac_job)
    sh_rec = collect_ci_telemetry.compute_job_metrics(run_meta, self_hosted_mac)

    assert linux_rec["queue_s"] == 5.0
    assert linux_rec["exec_s"] == 21.0
    assert linux_rec["billed_min_norm"] == 1
    assert mac_rec["billed_min_norm"] == 20
    assert sh_rec["billed_min_norm"] == 2

    summary = collect_ci_telemetry.summarize_runs(
        [linux_rec, mac_rec], failed_runs=1, failed_jobs=2, incomplete_jobs=1
    )
    assert summary["total_job_seconds"] == 114.0
    assert summary["failed_runs"] == 1
    assert summary["failed_jobs"] == 2
    assert summary["incomplete_jobs"] == 1


class _FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        if amt is None:
            return self._body
        return self._body[:amt]

    def close(self) -> None:
        self.closed = True


class _FakeConnection:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False

    def request(
        self, method: str, path: str, headers: dict[str, str] | None = None
    ) -> None:
        self.requests.append((method, path, dict(headers or {})))

    def getresponse(self) -> _FakeResponse:
        return self._response

    def close(self) -> None:
        self.closed = True


def test_api_get_json_security_and_non_object_rejection() -> None:
    resp_302 = _FakeResponse(302, b"")
    conn_302 = _FakeConnection(resp_302)
    with pytest.raises(RuntimeError, match="redirect"):
        collect_ci_telemetry.api_get_json(
            "api.github.com",
            "/repos/scarowar/insomnia-run/actions/runs",
            token="tok",
            connection_factory=lambda _host, **_: conn_302,
        )
    assert conn_302.closed is True
    assert resp_302.closed is True

    resp_list = _FakeResponse(200, b"[1, 2, 3]")
    conn_list = _FakeConnection(resp_list)
    with pytest.raises(RuntimeError, match="JSON object"):
        collect_ci_telemetry.api_get_json(
            "api.github.com",
            "/repos/scarowar/insomnia-run/actions/runs",
            connection_factory=lambda _host, **_: conn_list,
        )

    payload: dict[str, Any] = {"workflow_runs": []}
    resp_ok = _FakeResponse(200, json.dumps(payload).encode("utf-8"))
    conn_ok = _FakeConnection(resp_ok)
    data = collect_ci_telemetry.api_get_json(
        "api.github.com",
        "/repos/scarowar/insomnia-run/actions/runs",
        token="secret-token",
        connection_factory=lambda _host, **_: conn_ok,
    )
    assert data == payload
    assert conn_ok.requests[0][2]["Authorization"] == "Bearer secret-token"


def test_collect_workflow_url_encodes_branch_and_paginates_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[str] = []

    def fake_get(_host: str, path: str, *, token: str = "") -> dict[str, Any]:
        seen_paths.append(path)
        if "/workflows/" in path:
            return {
                "workflow_runs": [{"id": 99, "conclusion": "success", "head_sha": None}]
            }
        if "&page=1" in path:
            return {
                "total_count": 2,
                "jobs": [
                    {
                        "name": "J1",
                        "conclusion": "success",
                        "labels": ["ubuntu-latest"],
                        "created_at": "2026-12-21T10:00:00Z",
                        "started_at": "2026-12-21T10:00:01Z",
                        "completed_at": "2026-12-21T10:00:05Z",
                    }
                ],
            }
        return {
            "total_count": 2,
            "jobs": [
                {
                    "name": "J2",
                    "conclusion": "neutral",
                    "labels": ["ubuntu-latest"],
                }
            ],
        }

    monkeypatch.setattr(collect_ci_telemetry, "api_get_json", fake_get)
    data = collect_ci_telemetry.collect_workflow(
        repo="scarowar/insomnia-run",
        workflow="ci.yml",
        branch="main&per_page=100#frag",
        limit=5,
        run_id=None,
        host="api.github.com",
        base_path="",
        token="",
    )
    assert (
        "branch=main%26per_page%3D100%23frag&status=completed&per_page=5"
        in seen_paths[0]
    )
    assert len(data["jobs"]) == 1
    assert data["jobs"][0]["head_sha"] == ""
    assert data["summary"]["failed_runs"] == 0
    assert data["summary"]["failed_jobs"] == 0
    assert any("page=2" in p for p in seen_paths)


def test_collect_ci_telemetry_rejects_token_cli_flag() -> None:
    parser = collect_ci_telemetry.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["--repo", "scarowar/insomnia-run", "--workflow", "ci.yml", "--token", "x"]
        )


def test_api_get_json_rejects_invalid_token_without_exposing_it() -> None:
    secret = "ghp_supersecret123\n"
    with pytest.raises(ValueError, match="Invalid token header characters.") as exc:
        collect_ci_telemetry.api_get_json(
            "api.github.com",
            "/repos/scarowar/insomnia-run/actions/runs",
            token=secret,
        )
    assert "ghp_supersecret123" not in str(exc.value)


def test_fetch_run_jobs_raises_when_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    def always_one(_host: str, _path: str, *, token: str = "") -> dict[str, Any]:
        return {"total_count": 2000, "jobs": [{"id": 1}]}

    monkeypatch.setattr(collect_ci_telemetry, "api_get_json", always_one)
    with pytest.raises(RuntimeError, match="truncated"):
        collect_ci_telemetry._fetch_run_jobs(
            "api.github.com", "", "scarowar/insomnia-run", 10, ""
        )


def test_collect_workflow_rejects_unfinished_or_mismatched_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_in_progress(_host: str, _path: str, *, token: str = "") -> dict[str, Any]:
        return {"id": 42, "status": "in_progress", "conclusion": None}

    monkeypatch.setattr(collect_ci_telemetry, "api_get_json", fake_in_progress)
    with pytest.raises(ValueError, match="not completed"):
        collect_ci_telemetry.collect_workflow(
            repo="scarowar/insomnia-run",
            workflow="ci.yml",
            branch="main",
            limit=5,
            run_id=42,
            host="api.github.com",
            base_path="",
            token="",
        )

    def fake_wrong_wf(_host: str, _path: str, *, token: str = "") -> dict[str, Any]:
        return {
            "id": 42,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/release.yml",
        }

    monkeypatch.setattr(collect_ci_telemetry, "api_get_json", fake_wrong_wf)
    with pytest.raises(ValueError, match="release.yml"):
        collect_ci_telemetry.collect_workflow(
            repo="scarowar/insomnia-run",
            workflow="ci.yml",
            branch="main",
            limit=5,
            run_id=42,
            host="api.github.com",
            base_path="",
            token="",
        )


def test_a1_commands_disable_bytecode_with_ib_flag() -> None:
    for _name, cmd, _need_out in run_bench._a1_commands(sys.executable, ROOT):
        assert "-IB" in cmd


def test_run_a4_clears_stale_parsed_and_separates_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    class _Done:
        returncode = 0
        stdout = "=== 2 passed in 0.10s ==="
        stderr = ""

    def fake_run(*_args: Any, **_kwargs: Any) -> _Done:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _Done()
        raise OSError("boom")

    monkeypatch.setattr(run_bench.subprocess, "run", fake_run)
    result = run_bench.run_a4_pytest(python_bin=sys.executable, repo_root=ROOT, runs=2)
    assert len(result["samples_s"]) == 1
    assert len(result["incomplete_s"]) == 1
    assert result["errors"] == 1
    assert result["parsed"] == {}


def test_main_ab_mode_honors_diagnostic_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_file = tmp_path / "ab.json"
    monkeypatch.setattr(
        run_bench,
        "run_diagnostics",
        lambda **_: {"importtime_top20": [{"cum_ms": 1.0, "self_ms": 1.0, "mod": "x"}]},
    )
    rc = run_bench.main(
        [
            "--ab-repo-b",
            str(ROOT),
            "--runs",
            "1",
            "--diagnostic",
            "--output",
            str(out_file),
        ]
    )
    assert rc == 0
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert "diagnostics" in payload
    assert "ab_markdown" in payload


def test_collect_workflow_strips_ref_suffix_from_run_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_get(_host: str, path: str, *, token: str = "") -> dict[str, Any]:
        if path.endswith("/jobs?per_page=100&page=1"):
            return {"total_count": 0, "jobs": []}
        return {
            "id": 99,
            "status": "completed",
            "conclusion": "success",
            "head_branch": "feat/slash",
            "path": ".github/workflows/ci.yml@refs/heads/feat/slash",
        }

    monkeypatch.setattr(collect_ci_telemetry, "api_get_json", fake_get)
    result = collect_ci_telemetry.collect_workflow(
        repo="scarowar/insomnia-run",
        workflow="ci.yml",
        branch="main",
        limit=5,
        run_id=99,
        host="api.github.com",
        base_path="",
        token="",
    )
    assert result["workflow"] == "ci.yml"
    assert result["branch"] == "feat/slash"

    def fake_wrong_ref(_host: str, _path: str, *, token: str = "") -> dict[str, Any]:
        return {
            "id": 100,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/release.yml@refs/heads/main",
        }

    monkeypatch.setattr(collect_ci_telemetry, "api_get_json", fake_wrong_ref)
    with pytest.raises(ValueError, match="release.yml"):
        collect_ci_telemetry.collect_workflow(
            repo="scarowar/insomnia-run",
            workflow="ci.yml",
            branch="main",
            limit=5,
            run_id=100,
            host="api.github.com",
            base_path="",
            token="",
        )


def test_run_a3_subprocess_scales_timeout_and_returns_error_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_timeouts: list[int] = []

    def fake_timeout(cmd: list[str], **kwargs: Any) -> Any:
        timeout = kwargs["timeout"]
        seen_timeouts.append(timeout)
        raise run_bench.subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    monkeypatch.setattr(run_bench.subprocess, "run", fake_timeout)
    result = run_bench._run_a3_subprocess(
        python_bin=sys.executable,
        repo_root=ROOT,
        runs=5,
        tiers=("small", "medium", "hostile"),
    )
    assert seen_timeouts == [450]
    assert "error" in result
    assert "450s" in result["error"]


def test_main_ab_and_normal_modes_preserve_results_when_diagnostics_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("missing typer")

    monkeypatch.setattr(run_bench, "run_diagnostics", boom)

    ab_out = tmp_path / "ab_fail.json"
    ab_rc = run_bench.main(
        [
            "--ab-repo-b",
            str(ROOT),
            "--runs",
            "1",
            "--diagnostic",
            "--output",
            str(ab_out),
        ]
    )
    assert ab_rc == 0
    ab_payload = json.loads(ab_out.read_text(encoding="utf-8"))
    assert "ab_markdown" in ab_payload
    assert ab_payload["diagnostics"] == {"error": "missing typer"}

    normal_out = tmp_path / "normal_fail.json"
    monkeypatch.setattr(
        run_bench,
        "run_a1_startup",
        lambda **_: {"python_noop": {"median_ms": 1.0}},
    )
    normal_rc = run_bench.main(
        [
            "--suite",
            "a1",
            "--runs",
            "1",
            "--diagnostic",
            "--output",
            str(normal_out),
        ]
    )
    assert normal_rc == 0
    normal_payload = json.loads(normal_out.read_text(encoding="utf-8"))
    assert normal_payload["suites"]["a1"] == {"python_noop": {"median_ms": 1.0}}
    assert normal_payload["diagnostics"] == {"error": "missing typer"}


def test_compare_ab_enforces_min_delta_pct_when_iqr_is_zero() -> None:
    base = run_bench.summarize_samples([100.0] * 5)
    tiny = run_bench.summarize_samples([99.99] * 5)
    res = run_bench.compare_ab(base, tiny)
    assert res.delta_pct == pytest.approx(-0.01)
    assert res.verdict == "no measurable difference"


def test_run_a1_startup_excludes_failed_timings_from_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_time(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"elapsed_ms": 1.0, "ok": False, "returncode": 1, "stdout_bytes": 0}
        return {"elapsed_ms": 50.0, "ok": True, "returncode": 0, "stdout_bytes": 4}

    monkeypatch.setattr(run_bench, "_time_subprocess", fake_time)
    result = run_bench.run_a1_startup(python_bin=sys.executable, runs=1, repo_root=ROOT)
    noop = result["benchmarks"]["python_noop"]
    assert noop["errors"] == 1
    assert noop["samples_ms"] == []
    assert noop["summary"]["n"] == 0


def test_main_ab_rejects_non_a1_suites_and_empty_a3_tiers() -> None:
    with pytest.raises(SystemExit):
        run_bench.main(["--suite", "a2", "--ab-repo-b", str(ROOT), "--runs", "1"])
    with pytest.raises(SystemExit):
        run_bench.main(["--suite", "a3", "--a3-tiers", ",,,", "--runs", "1"])
    with pytest.raises(SystemExit):
        run_bench.main(["--suite", "a3", "--a3-tiers", "bogus", "--runs", "1"])


def test_main_a3_uses_subprocess_for_venv_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alias = tmp_path / "python-venv-alias"
    alias.symlink_to(sys.executable)
    sub_called = False

    def fake_sub(**_kwargs: Any) -> dict[str, Any]:
        nonlocal sub_called
        sub_called = True
        return {"suite": "a3", "tiers": {}}

    monkeypatch.setattr(run_bench, "_run_a3_subprocess", fake_sub)
    out = tmp_path / "a3.json"
    rc = run_bench.main(
        [
            "--suite",
            "a3",
            "--python",
            str(alias),
            "--runs",
            "1",
            "--a3-tiers",
            "small",
            "--output",
            str(out),
        ]
    )
    assert rc == 0
    assert sub_called is True


def test_main_a3_avoids_subprocess_for_bare_command_matching_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inproc_called = False

    def fake_inproc(**_kwargs: Any) -> dict[str, Any]:
        nonlocal inproc_called
        inproc_called = True
        return {"suite": "a3", "tiers": {}}

    monkeypatch.setattr(run_bench.shutil, "which", lambda _cmd: sys.executable)
    monkeypatch.setattr(run_bench, "run_a3_reports", fake_inproc)
    monkeypatch.setattr(
        run_bench,
        "_run_a3_subprocess",
        lambda **_: (_ for _ in ()).throw(AssertionError("unexpected subprocess")),
    )
    out = tmp_path / "a3_bare.json"
    rc = run_bench.main(
        [
            "--suite",
            "a3",
            "--python",
            "python3",
            "--runs",
            "1",
            "--a3-tiers",
            "small",
            "--output",
            str(out),
        ]
    )
    assert rc == 0
    assert inproc_called is True


def test_run_a3_subprocess_returns_error_on_nonzero_and_bad_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Proc:
        def __init__(self, returncode: int, stdout: str) -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = ""

    monkeypatch.setattr(run_bench.subprocess, "run", lambda *_, **__: _Proc(2, ""))
    res_rc = run_bench._run_a3_subprocess(
        python_bin=sys.executable, repo_root=ROOT, runs=1, tiers=("small",)
    )
    assert "error" in res_rc
    assert "exit 2" in res_rc["error"]

    monkeypatch.setattr(
        run_bench.subprocess, "run", lambda *_, **__: _Proc(0, "not json")
    )
    res_json = run_bench._run_a3_subprocess(
        python_bin=sys.executable, repo_root=ROOT, runs=1, tiers=("small",)
    )
    assert "error" in res_json
    assert "invalid JSON" in res_json["error"]

    for bad_a3 in (["a", "b"], "str", [], [["k", "v"]]):
        monkeypatch.setattr(
            run_bench.subprocess,
            "run",
            lambda *_a, _v=bad_a3, **_kw: _Proc(0, json.dumps({"suites": {"a3": _v}})),
        )
        res_shape = run_bench._run_a3_subprocess(
            python_bin=sys.executable, repo_root=ROOT, runs=1, tiers=("small",)
        )
        assert "error" in res_shape
        assert "expected object suites.a3" in res_shape["error"]


def test_run_a3_reports_rejects_stale_sys_modules(tmp_path: Path) -> None:
    importlib.import_module("insomnia_run")

    other_repo = tmp_path / "other"
    other_repo.mkdir()
    with pytest.raises(RuntimeError, match="already loaded from"):
        run_bench.run_a3_reports(repo_root=other_repo, runs=1, tiers=("small",))


def test_ensure_repo_module_origin_allows_repo_venv_and_rejects_other_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeMod:
        def __init__(self, path: Path) -> None:
            self.__file__ = str(path)

    repo = tmp_path / "repo"
    repo_venv_init = (
        repo
        / ".venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "insomnia_run"
        / "__init__.py"
    )
    repo_venv_init.parent.mkdir(parents=True)
    repo_venv_init.write_text("", encoding="utf-8")

    other_venv_init = (
        tmp_path
        / "other"
        / ".venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "insomnia_run"
        / "__init__.py"
    )
    other_venv_init.parent.mkdir(parents=True)
    other_venv_init.write_text("", encoding="utf-8")

    monkeypatch.setitem(sys.modules, "insomnia_run", _FakeMod(repo_venv_init))
    run_bench._ensure_repo_module_origin(repo)

    monkeypatch.setitem(sys.modules, "insomnia_run", _FakeMod(other_venv_init))
    with pytest.raises(RuntimeError, match="already loaded from"):
        run_bench._ensure_repo_module_origin(repo)


def test_fetch_run_jobs_pins_run_attempt_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def fake_get(_host: str, path: str, *, token: str = "") -> dict[str, Any]:
        seen.append(path)
        return {"total_count": 0, "jobs": []}

    monkeypatch.setattr(collect_ci_telemetry, "api_get_json", fake_get)
    collect_ci_telemetry._fetch_run_jobs(
        "api.github.com", "", "scarowar/insomnia-run", 42, "", run_attempt=2
    )
    assert "/actions/runs/42/attempts/2/jobs?per_page=100&page=1" in seen[0]


def test_collect_run_jobs_excludes_skipped_and_neutral_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        collect_ci_telemetry,
        "_fetch_run_jobs",
        lambda *_a, **_kw: [],
    )
    runs = [
        {"id": 1, "status": "completed", "conclusion": "skipped"},
        {"id": 2, "status": "completed", "conclusion": "neutral"},
        {"id": 3, "status": "completed", "conclusion": "failure"},
        {"id": 4, "status": "completed", "conclusion": "cancelled"},
    ]
    _jobs, failed_runs, failed_jobs, _incomplete = (
        collect_ci_telemetry._collect_run_jobs(
            runs=runs, host="api.github.com", base_path="", repo="o/r", token=""
        )
    )
    assert failed_runs == 2
    assert failed_jobs == 0


def test_compare_ab_applies_min_delta_pct_before_rounding() -> None:
    base = run_bench.summarize_samples([100.0] * 5)
    almost_one_pct = run_bench.summarize_samples([100.999] * 5)
    res = run_bench.compare_ab(base, almost_one_pct)
    assert res.delta_pct == pytest.approx(1.0)
    assert res.verdict == "no measurable difference"

    base_ten = run_bench.summarize_samples([10.0] * 5)
    assert (
        run_bench.compare_ab(base_ten, run_bench.summarize_samples([10.1] * 5)).verdict
        == "slower"
    )
    assert (
        run_bench.compare_ab(base_ten, run_bench.summarize_samples([9.9] * 5)).verdict
        == "faster"
    )


def test_run_a2_archive_excludes_failed_attempts_from_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def fake_extract(**_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "elapsed_ms": 1.0,
            "ok": False,
            "returncode": 1,
            "verified_sha256_ok": False,
            "archive_bytes": 100,
        }

    monkeypatch.setattr(run_bench, "run_single_a2_extract", fake_extract)
    res = run_bench.run_a2_archive(
        python_bin=sys.executable,
        repo_root=ROOT,
        size_mb=1,
        runs=1,
        formats=("zip",),
        work_dir=tmp_path,
    )
    assert calls == 2
    for scenario in ("cache_miss", "cache_hit"):
        bucket = res["benchmarks"][f"a2_zip_{scenario}"]
        assert bucket["errors"] == 1
        assert bucket["samples_ms"] == []
        assert bucket["summary"]["n"] == 0


def test_run_selected_suites_catches_inproc_a3_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("stale origin")

    monkeypatch.setattr(run_bench, "_is_same_python", lambda _py: True)
    monkeypatch.setattr(run_bench, "run_a3_reports", boom)
    args = run_bench.build_parser().parse_args(["--suite", "a3"])
    results = run_bench._run_selected_suites(
        suites={"a3"},
        args=args,
        repo_root=ROOT,
        default_runs=1,
        a4_runs=1,
        tiers=("small",),
    )
    assert results["a3"] == {"error": "stale origin"}


def test_run_a3_reports_excludes_timings_when_validation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_bench,
        "_validate_a3_outputs",
        lambda *_a, **_kw: ({}, 0, 0, False),
    )
    res = run_bench.run_a3_reports(repo_root=ROOT, runs=1, tiers=("small",))
    small = res["tiers"]["small"]
    assert small["errors"] == 1
    for metric in small["metrics"].values():
        assert metric["samples_ms"] == []
        assert metric["summary"]["n"] == 0


def test_run_a4_pytest_excludes_nonzero_exit_timings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Fail:
        returncode = 1
        stdout = "=== 1 failed in 0.10s ==="
        stderr = ""

    monkeypatch.setattr(run_bench.subprocess, "run", lambda *_, **__: _Fail())
    res = run_bench.run_a4_pytest(python_bin=sys.executable, repo_root=ROOT, runs=1)
    assert res["errors"] == 1
    assert res["samples_s"] == []
    assert len(res["incomplete_s"]) == 1
    assert res["summary"]["n"] == 0


def test_run_a3_subprocess_returns_error_on_launch_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(*_a: Any, **_kw: Any) -> Any:
        raise FileNotFoundError("no such python")

    monkeypatch.setattr(run_bench.subprocess, "run", missing)
    res = run_bench._run_a3_subprocess(
        python_bin="/nonexistent/python",
        repo_root=ROOT,
        runs=1,
        tiers=("small",),
    )
    assert "error" in res
    assert "launch failed" in res["error"]


def test_collect_workflow_rejects_bad_run_path_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_path in ("evil/other/ci.yml@refs/heads/main", "", None):
        monkeypatch.setattr(
            collect_ci_telemetry,
            "api_get_json",
            lambda *_a, _p=bad_path, **_kw: {
                "id": 7,
                "status": "completed",
                "conclusion": "success",
                "path": _p,
            },
        )
        with pytest.raises(ValueError, match=r"\.github/workflows/"):
            collect_ci_telemetry.collect_workflow(
                repo="scarowar/insomnia-run",
                workflow="ci.yml",
                branch="main",
                limit=5,
                run_id=7,
                host="api.github.com",
                base_path="",
                token="",
            )


def test_resolve_api_endpoint_normalizes_trailing_dot_and_blocks_dot_segments() -> None:
    assert collect_ci_telemetry.resolve_api_endpoint("https://acme.ghe.com.", None) == (
        "api.acme.ghe.com",
        "",
    )
    assert collect_ci_telemetry.resolve_api_endpoint(
        "https://api.github.com", None
    ) == (
        "api.github.com",
        "",
    )
    for bad_api in (
        "https://api.github.com/./v3",
        "https://api.github.com/%2e%2e/x",
        "https://api.github.com/%2525252e%2525252e/x",
        "https://api.github.com/%2525255c/x",
        "https://api.github.com/v3/.",
    ):
        with pytest.raises(ValueError):
            collect_ci_telemetry.resolve_api_endpoint(None, bad_api)
    assert collect_ci_telemetry.resolve_api_endpoint("https://github.com..", None) == (
        "github.com..",
        "/api/v3",
    )
    assert collect_ci_telemetry.resolve_api_endpoint(
        "https://acme.ghe.com..", None
    ) == ("acme.ghe.com..", "/api/v3")


def test_fetch_run_jobs_rejects_invalid_total_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_total in (None, "notanint", True, -1):
        monkeypatch.setattr(
            collect_ci_telemetry,
            "api_get_json",
            lambda *_a, _t=bad_total, **_kw: {"total_count": _t, "jobs": []},
        )
        with pytest.raises(RuntimeError, match="invalid total_count"):
            collect_ci_telemetry._fetch_run_jobs(
                "api.github.com", "", "scarowar/insomnia-run", 10, ""
            )


def test_collect_run_jobs_separates_run_and_job_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        collect_ci_telemetry,
        "_fetch_run_jobs",
        lambda *_a, **_kw: [
            {"name": "A", "conclusion": "failure"},
            {"name": "B", "conclusion": "cancelled"},
        ],
    )
    runs = [
        {"id": 1, "status": "completed", "conclusion": "failure"},
        {"id": 2, "status": "completed", "conclusion": "success"},
    ]
    _jobs, failed_runs, failed_jobs, _incomplete = (
        collect_ci_telemetry._collect_run_jobs(
            runs=runs, host="api.github.com", base_path="", repo="o/r", token=""
        )
    )
    assert failed_runs == 1
    assert failed_jobs == 2


def test_missing_collection_fields_rejected_and_empty_lists_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_jobs in ({}, {"jobs": "nope", "total_count": 0}, {"jobs": []}):
        monkeypatch.setattr(
            collect_ci_telemetry,
            "api_get_json",
            lambda *_a, _p=bad_jobs, **_kw: _p,
        )
        with pytest.raises(RuntimeError):
            collect_ci_telemetry._fetch_run_jobs(
                "api.github.com", "", "scarowar/insomnia-run", 10, ""
            )

    monkeypatch.setattr(
        collect_ci_telemetry,
        "api_get_json",
        lambda *_a, **_kw: {"jobs": [], "total_count": 0},
    )
    assert (
        collect_ci_telemetry._fetch_run_jobs(
            "api.github.com", "", "scarowar/insomnia-run", 10, ""
        )
        == []
    )

    for bad_listing in ({}, {"workflow_runs": "nope"}):
        monkeypatch.setattr(
            collect_ci_telemetry,
            "api_get_json",
            lambda *_a, _p=bad_listing, **_kw: _p,
        )
        with pytest.raises(RuntimeError, match="workflow_runs"):
            collect_ci_telemetry.collect_workflow(
                repo="scarowar/insomnia-run",
                workflow="ci.yml",
                branch="main",
                limit=5,
                run_id=None,
                host="api.github.com",
                base_path="",
                token="",
            )

    monkeypatch.setattr(
        collect_ci_telemetry,
        "api_get_json",
        lambda *_a, **_kw: {"workflow_runs": []},
    )
    empty = collect_ci_telemetry.collect_workflow(
        repo="scarowar/insomnia-run",
        workflow="ci.yml",
        branch="main",
        limit=5,
        run_id=None,
        host="api.github.com",
        base_path="",
        token="",
    )
    assert empty["runs_inspected"] == 0


@pytest.mark.parametrize(
    ("line", "expected_passed"),
    [
        ("1 deselected, 3 passed in 0.42s", 3),
        ("2 xfailed, 5 passed in 1.10s", 5),
        ("1 xpassed, 2 passed in 0.20s", 2),
        ("1 warning, 4 passed in 0.30s", 4),
    ],
)
def test_pytest_summary_regex_accepts_non_result_leading_counts(
    line: str, expected_passed: int
) -> None:
    assert run_bench._PYTEST_SUMMARY_RE.search(line) is not None
    assert run_bench.parse_pytest_summary(line) == {
        "passed": expected_passed,
        "skipped": 0,
        "failed": 0,
        "errors": 0,
        "durations": [],
    }


def test_parse_pytest_summary_skips_non_result_only_lines() -> None:
    mixed = run_bench.parse_pytest_summary("3 passed in 0.10s\n1 warning in 0.10s")
    assert mixed["passed"] == 3
    assert mixed["skipped"] == 0
    assert mixed["failed"] == 0
    assert mixed["errors"] == 0

    warning_only = run_bench.parse_pytest_summary("1 warning in 0.10s")
    assert warning_only["passed"] == 0
    assert warning_only["skipped"] == 0
    assert warning_only["failed"] == 0
    assert warning_only["errors"] == 0

    deselected = run_bench.parse_pytest_summary(
        "1 failed, 4 passed in 0.80s\n2 deselected in 0.05s"
    )
    assert deselected["failed"] == 1
    assert deselected["passed"] == 4


def test_resolve_api_endpoint_rejects_port_zero() -> None:
    with pytest.raises(ValueError, match="port 0"):
        collect_ci_telemetry.resolve_api_endpoint(server_url="https://ghes.example:0")
    with pytest.raises(ValueError, match="port 0"):
        collect_ci_telemetry.resolve_api_endpoint(
            api_url="https://ghes.example:0/api/v3"
        )


def test_export_perfetto_trace_separates_queue_exec_and_steps() -> None:
    run_meta = {"id": 42, "run_number": 9, "head_sha": "abcdef123456"}
    job = {
        "name": "Lint",
        "conclusion": "success",
        "runner_name": "ubuntu-1",
        "labels": ["ubuntu-latest"],
        "created_at": "2026-12-21T10:00:00Z",
        "started_at": "2026-12-21T10:00:05Z",
        "completed_at": "2026-12-21T10:00:20Z",
        "steps": [
            {
                "name": "Run ruff",
                "conclusion": "success",
                "started_at": "2026-12-21T10:00:06Z",
                "completed_at": "2026-12-21T10:00:11Z",
            }
        ],
    }
    rec = collect_ci_telemetry.compute_job_metrics(run_meta, job)
    trace = collect_ci_telemetry.export_perfetto_trace([rec])
    assert trace["displayTimeUnit"] == "ms"
    events = trace["traceEvents"]
    assert [e["ph"] for e in events] == ["M", "X", "X", "X"]
    assert events[0]["name"] == "thread_name"
    assert events[0]["args"] == {"name": "Lint"}
    queue_ev, exec_ev, step_ev = events[1], events[2], events[3]
    assert (queue_ev["cat"], queue_ev["ts"], queue_ev["dur"]) == (
        "queue",
        0,
        5_000_000,
    )
    assert (exec_ev["cat"], exec_ev["ts"], exec_ev["dur"]) == (
        "exec",
        5_000_000,
        15_000_000,
    )
    assert (step_ev["cat"], step_ev["ts"], step_ev["dur"]) == (
        "step",
        6_000_000,
        5_000_000,
    )
    assert step_ev["name"] == "Run ruff"


def test_render_waterfall_html_is_zero_cdn_and_escapes_job_names() -> None:
    payload = {
        "repo": "scarowar/insomnia-run",
        "workflow": "ci.yml",
        "branch": "main",
        "runs_inspected": 1,
        "summary": {"total_job_seconds": 15.0, "total_runner_min": 0.25},
        "jobs": [
            {
                "job": "<script>alert(1)</script>",
                "queue_s": 5.0,
                "exec_s": 10.0,
                "billed_min_norm": 1,
                "_created_ts": 100.0,
                "_started_ts": 105.0,
                "_completed_ts": 115.0,
            }
        ],
    }
    html_out = collect_ci_telemetry.render_waterfall_html(payload)
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert "<script" not in html_out.lower()
    assert "<link" not in html_out.lower()
    assert "http://" not in html_out.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in html_out


def test_collect_telemetry_cli_emits_perfetto_waterfall_and_strips_internal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sample_data = {
        "repo": "scarowar/insomnia-run",
        "workflow": "ci.yml",
        "branch": "main",
        "runs_inspected": 1,
        "summary": {"total_job_seconds": 10.0, "total_runner_min": 0.17},
        "jobs": [
            {
                "run_id": 1,
                "job": "Lint",
                "queue_s": 2.0,
                "exec_s": 10.0,
                "billed_min_norm": 1,
                "_created_ts": 100.0,
                "_started_ts": 102.0,
                "_completed_ts": 112.0,
                "steps": [
                    {
                        "name": "Check",
                        "conclusion": "success",
                        "exec_s": 5.0,
                        "_start_ts": 103.0,
                        "_end_ts": 108.0,
                    }
                ],
            }
        ],
    }
    monkeypatch.setattr(
        collect_ci_telemetry, "collect_workflow", lambda **_kw: sample_data
    )
    json_out = tmp_path / "telemetry.json"
    perfetto_out = tmp_path / "trace.json"
    waterfall_out = tmp_path / "waterfall.html"
    rc = collect_ci_telemetry.main(
        [
            "--repo",
            "scarowar/insomnia-run",
            "--workflow",
            "ci.yml",
            "--output",
            str(json_out),
            "--perfetto-out",
            str(perfetto_out),
            "--waterfall-out",
            str(waterfall_out),
        ]
    )
    assert rc == 0
    emitted = json.loads(json_out.read_text(encoding="utf-8"))
    assert all(not k.startswith("_") for k in emitted["jobs"][0])
    assert all(not k.startswith("_") for k in emitted["jobs"][0]["steps"][0])
    trace = json.loads(perfetto_out.read_text(encoding="utf-8"))
    assert any(e.get("cat") == "exec" for e in trace["traceEvents"])
    assert "<svg " in waterfall_out.read_text(encoding="utf-8")


def test_benchmark_version_comparability_and_relative_label() -> None:
    assert run_bench.BENCHMARK_VERSION == 1
    assert set(run_bench.COMPARABLE_FROM) == {"a1", "a2", "a3", "a4"}
    assert run_bench.is_comparable({"benchmark_version": 1}, "a1") is True
    assert run_bench.is_comparable({"benchmark_version": 0}, "a1") is False
    assert run_bench.is_comparable({"benchmark_version": True}, "a1") is False
    assert run_bench.is_comparable({}, "a1") is False
    assert run_bench.is_comparable({"benchmark_version": 1}, "unknown") is False

    assert run_bench.relative_label(0.0) == "about the same"
    assert run_bench.relative_label(-4.9) == "about the same"
    assert run_bench.relative_label(4.9) == "about the same"
    assert run_bench.relative_label(-5.0) == "faster"
    assert run_bench.relative_label(5.0) == "slower"


def test_welch_t_pvalue_edge_cases_and_separation() -> None:
    assert run_bench.welch_t_pvalue([1.0], [2.0, 3.0]) is None
    assert run_bench.welch_t_pvalue([10.0, 10.0], [10.0, 10.0]) == 1.0
    assert run_bench.welch_t_pvalue([0.0, 0.0], [0.0, 0.0]) == 1.0
    assert run_bench.welch_t_pvalue([10.0, 10.0], [20.0, 20.0]) == 0.0
    assert run_bench.welch_t_pvalue([0.1 + 0.2, 0.1 + 0.2], [0.3, 0.3]) == 1.0
    assert run_bench.welch_t_pvalue([0.1] * 9, [0.1] * 3) == 1.0
    assert run_bench.welch_t_pvalue([float("nan"), 1.0], [1.0, 2.0]) is None
    assert run_bench.welch_t_pvalue([float("inf"), 1.0], [1.0, 2.0]) is None
    huge = run_bench.welch_t_pvalue([1e155, 2e155], [1e155, 3e155])
    assert huge is not None
    assert 0.0 <= huge <= 1.0
    exact = run_bench.welch_t_pvalue(
        [1.0, 2.0, 3.0, 4.0, 5.0],
        [2.5, 3.5, 4.5, 5.5, 6.5],
    )
    assert exact == pytest.approx(0.172003, abs=1e-6)
    unequal_ab = run_bench.welch_t_pvalue([10.0, 11.0, 9.0, 10.5], [12.0, 15.0, 8.0])
    unequal_ba = run_bench.welch_t_pvalue([12.0, 15.0, 8.0], [10.0, 11.0, 9.0, 10.5])
    assert unequal_ab is not None
    assert unequal_ab == unequal_ba
    sig = run_bench.welch_t_pvalue(
        [100.0, 101.0, 99.0, 100.5, 99.5],
        [70.0, 71.0, 69.0, 70.5, 69.5],
    )
    assert sig is not None
    assert sig < 0.01
    nonsig = run_bench.welch_t_pvalue(
        [100.0, 102.0, 98.0, 101.0, 99.0],
        [100.2, 101.8, 98.2, 101.1, 98.9],
    )
    assert nonsig is not None
    assert nonsig > 0.05


def test_relative_label_non_finite_and_deadzone_edges() -> None:
    assert run_bench.relative_label(float("nan")) == "inconclusive"
    assert run_bench.relative_label(float("inf")) == "inconclusive"
    assert run_bench.relative_label(0.0, deadzone_pct=0.0) == "about the same"
    with pytest.raises(ValueError, match="non-negative"):
        run_bench.relative_label(0.0, deadzone_pct=-1.0)
    with pytest.raises(ValueError, match="finite"):
        run_bench.relative_label(0.1, deadzone_pct=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        run_bench.relative_label(0.1, deadzone_pct=float("inf"))


def test_welch_shift_invariance_and_compare_ab_non_finite() -> None:
    shifted = run_bench.welch_t_pvalue(
        [1e14, 1e14 + 1.0, 1e14 + 2.0],
        [1e14 + 1.0, 1e14 + 2.0, 1e14 + 3.0],
    )
    assert shifted == pytest.approx(0.287864, abs=1e-5)
    sa = run_bench.summarize_samples([100.0] * 5)
    nan_summary = run_bench.summarize_samples([float("nan")] * 5)
    assert run_bench.compare_ab(sa, nan_summary).verdict == "inconclusive"


def test_export_perfetto_and_waterfall_edge_cases() -> None:
    import xml.etree.ElementTree as ET

    empty_trace = collect_ci_telemetry.export_perfetto_trace([])
    assert empty_trace == {"displayTimeUnit": "ms", "traceEvents": []}

    skew_jobs = [
        {
            "run_id": "not-an-int",
            "job": "Skew\x00\x07",
            "queue_s": 0.0,
            "exec_s": 0.0,
            "billed_min_norm": 0,
            "_created_ts": 105.0,
            "_started_ts": 100.0,
            "_completed_ts": 99.0,
            "steps": None,
        },
        {
            "run_id": 7,
            "job": "MissingEnd",
            "queue_s": 5.0,
            "exec_s": 10.0,
            "billed_min_norm": 1,
            "_created_ts": 150.0,
            "_started_ts": 155.0,
            "steps": [
                {
                    "name": "Early",
                    "conclusion": "success",
                    "_start_ts": 95.0,
                    "_end_ts": 98.0,
                }
            ],
        },
        {
            "run_id": 8,
            "job": "EpochOnly",
            "queue_s": 0.0,
            "exec_s": 2.0,
            "billed_min_norm": 1,
            "_completed_ts": 1_766_311_200.0,
        },
        {
            "run_id": 9,
            "job": "NonFinite",
            "queue_s": 0.0,
            "exec_s": 1.0,
            "billed_min_norm": 1,
            "_created_ts": float("nan"),
            "_started_ts": float("inf"),
            "_completed_ts": float("nan"),
        },
    ]
    trace = collect_ci_telemetry.export_perfetto_trace(skew_jobs)
    span_events = [e for e in trace["traceEvents"] if e["ph"] == "X"]
    assert all(e["ts"] >= 0 and e["dur"] >= 0 for e in span_events)
    tids = {e["tid"] for e in trace["traceEvents"] if e["ph"] == "M"}
    assert tids == {1, 2, 3, 4}

    html_out = collect_ci_telemetry.render_waterfall_html(
        {
            "repo": "o/<b>r</b>",
            "workflow": "<wf>",
            "branch": "<br>",
            "runs_inspected": 1,
            "summary": {"total_job_seconds": 10.0, "total_runner_min": 0.2},
            "jobs": skew_jobs,
        }
    )
    assert "&lt;b&gt;r&lt;/b&gt;" in html_out
    assert "&lt;wf&gt;" in html_out
    assert "&lt;br&gt;" in html_out
    svg_start = html_out.index("<svg ")
    svg_end = html_out.index("</svg>") + len("</svg>")
    root = ET.fromstring(html_out[svg_start:svg_end])
    for elem in root.iter():
        if elem.tag.endswith("rect"):
            x = float(elem.attrib["x"])
            w = float(elem.attrib["width"])
            assert x + w <= 880.1

    empty_html = collect_ci_telemetry.render_waterfall_html(
        {"repo": "o/r", "workflow": "ci.yml", "jobs": []}
    )
    assert "<rect " not in empty_html

    zero_q_html = collect_ci_telemetry.render_waterfall_html(
        {
            "jobs": [
                {
                    "job": "ZeroQ",
                    "queue_s": 0.0,
                    "exec_s": 5.0,
                    "_created_ts": 10.0,
                    "_started_ts": 10.0,
                    "_completed_ts": 15.0,
                }
            ]
        }
    )
    assert zero_q_html.count("<rect ") == 1

    orig = {"jobs": None}
    assert collect_ci_telemetry._strip_internal_fields(orig) == {"jobs": []}
    raw_dict = {"jobs": [{"job": "A", "_secret": 1, "steps": None}]}
    stripped = collect_ci_telemetry._strip_internal_fields(raw_dict)
    assert "_secret" in raw_dict["jobs"][0]
    assert stripped == {"jobs": [{"job": "A", "steps": []}]}


def test_emit_text_and_json_refuse_symlinks(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(victim)
    with pytest.raises(OSError):
        collect_ci_telemetry._emit_text("overwrite", link)
    with pytest.raises(OSError):
        collect_ci_telemetry._emit_json({"a": 1}, link)
    assert victim.read_text(encoding="utf-8") == "keep"


def test_emit_text_rejects_fifo_and_closes_fd_on_fdopen_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(OSError):
        collect_ci_telemetry._emit_text("hi", fifo)

    opened: list[int] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close

    def track_open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def fail_fdopen(*_a: Any, **_kw: Any) -> Any:
        raise OSError("boom")

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "close", track_close)
    monkeypatch.setattr(os, "fdopen", fail_fdopen)
    with pytest.raises(OSError, match="boom"):
        collect_ci_telemetry._emit_text("data", tmp_path / "out.txt")
    assert opened
    assert closed == opened


def test_perfetto_and_waterfall_handle_extreme_and_noncharacter_inputs() -> None:
    import xml.etree.ElementTree as ET

    assert collect_ci_telemetry.export_perfetto_trace(None) == {
        "displayTimeUnit": "ms",
        "traceEvents": [],
    }
    extreme = [
        {
            "run_id": float("inf"),
            "job": "Extreme\ufffe\uffff",
            "billed_min_norm": float("nan"),
            "_created_ts": -1e308,
            "_started_ts": 1e308,
            "_completed_ts": 1e308,
            "steps": [{"name": "s", "exec_s": 1e308}],
        },
        {
            "run_id": 2,
            "job": "CompletedOnly",
            "exec_s": 5.0,
            "_completed_ts": 1_700_000_010.0,
        },
        {
            "run_id": 3,
            "job": "Later",
            "queue_s": 0.0,
            "exec_s": 5.0,
            "_created_ts": 1_700_000_020.0,
            "_started_ts": 1_700_000_020.0,
            "_completed_ts": 1_700_000_025.0,
        },
    ]
    trace = collect_ci_telemetry.export_perfetto_trace(extreme)
    encoded = json.dumps(trace, allow_nan=False)
    assert "NaN" not in encoded
    exec_events = [e for e in trace["traceEvents"] if e.get("cat") == "exec"]
    assert exec_events[1]["ts"] == 0
    assert exec_events[2]["ts"] == 15_000_000

    html_out = collect_ci_telemetry.render_waterfall_html({"jobs": extreme})
    assert "infs" not in html_out
    svg_start = html_out.index("<svg ")
    svg_end = html_out.index("</svg>") + len("</svg>")
    ET.fromstring(html_out[svg_start:svg_end])


def test_collect_telemetry_cli_stdout_stays_clean_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    sample_data = {
        "repo": "scarowar/insomnia-run",
        "workflow": "ci.yml",
        "branch": "main",
        "runs_inspected": 1,
        "summary": {"total_job_seconds": 5.0, "total_runner_min": 0.08},
        "jobs": [
            {
                "run_id": 1,
                "job": "Lint",
                "queue_s": 0.0,
                "exec_s": 5.0,
                "billed_min_norm": 1,
                "_created_ts": 10.0,
                "_started_ts": 10.0,
                "_completed_ts": 15.0,
                "steps": None,
            }
        ],
    }
    monkeypatch.setattr(
        collect_ci_telemetry, "collect_workflow", lambda **_kw: sample_data
    )
    rc = collect_ci_telemetry.main(
        [
            "--repo",
            "scarowar/insomnia-run",
            "--workflow",
            "ci.yml",
            "--perfetto-out",
            str(tmp_path / "trace.json"),
            "--waterfall-out",
            str(tmp_path / "waterfall.html"),
        ]
    )
    assert rc == 0
    stdout_data = json.loads(capsys.readouterr().out)
    assert all(not k.startswith("_") for k in stdout_data["jobs"][0])
    assert stdout_data["jobs"][0]["steps"] == []


def test_waterfall_scales_within_each_run() -> None:
    import xml.etree.ElementTree as ET

    jobs = [
        {
            "run_id": 10,
            "run_number": 1,
            "job": "Day1",
            "queue_s": 5.0,
            "exec_s": 60.0,
            "billed_min_norm": 1,
            "_created_ts": 1000.0,
            "_started_ts": 1005.0,
            "_completed_ts": 1065.0,
        },
        {
            "run_id": 20,
            "run_number": 2,
            "job": "Day2",
            "queue_s": 5.0,
            "exec_s": 60.0,
            "billed_min_norm": 1,
            "_created_ts": 87400.0,
            "_started_ts": 87405.0,
            "_completed_ts": 87465.0,
        },
    ]
    html_out = collect_ci_telemetry.render_waterfall_html(
        {"repo": "o/r", "workflow": "ci.yml", "jobs": jobs}
    )
    assert "Run #1" in html_out
    assert "Run #2" in html_out
    assert "65.0s" in html_out
    svg_start = html_out.index("<svg ")
    svg_end = html_out.index("</svg>") + len("</svg>")
    root = ET.fromstring(html_out[svg_start:svg_end])
    rects = [el for el in root.iter() if el.tag.endswith("rect")]
    assert len(rects) == 4
    queue_widths = [
        float(el.attrib["width"]) for el in rects if el.attrib["fill"] == "#d4a72c"
    ]
    exec_widths = [
        float(el.attrib["width"]) for el in rects if el.attrib["fill"] == "#0969da"
    ]
    assert all(w > 40.0 for w in queue_widths)
    assert all(w > 500.0 for w in exec_widths)


def test_collect_telemetry_cli_rejects_colliding_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sample_data = {"repo": "o/r", "workflow": "ci.yml", "jobs": []}
    monkeypatch.setattr(
        collect_ci_telemetry, "collect_workflow", lambda **_kw: sample_data
    )
    target = tmp_path / "shared.json"
    target.write_text("original", encoding="utf-8")
    with pytest.raises(SystemExit, match="distinct"):
        collect_ci_telemetry.main(
            [
                "--repo",
                "o/r",
                "--workflow",
                "ci.yml",
                "--perfetto-out",
                str(target),
                "--output",
                str(tmp_path / "." / "shared.json"),
            ]
        )
    assert target.read_text(encoding="utf-8") == "original"


def test_run_ab_a1_alternates_order_and_reports_welch_and_band(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    order: list[str] = []

    def fake_commands(_py: str, repo: Path) -> list[tuple[str, list[str], bool]]:
        return [("probe", [repo.name], False)]

    def fake_time(cmd: list[str], **_kw: Any) -> dict[str, Any]:
        side = cmd[0]
        order.append(side)
        base = 100.0 if side == "repo_a" else 80.0
        jitter = (len(order) % 3) * 0.5
        return {"elapsed_ms": base + jitter, "ok": True, "returncode": 0}

    monkeypatch.setattr(run_bench, "_a1_commands", fake_commands)
    monkeypatch.setattr(run_bench, "_time_subprocess", fake_time)
    _rows, details = run_bench._run_ab_a1(
        python_a=sys.executable,
        repo_a=tmp_path / "repo_a",
        python_b=sys.executable,
        repo_b=tmp_path / "repo_b",
        runs=5,
    )
    assert order == [
        "repo_a",
        "repo_b",
        "repo_b",
        "repo_a",
        "repo_a",
        "repo_b",
        "repo_b",
        "repo_a",
        "repo_a",
        "repo_b",
    ]
    probe = details["probe"]
    assert probe["welch_p"] is not None
    assert probe["welch_p"] < 0.01
    assert probe["relative_band"] == "faster"

    _rows_short, details_short = run_bench._run_ab_a1(
        python_a=sys.executable,
        repo_a=tmp_path / "repo_a",
        python_b=sys.executable,
        repo_b=tmp_path / "repo_b",
        runs=4,
    )
    assert details_short["probe"]["comparison"]["verdict"] == "inconclusive"
    assert details_short["probe"]["relative_band"] == "inconclusive"
    assert details_short["probe"]["welch_p"] is None


def test_run_ab_a1_consistency_for_noisy_round_error_and_slower(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_commands(_py: str, repo: Path) -> list[tuple[str, list[str], bool]]:
        return [("probe", [repo.name], False)]

    def run_seq(
        seq_a: list[float],
        seq_b: list[float],
        ok_b: list[bool] | None = None,
    ) -> dict[str, Any]:
        ia = ib = 0

        def fake_time(cmd: list[str], **_kw: Any) -> dict[str, Any]:
            nonlocal ia, ib
            if cmd[0] == "repo_a":
                val = seq_a[ia]
                ia += 1
                return {"elapsed_ms": val, "ok": True, "returncode": 0}
            val = seq_b[ib]
            ok = True if ok_b is None else ok_b[ib]
            ib += 1
            return {"elapsed_ms": val, "ok": ok, "returncode": 0 if ok else 1}

        monkeypatch.setattr(run_bench, "_a1_commands", fake_commands)
        monkeypatch.setattr(run_bench, "_time_subprocess", fake_time)
        _rows, details = run_bench._run_ab_a1(
            python_a=sys.executable,
            repo_a=tmp_path / "repo_a",
            python_b=sys.executable,
            repo_b=tmp_path / "repo_b",
            runs=len(seq_a),
        )
        return details["probe"]

    noisy = run_seq([80, 90, 100, 110, 120], [72, 82, 92, 102, 112])
    assert noisy["comparison"]["verdict"] == "no measurable difference"
    assert noisy["relative_band"] == "about the same"

    rounded = run_seq([10000.0] * 5, [9500.4] * 5)
    assert rounded["relative_band"] == "about the same"

    errored = run_seq([100.0] * 5, [80.0] * 5, [True, True, True, True, False])
    assert errored["comparison"]["verdict"] == "inconclusive"
    assert errored["relative_band"] == "inconclusive"
    assert errored["welch_p"] is None

    slower = run_seq([80.0] * 5, [100.0] * 5)
    assert slower["comparison"]["verdict"] == "slower"
    assert slower["relative_band"] == "slower"

    exact_five = run_seq([14.0] * 5, [13.3] * 5)
    assert exact_five["comparison"]["verdict"] == "faster"
    assert exact_five["relative_band"] == "faster"


def test_main_payload_includes_benchmark_version_and_comparable_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        run_bench, "collect_host_metadata", lambda *_a, **_kw: {"git_sha": "abc1234"}
    )
    monkeypatch.setattr(
        run_bench,
        "run_a1_startup",
        lambda **_kw: {"suite": "a1", "benchmarks": {}},
    )
    out = tmp_path / "bench.json"
    rc = run_bench.main(["--suite", "a1", "--runs", "1", "--output", str(out)])
    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["benchmark_version"] == 1
    assert payload["comparable_from"] == {"a1": 1, "a2": 1, "a3": 1, "a4": 1}
