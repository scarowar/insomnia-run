"""Deterministic local A/B benchmark harness for insomnia-run."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal
from xml.parsers import expat

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_VERSION = 1
COMPARABLE_FROM: dict[str, int] = {"a1": 1, "a2": 1, "a3": 1, "a4": 1}
NOISE_DEADZONE_PCT = 5.0
_COMMENT_MAX_BYTES = 60_000
_SUMMARY_MAX_BYTES = 1_048_576
_MAX_A2_SIZE_MB = 512
_VALID_SUITES = frozenset({"a1", "a2", "a3", "a4"})
_VALID_A3_TIERS = frozenset({"small", "medium", "hostile"})
_KEY_SAMPLES_MS = "samples_ms"
_KEY_ERRORS = "errors"
_KEY_ELAPSED_MS = "elapsed_ms"
_KEY_SHA_OK = "verified_sha256_ok"
_KEY_SUMMARY = "summary"
_KEY_TESTS = "tests"
_KEY_FAILURES = "failures"
_KEY_SKIPPED = "skipped"
_KEY_PASSED = "passed"
_KEY_FAILED = "failed"
_KEY_UNKNOWN = "unknown"
Verdict = Literal["inconclusive", "no measurable difference", "faster", "slower"]
_VERDICT_INCONCLUSIVE: Final[Verdict] = "inconclusive"
_VERDICT_NO_DIFF: Final[Verdict] = "no measurable difference"
_VERDICT_FASTER: Final[Verdict] = "faster"
_VERDICT_SLOWER: Final[Verdict] = "slower"
_LABEL_SAME: Final[str] = "about the same"
_ENV_NO_BYTECODE = "PYTHONDONTWRITEBYTECODE"
_PYTEST_DURATION_RE = re.compile(r"^\s*\d+\.\d+s\s+(call|setup|teardown)\s+\S+")
_PYTEST_SUMMARY_RE = re.compile(
    r"^(?:=+\s*)?(\d+\s+(?:passed|skipped|failed|errors?|warnings?|deselected|xfailed|xpassed)(?:,\s*\d+\s+(?:passed|skipped|failed|errors?|warnings?|deselected|xfailed|xpassed))*)\s+in\s+\d+(?:\.\d+)?s"
)
_PYTEST_COUNT_RE = re.compile(r"(\d+)\s+(passed|skipped|failed|errors?)\b")


@dataclass(frozen=True)
class SampleSummary:
    n: int
    median: float
    iqr: float
    min: float
    max: float


@dataclass(frozen=True)
class ComparisonResult:
    delta_pct: float
    verdict: Verdict


@dataclass(frozen=True)
class TableRow:
    name: str
    side_a: SampleSummary
    side_b: SampleSummary
    errors_a: int
    errors_b: int
    comparison: ComparisonResult
    limiter: str


def _percentile(sorted_values: list[float], pct: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * pct
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    frac = pos - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def summarize_samples(samples: list[float]) -> SampleSummary:
    if not samples:
        raise ValueError("samples must be non-empty")
    ordered = sorted(samples)
    q1 = _percentile(ordered, 0.25)
    med = _percentile(ordered, 0.50)
    q3 = _percentile(ordered, 0.75)
    return SampleSummary(
        n=len(ordered),
        median=round(med, 4),
        iqr=round(q3 - q1, 4),
        min=round(ordered[0], 4),
        max=round(ordered[-1], 4),
    )


def _empty_summary() -> SampleSummary:
    return SampleSummary(n=0, median=0.0, iqr=0.0, min=0.0, max=0.0)


def _summarize_or_empty(samples: list[float]) -> SampleSummary:
    return summarize_samples(samples) if samples else _empty_summary()


def _record_a1_sample(samples: list[float], errors: int, res: dict[str, Any]) -> int:
    if res["ok"]:
        samples.append(res[_KEY_ELAPSED_MS])
        return errors
    return errors + 1


def is_comparable(sample: dict[str, Any], suite: str) -> bool:
    """Gate trend comparisons on benchmark_version so methodology changes never mix."""
    minimum = COMPARABLE_FROM.get(suite)
    version = sample.get("benchmark_version")
    return (
        minimum is not None
        and isinstance(version, int)
        and not isinstance(version, bool)
        and version >= minimum
    )


def relative_label(
    delta_pct: float, *, deadzone_pct: float = NOISE_DEADZONE_PCT
) -> str:
    if not math.isfinite(deadzone_pct) or deadzone_pct < 0:
        raise ValueError("deadzone_pct must be finite and non-negative.")
    if not math.isfinite(delta_pct):
        return _VERDICT_INCONCLUSIVE
    if delta_pct == 0.0 or abs(delta_pct) < deadzone_pct:
        return _LABEL_SAME
    return _VERDICT_FASTER if delta_pct < 0 else _VERDICT_SLOWER


def _relative_label_exact(
    base_median: float,
    cand_median: float,
    *,
    deadzone_pct: float = NOISE_DEADZONE_PCT,
) -> str:
    if not math.isfinite(deadzone_pct) or deadzone_pct < 0:
        raise ValueError("deadzone_pct must be finite and non-negative.")
    if (
        not math.isfinite(base_median)
        or not math.isfinite(cand_median)
        or base_median == 0
    ):
        return _VERDICT_INCONCLUSIVE
    diff = Decimal(str(cand_median)) - Decimal(str(base_median))
    abs_pct = abs(diff / Decimal(str(base_median))) * Decimal(100)
    if diff == 0 or abs_pct < Decimal(str(deadzone_pct)):
        return _LABEL_SAME
    return _VERDICT_FASTER if diff < 0 else _VERDICT_SLOWER


def _betacf(a: float, b: float, x: float) -> float:
    fpmin = 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, 200):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        c = 1.0 + aa / c
        d = fpmin if abs(d) < fpmin else d
        c = fpmin if abs(c) < fpmin else c
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        c = 1.0 + aa / c
        d = fpmin if abs(d) < fpmin else d
        c = fpmin if abs(c) < fpmin else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-10:
            break
    return h


def _regularized_beta(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def welch_t_pvalue(samples_a: list[float], samples_b: list[float]) -> float | None:
    """Two-sided Welch's t-test p-value using pure stdlib regularized beta."""
    na, nb = len(samples_a), len(samples_b)
    if na < 2 or nb < 2:
        return None
    if not all(math.isfinite(x) for x in samples_a) or not all(
        math.isfinite(x) for x in samples_b
    ):
        return None
    ref = samples_a[0]
    max_abs = max(
        max(abs(x) for x in samples_a),
        max(abs(x) for x in samples_b),
    )
    if max_abs == 0.0:
        return 1.0
    da = [x - ref for x in samples_a]
    db = [x - ref for x in samples_b]
    scale = max(
        max(abs(x) for x in da),
        max(abs(x) for x in db),
    )
    if scale == 0.0 or scale <= 1e-14 * max_abs:
        return 1.0
    sa = [x / scale for x in da]
    sb = [x / scale for x in db]
    mean_a = sum(sa) / na
    mean_b = sum(sb) / nb
    var_a = sum((x - mean_a) ** 2 for x in sa) / (na - 1)
    var_b = sum((x - mean_b) ** 2 for x in sb) / (nb - 1)
    se2 = var_a / na + var_b / nb
    if se2 <= 1e-28:
        return (
            1.0 if math.isclose(mean_a, mean_b, rel_tol=1e-12, abs_tol=1e-12) else 0.0
        )
    t_stat = (mean_a - mean_b) / math.sqrt(se2)
    denom = ((var_a / na) ** 2) / (na - 1) + ((var_b / nb) ** 2) / (nb - 1)
    df = (se2 * se2) / denom if denom > 0.0 else float(na + nb - 2)
    x = df / (df + t_stat * t_stat)
    p_val = _regularized_beta(0.5 * df, 0.5, x)
    if not math.isfinite(p_val):
        return None
    return round(min(1.0, max(0.0, p_val)), 6)


def compare_ab(
    base: SampleSummary,
    candidate: SampleSummary,
    *,
    errors_a: int = 0,
    errors_b: int = 0,
    min_runs: int = 5,
    min_delta_pct: float = 1.0,
) -> ComparisonResult:
    if errors_a > 0 or errors_b > 0 or base.n < min_runs or candidate.n < min_runs:
        return ComparisonResult(delta_pct=0.0, verdict=_VERDICT_INCONCLUSIVE)
    if not all(
        math.isfinite(v)
        for v in (
            base.median,
            base.iqr,
            base.min,
            base.max,
            candidate.median,
            candidate.iqr,
            candidate.min,
            candidate.max,
        )
    ):
        return ComparisonResult(delta_pct=0.0, verdict=_VERDICT_INCONCLUSIVE)
    if base.median == 0:
        return ComparisonResult(delta_pct=0.0, verdict=_VERDICT_INCONCLUSIVE)
    base_dec = Decimal(str(base.median))
    cand_dec = Decimal(str(candidate.median))
    raw_delta_pct = ((candidate.median - base.median) / base.median) * 100.0
    exact_abs_delta_pct = abs((cand_dec - base_dec) / base_dec) * Decimal(100)
    delta_pct = round(raw_delta_pct, 2)
    noise_floor = max(base.iqr, candidate.iqr)
    if abs(candidate.median - base.median) <= noise_floor or (
        exact_abs_delta_pct < Decimal(str(min_delta_pct))
    ):
        return ComparisonResult(delta_pct=delta_pct, verdict=_VERDICT_NO_DIFF)
    verdict: Verdict = (
        _VERDICT_FASTER if candidate.median < base.median else _VERDICT_SLOWER
    )
    return ComparisonResult(delta_pct=delta_pct, verdict=verdict)


def format_markdown_table(rows: list[TableRow]) -> str:
    lines = [
        "| Benchmark | Side A median (IQR; min-max; n) | Side B median (IQR; min-max; n) | Delta % | Errors (A/B) | Verdict | Limiter |",
        "| :--- | :--- | :--- | ---: | :---: | :--- | :--- |",
    ]
    for row in rows:
        a_txt = (
            f"{row.side_a.median:.2f} ({row.side_a.iqr:.2f}; "
            f"{row.side_a.min:.2f}-{row.side_a.max:.2f}; n={row.side_a.n})"
        )
        b_txt = (
            f"{row.side_b.median:.2f} ({row.side_b.iqr:.2f}; "
            f"{row.side_b.min:.2f}-{row.side_b.max:.2f}; n={row.side_b.n})"
        )
        lines.append(
            f"| `{row.name}` | {a_txt} | {b_txt} | {row.comparison.delta_pct:+.1f}% | "
            f"{row.errors_a} / {row.errors_b} | {row.comparison.verdict} | {row.limiter} |"
        )
    return "\n".join(lines) + "\n"


def _git_sha(repo_root: Path) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        return _KEY_UNKNOWN
    try:
        proc = subprocess.run(
            [git_bin, "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else _KEY_UNKNOWN
    except (OSError, subprocess.TimeoutExpired):
        return _KEY_UNKNOWN


def collect_host_metadata(repo_root: Path, python_bin: str) -> dict[str, Any]:
    loadavg = list(os.getloadavg()) if hasattr(os, "getloadavg") else []
    py_version = _KEY_UNKNOWN
    try:
        py_ver = subprocess.run(
            [python_bin, "-c", "import sys; print(sys.version.split()[0])"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if py_ver.returncode == 0:
            py_version = py_ver.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        py_version = _KEY_UNKNOWN
    return {
        "git_sha": _git_sha(repo_root),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "nproc": os.cpu_count(),
        "loadavg": [round(x, 2) for x in loadavg],
        "python_version": py_version,
    }


def _time_subprocess(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    require_stdout: bool = False,
    timeout: int = 120,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {
            _KEY_ELAPSED_MS: round((time.perf_counter() - t0) * 1000.0, 3),
            "ok": False,
            "returncode": -1,
            "stdout_bytes": 0,
        }
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ok = proc.returncode == 0 and (not require_stdout or bool(proc.stdout.strip()))
    return {
        _KEY_ELAPSED_MS: round(elapsed_ms, 3),
        "ok": ok,
        "returncode": proc.returncode,
        "stdout_bytes": len(proc.stdout.encode("utf-8", errors="replace")),
    }


def _a1_commands(python_bin: str, repo_root: Path) -> list[tuple[str, list[str], bool]]:
    src = str((repo_root / "src").resolve())
    guard = (
        f"import os, sys; src = {src!r}; sys.path.insert(0, src); "
        "import insomnia_run; "
        "assert os.path.commonpath([src, os.path.realpath(insomnia_run.__file__)]) == src"
    )
    return [
        ("python_noop", [python_bin, "-IB", "-c", "pass"], False),
        (
            "cli_help",
            [
                python_bin,
                "-IB",
                "-c",
                f"{guard}; import runpy; sys.argv = ['insomnia-run', '--help']; "
                "runpy.run_module('insomnia_run.main', run_name='__main__')",
            ],
            True,
        ),
        (
            "import_main",
            [python_bin, "-IB", "-c", f"{guard}; import insomnia_run.main"],
            False,
        ),
        (
            "import_action_runtime",
            [python_bin, "-IB", "-c", f"{guard}; import insomnia_run.action_runtime"],
            False,
        ),
        (
            "import_publication",
            [python_bin, "-IB", "-c", f"{guard}; import insomnia_run.publication"],
            False,
        ),
    ]


def run_a1_startup(*, python_bin: str, runs: int, repo_root: Path) -> dict[str, Any]:
    env = dict(os.environ)
    env[_ENV_NO_BYTECODE] = "1"
    commands = _a1_commands(python_bin, repo_root)
    buckets: dict[str, dict[str, Any]] = {
        name: {_KEY_SAMPLES_MS: [], _KEY_ERRORS: 0} for name, _, _ in commands
    }
    for _ in range(runs):
        for name, cmd, need_out in commands:
            res = _time_subprocess(cmd, cwd=repo_root, env=env, require_stdout=need_out)
            buckets[name][_KEY_ERRORS] = _record_a1_sample(
                buckets[name][_KEY_SAMPLES_MS], buckets[name][_KEY_ERRORS], res
            )
    for bucket in buckets.values():
        bucket[_KEY_SUMMARY] = asdict(_summarize_or_empty(bucket[_KEY_SAMPLES_MS]))
    return {"suite": "a1", "benchmarks": buckets}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _synthetic_payload(size_bytes: int) -> bytes:
    header = b"#!/bin/sh\necho 99.0.0\n# "
    body_size = max(0, size_bytes - len(header))
    chunk_size = 65_536
    compress_block = b"A" * chunk_size
    chunks: list[bytes] = [header]
    remaining = body_size
    counter = 0
    while remaining > 0:
        if counter % 2 == 0:
            raw = bytearray()
            while len(raw) < min(remaining, chunk_size):
                raw.extend(
                    hashlib.sha256(f"blk-{counter}-{len(raw)}".encode()).digest()
                )
            take_bytes = bytes(raw[: min(remaining, chunk_size)])
        else:
            take_bytes = compress_block[: min(remaining, chunk_size)]
        chunks.append(take_bytes)
        remaining -= len(take_bytes)
        counter += 1
    return b"".join(chunks)


def create_synthetic_inso_archive(
    directory: Path, *, fmt: str, size_mb: int
) -> tuple[Path, str, str]:
    if size_mb < 1 or size_mb > _MAX_A2_SIZE_MB:
        raise ValueError(f"size_mb must be between 1 and {_MAX_A2_SIZE_MB}")
    payload_bytes = _synthetic_payload(size_mb * 1024 * 1024)
    payload_digest = hashlib.sha256(payload_bytes).hexdigest()
    payload_path = directory / "inso"
    payload_path.write_bytes(payload_bytes)
    payload_path.chmod(0o755)
    if fmt == "tar.xz":
        archive_path = directory / "inso-linux-x64-99.0.0.tar.xz"
        with tarfile.open(archive_path, "w:xz", preset=1) as tar:
            tar.add(payload_path, arcname="inso")
    elif fmt == "zip":
        archive_path = directory / "inso-macos-99.0.0.zip"
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(payload_path, arcname="inso")
    else:
        payload_path.unlink()
        raise ValueError(f"Unsupported archive format: {fmt}")
    payload_path.unlink()
    return archive_path, _sha256_file(archive_path), payload_digest


def run_single_a2_extract(
    *,
    python_bin: str,
    repo_root: Path,
    asset: str,
    archive_path: Path | None,
    expected_sha256: str,
    cache_dir: Path,
    install_dir: Path,
    expected_payload_sha256: str,
) -> dict[str, Any]:
    resolved_root = repo_root.resolve()
    env = dict(os.environ)
    env["RUNNER_TEMP"] = str(cache_dir.parent)
    env[_ENV_NO_BYTECODE] = "1"
    cmd = [
        python_bin,
        str(resolved_root / "scripts" / "verify_inso_release.py"),
        "--asset",
        asset,
        "--inso-sha256",
        expected_sha256,
        "--cache-directory",
        str(cache_dir),
        "--install-dir",
        str(install_dir),
        "--offline-install",
    ]
    if archive_path is not None:
        cmd.extend(["--inso-archive", str(archive_path)])
    res = _time_subprocess(cmd, cwd=resolved_root, env=env, timeout=180)
    binary = install_dir / "inso"
    sha_ok = False
    mode_ok = False
    if res["ok"]:
        try:
            st = binary.lstat()
            if stat.S_ISREG(st.st_mode):
                mode_ok = stat.S_IMODE(st.st_mode) == 0o700
                sha_ok = _sha256_file(binary) == expected_payload_sha256
        except OSError:
            mode_ok = False
            sha_ok = False
    return {
        _KEY_ELAPSED_MS: res[_KEY_ELAPSED_MS],
        "ok": res["ok"] and sha_ok and mode_ok,
        _KEY_SHA_OK: sha_ok,
        "mode_ok": mode_ok,
        "returncode": res["returncode"],
    }


def _run_a2_format(
    *,
    python_bin: str,
    repo_root: Path,
    fmt: str,
    size_mb: int,
    runs: int,
    base_dir: Path,
) -> dict[str, dict[str, Any]]:
    fixture_dir = base_dir / f"fixture-{fmt.replace('.', '_')}"
    fixture_dir.mkdir(parents=True, exist_ok=True)
    archive_path, digest, payload_digest = create_synthetic_inso_archive(
        fixture_dir, fmt=fmt, size_mb=size_mb
    )
    archive_bytes = archive_path.stat().st_size
    miss_key = f"a2_{fmt}_cache_miss"
    hit_key = f"a2_{fmt}_cache_hit"
    out: dict[str, dict[str, Any]] = {
        miss_key: {
            _KEY_SAMPLES_MS: [],
            _KEY_ERRORS: 0,
            _KEY_SHA_OK: True,
            "archive_bytes": archive_bytes,
        },
        hit_key: {
            _KEY_SAMPLES_MS: [],
            _KEY_ERRORS: 0,
            _KEY_SHA_OK: True,
            "archive_bytes": archive_bytes,
        },
    }
    for idx in range(runs):
        run_dir = base_dir / f"run-{fmt.replace('.', '_')}-{idx}"
        cache_dir = run_dir / "cache"
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            miss = run_single_a2_extract(
                python_bin=python_bin,
                repo_root=repo_root,
                asset=archive_path.name,
                archive_path=archive_path,
                expected_sha256=digest,
                cache_dir=cache_dir,
                install_dir=run_dir / "bin-miss",
                expected_payload_sha256=payload_digest,
            )
            _record_a2_sample(out[miss_key], miss)

            hit = run_single_a2_extract(
                python_bin=python_bin,
                repo_root=repo_root,
                asset=archive_path.name,
                archive_path=None,
                expected_sha256=digest,
                cache_dir=cache_dir,
                install_dir=run_dir / "bin-hit",
                expected_payload_sha256=payload_digest,
            )
            _record_a2_sample(out[hit_key], hit)
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
    for bucket in out.values():
        bucket[_KEY_SUMMARY] = asdict(_summarize_or_empty(bucket[_KEY_SAMPLES_MS]))
    return out


def run_a2_archive(
    *,
    python_bin: str,
    repo_root: Path,
    size_mb: int = 60,
    runs: int = 5,
    formats: tuple[str, ...] = ("tar.xz", "zip"),
    work_dir: Path | None = None,
) -> dict[str, Any]:
    results: dict[str, dict[str, Any]] = {}
    ctx: contextlib.AbstractContextManager[str | Path]
    if work_dir is not None:
        base_path = work_dir / "a2-bench"
        base_path.mkdir(parents=True, exist_ok=True)
        ctx = contextlib.nullcontext(base_path)
    else:
        ctx = tempfile.TemporaryDirectory(prefix="insomnia-bench-a2-")
    with ctx as tmp_dir:
        base_dir = Path(tmp_dir)
        for fmt in formats:
            results.update(
                _run_a2_format(
                    python_bin=python_bin,
                    repo_root=repo_root,
                    fmt=fmt,
                    size_mb=size_mb,
                    runs=runs,
                    base_dir=base_dir,
                )
            )
    return {"suite": "a2", "size_mb": size_mb, "benchmarks": results}


def _build_a3_fixtures(tier: str) -> tuple[str, str, int, int]:
    specs = {
        "small": (10, 3, 2, 500),
        "medium": (100, 5, 25, 1000),
        "hostile": (300, 1, 300, 76_000),
    }
    if tier not in specs:
        raise ValueError(f"Unknown A3 tier: {tier}")
    req_count, tests_per_req, fail_count, msg_len = specs[tier]
    total_tests = req_count * tests_per_req
    tap_lines = ["TAP version 13", f"1..{total_tests}"]
    executions: list[dict[str, Any]] = []
    failed_left = fail_count
    test_idx = 0
    filler = ("x" * 100 + " ") * (max(1, msg_len // 101) + 1)
    message = filler[:msg_len]
    for r_idx in range(1, req_count + 1):
        tests: list[dict[str, Any]] = []
        has_failure = False
        for t_idx in range(1, tests_per_req + 1):
            test_idx += 1
            label = f"req {r_idx} check {t_idx}"
            if failed_left > 0:
                failed_left -= 1
                has_failure = True
                tap_lines.append(f"not ok {test_idx} - {label}")
                tap_lines.append(f"  ---\n  message: {message}\n  ...")
                tests.append(
                    {
                        "testCase": label,
                        "status": _KEY_FAILED,
                        "executionTime": 12.5,
                        "errorMessage": message,
                    }
                )
            else:
                tap_lines.append(f"ok {test_idx} - {label}")
                tests.append(
                    {
                        "testCase": label,
                        "status": _KEY_PASSED,
                        "executionTime": 3.2,
                        "errorMessage": None,
                    }
                )
        executions.append(
            {
                "request": {"_id": f"req_{r_idx}", "name": f"GET /resource/{r_idx}"},
                "response": {
                    "code": 500 if has_failure else 200,
                    "status": "Error" if has_failure else "OK",
                    "responseTime": 25.0,
                },
                _KEY_TESTS: tests,
                "iteration": 1,
            }
        )
    native_payload = json.dumps({"executions": executions, "error": None})
    return "\n".join(tap_lines) + "\n", native_payload, total_tests, fail_count


def _parse_junit_counts(junit_xml: str) -> dict[str, int]:
    captured: dict[str, int] = {}

    def on_start(name: str, attrs: dict[str, str]) -> None:
        if name == "testsuite" and not captured:
            for key in (_KEY_TESTS, _KEY_FAILURES, _KEY_ERRORS, _KEY_SKIPPED):
                captured[key] = int(attrs.get(key, "0"))

    parser = expat.ParserCreate()
    parser.StartElementHandler = on_start
    parser.Parse(junit_xml, True)
    return {
        _KEY_TESTS: captured.get(_KEY_TESTS, 0),
        _KEY_FAILURES: captured.get(_KEY_FAILURES, 0),
        _KEY_ERRORS: captured.get(_KEY_ERRORS, 0),
        _KEY_SKIPPED: captured.get(_KEY_SKIPPED, 0),
    }


def _validate_a3_outputs(
    tap_report: Any,
    junit_xml: str,
    comment_md: str,
    summary_md: str,
    expected_tests: int,
    expected_failures: int,
) -> tuple[dict[str, int], int, int, bool]:
    counts = _parse_junit_counts(junit_xml)
    comment_bytes = len(comment_md.encode("utf-8"))
    summary_bytes = len(summary_md.encode("utf-8"))
    tap_ok = (
        getattr(tap_report, "complete", False) is True
        and getattr(tap_report, "run_error", None) is None
        and len(getattr(tap_report, "results", ())) == expected_tests
    )
    ok = (
        tap_ok
        and counts[_KEY_TESTS] == expected_tests
        and counts[_KEY_FAILURES] == expected_failures
        and counts[_KEY_ERRORS] == 0
        and counts[_KEY_SKIPPED] == 0
        and comment_bytes <= _COMMENT_MAX_BYTES
        and summary_bytes <= _SUMMARY_MAX_BYTES
    )
    return counts, comment_bytes, summary_bytes, ok


def _record_a2_sample(bucket: dict[str, Any], result: dict[str, Any]) -> None:
    if result["ok"]:
        bucket[_KEY_SAMPLES_MS].append(result[_KEY_ELAPSED_MS])
    else:
        bucket[_KEY_ERRORS] += 1
        bucket[_KEY_SHA_OK] = False


def _ensure_repo_module_origin(repo_root: Path) -> None:
    existing = sys.modules.get("insomnia_run")
    if existing is None:
        return
    mod_file = getattr(existing, "__file__", None)
    if mod_file:
        resolved = Path(mod_file).resolve()
        expected_src = (repo_root / "src" / "insomnia_run").resolve()
        expected_venv = (repo_root / ".venv").resolve()
        if resolved.is_relative_to(expected_src) or resolved.is_relative_to(
            expected_venv
        ):
            return
    raise RuntimeError(
        f"insomnia_run is already loaded from {mod_file}; run A3 via subprocess for {repo_root}."
    )


def _time_value(fn: Callable[[], Any]) -> tuple[Any, float]:
    t0 = time.perf_counter()
    value = fn()
    return value, round((time.perf_counter() - t0) * 1000.0, 3)


def _run_a3_iteration(
    *,
    parser: Any,
    reporter: Any,
    report_model: Any,
    parse_native_report: Callable[[str], Any],
    tap_payload: str,
    native_payload: str,
    report_json: str,
    exp_tests: int,
    exp_fails: int,
) -> tuple[dict[str, float], dict[str, int], int, int, bool]:
    timings: dict[str, float] = {}
    tap_report, timings["parse_tap_ms"] = _time_value(
        lambda: parser.parse(tap_payload, require_tap=True)
    )
    parsed, timings["parse_native_ms"] = _time_value(
        lambda: parse_native_report(native_payload)
    )
    validated, timings["validate_report_ms"] = _time_value(
        lambda: report_model.model_validate_json(report_json)
    )
    comment_md, timings["markdown_comment_ms"] = _time_value(
        lambda: reporter.generate_markdown(validated, max_bytes=_COMMENT_MAX_BYTES)
    )
    summary_md, timings["markdown_summary_ms"] = _time_value(
        lambda: reporter.generate_markdown(validated, max_bytes=_SUMMARY_MAX_BYTES)
    )
    junit_xml, timings["junit_gen_ms"] = _time_value(
        lambda: reporter.generate_junit(parsed)
    )
    counts, comment_bytes, summary_bytes, ok = _validate_a3_outputs(
        tap_report, junit_xml, comment_md, summary_md, exp_tests, exp_fails
    )
    return timings, counts, comment_bytes, summary_bytes, ok


def run_a3_reports(
    *,
    repo_root: Path,
    runs: int = 5,
    tiers: tuple[str, ...] = ("small", "medium", "hostile"),
) -> dict[str, Any]:
    _ensure_repo_module_origin(repo_root)
    src_path = str(repo_root / "src")
    if src_path not in sys.path:
        sys.path.insert(0, src_path)
    from insomnia_run.models import InsoRunReport
    from insomnia_run.native import parse_native_report
    from insomnia_run.parser import TapParser
    from insomnia_run.reporter import Reporter

    reporter = Reporter()
    parser = TapParser()
    tier_out: dict[str, Any] = {}
    for tier in tiers:
        tap_payload, native_payload, exp_tests, exp_fails = _build_a3_fixtures(tier)
        report_json = parse_native_report(native_payload).model_dump_json()
        metric_names = (
            "parse_tap_ms",
            "parse_native_ms",
            "validate_report_ms",
            "markdown_comment_ms",
            "markdown_summary_ms",
            "junit_gen_ms",
        )
        metrics: dict[str, dict[str, Any]] = {
            m: {_KEY_SAMPLES_MS: []} for m in metric_names
        }
        errors = 0
        last_counts: dict[str, int] = {}
        last_comment_bytes = 0
        last_summary_bytes = 0
        for _ in range(runs):
            timings, last_counts, last_comment_bytes, last_summary_bytes, ok = (
                _run_a3_iteration(
                    parser=parser,
                    reporter=reporter,
                    report_model=InsoRunReport,
                    parse_native_report=parse_native_report,
                    tap_payload=tap_payload,
                    native_payload=native_payload,
                    report_json=report_json,
                    exp_tests=exp_tests,
                    exp_fails=exp_fails,
                )
            )
            if ok:
                for key, value in timings.items():
                    metrics[key][_KEY_SAMPLES_MS].append(value)
            else:
                errors += 1
        for bucket in metrics.values():
            bucket[_KEY_SUMMARY] = asdict(_summarize_or_empty(bucket[_KEY_SAMPLES_MS]))
        tier_out[tier] = {
            _KEY_ERRORS: errors,
            "junit_counts": last_counts,
            "comment_bytes": last_comment_bytes,
            "summary_bytes": last_summary_bytes,
            "raw_native_bytes": len(native_payload.encode("utf-8")),
            "metrics": metrics,
        }
    return {"suite": "a3", "tiers": tier_out}


def _extract_counts_from_line(line: str) -> dict[str, int] | None:
    match = _PYTEST_SUMMARY_RE.match(line.strip())
    if not match:
        return None
    matches = _PYTEST_COUNT_RE.findall(match.group(1))
    if not matches:
        return None
    counts = {_KEY_PASSED: 0, _KEY_SKIPPED: 0, _KEY_FAILED: 0, _KEY_ERRORS: 0}
    for num, label in matches:
        key = _KEY_ERRORS if label in ("error", "errors") else label
        counts[key] = int(num)
    return counts


def parse_pytest_summary(output: str) -> dict[str, Any]:
    durations = [
        line.strip() for line in output.splitlines() if _PYTEST_DURATION_RE.match(line)
    ][:30]
    for line in reversed(output.splitlines()):
        parsed = _extract_counts_from_line(line)
        if parsed is not None:
            return {**parsed, "durations": durations}
    return {
        _KEY_PASSED: 0,
        _KEY_SKIPPED: 0,
        _KEY_FAILED: 0,
        _KEY_ERRORS: 0,
        "durations": durations,
    }


def run_a4_pytest(
    *, python_bin: str, repo_root: Path, runs: int = 1, with_cov: bool = False
) -> dict[str, Any]:
    samples_s: list[float] = []
    incomplete_s: list[float] = []
    errors = 0
    last_parsed: dict[str, Any] = {}
    for idx in range(runs):
        last_parsed = {}
        with tempfile.TemporaryDirectory(prefix=f"insomnia-bench-a4-{idx}-") as tmp:
            cmd = [
                python_bin,
                "-m",
                "pytest",
                "-q",
                "--basetemp",
                str(Path(tmp) / "bt"),
                "--durations=30",
            ]
            if with_cov:
                cmd.extend(["--cov=insomnia_run", "--cov=scripts"])
            t0 = time.perf_counter()
            completed = False
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=600,
                )
                last_parsed = parse_pytest_summary(proc.stdout + "\n" + proc.stderr)
                if proc.returncode == 0:
                    completed = True
                else:
                    errors += 1
            except (OSError, subprocess.TimeoutExpired):
                errors += 1
            elapsed = round(time.perf_counter() - t0, 3)
            if completed:
                samples_s.append(elapsed)
            else:
                incomplete_s.append(elapsed)
    summary = (
        asdict(summarize_samples(samples_s))
        if samples_s
        else {"n": 0, "median": 0.0, "iqr": 0.0, "min": 0.0, "max": 0.0}
    )
    return {
        "suite": "a4",
        "samples_s": samples_s,
        "incomplete_s": incomplete_s,
        _KEY_SUMMARY: summary,
        _KEY_ERRORS: errors,
        "parsed": last_parsed,
    }


def run_diagnostics(*, python_bin: str, repo_root: Path) -> dict[str, Any]:
    env = dict(os.environ)
    env[_ENV_NO_BYTECODE] = "1"
    src = str((repo_root / "src").resolve())
    proc = subprocess.run(
        [
            python_bin,
            "-IB",
            "-X",
            "importtime",
            "-c",
            f"import os, sys; src = {src!r}; sys.path.insert(0, src); "
            "import insomnia_run; "
            "assert os.path.commonpath([src, os.path.realpath(insomnia_run.__file__)]) == src; "
            "import insomnia_run.main",
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"importtime diagnostic failed (exit {proc.returncode}).")
    rows: list[tuple[int, int, str]] = []
    for line in proc.stderr.splitlines():
        if not line.startswith("import time:"):
            continue
        parts = line.split("|")
        if len(parts) != 3:
            continue
        try:
            self_us = int(parts[0].split(":")[1].strip())
            cum_us = int(parts[1].strip())
        except ValueError:
            continue
        rows.append((cum_us, self_us, parts[2].strip()))
    rows.sort(reverse=True)
    return {
        "importtime_top20": [
            {"cum_ms": round(c / 1000.0, 2), "self_ms": round(s / 1000.0, 2), "mod": m}
            for c, s, m in rows[:20]
        ]
    }


def _run_ab_a1(
    *,
    python_a: str,
    repo_a: Path,
    python_b: str,
    repo_b: Path,
    runs: int,
) -> tuple[list[TableRow], dict[str, Any]]:
    cmds_a = _a1_commands(python_a, repo_a)
    cmds_b = _a1_commands(python_b, repo_b)
    samples_a: dict[str, list[float]] = {n: [] for n, _, _ in cmds_a}
    samples_b: dict[str, list[float]] = {n: [] for n, _, _ in cmds_b}
    errs_a: dict[str, int] = {n: 0 for n, _, _ in cmds_a}
    errs_b: dict[str, int] = {n: 0 for n, _, _ in cmds_b}
    env = dict(os.environ)
    env[_ENV_NO_BYTECODE] = "1"
    for idx in range(runs):
        for name, ca, cb, need_out in (
            (n, ca, cb, no) for (n, ca, no), (_, cb, _) in zip(cmds_a, cmds_b)
        ):
            if idx % 2 == 0:
                ra = _time_subprocess(ca, cwd=repo_a, env=env, require_stdout=need_out)
                errs_a[name] = _record_a1_sample(samples_a[name], errs_a[name], ra)
                rb = _time_subprocess(cb, cwd=repo_b, env=env, require_stdout=need_out)
                errs_b[name] = _record_a1_sample(samples_b[name], errs_b[name], rb)
            else:
                rb = _time_subprocess(cb, cwd=repo_b, env=env, require_stdout=need_out)
                errs_b[name] = _record_a1_sample(samples_b[name], errs_b[name], rb)
                ra = _time_subprocess(ca, cwd=repo_a, env=env, require_stdout=need_out)
                errs_a[name] = _record_a1_sample(samples_a[name], errs_a[name], ra)
    rows: list[TableRow] = []
    details: dict[str, Any] = {}
    for name in samples_a:
        sa = _summarize_or_empty(samples_a[name])
        sb = _summarize_or_empty(samples_b[name])
        comp = compare_ab(sa, sb, errors_a=errs_a[name], errors_b=errs_b[name])
        rows.append(
            TableRow(name, sa, sb, errs_a[name], errs_b[name], comp, "importtime")
        )
        if comp.verdict == _VERDICT_INCONCLUSIVE:
            welch_p: float | None = None
            band: str = _VERDICT_INCONCLUSIVE
        elif comp.verdict == _VERDICT_NO_DIFF:
            welch_p = welch_t_pvalue(samples_a[name], samples_b[name])
            band = _LABEL_SAME
        else:
            welch_p = welch_t_pvalue(samples_a[name], samples_b[name])
            band = _relative_label_exact(sa.median, sb.median)
        details[name] = {
            "side_a": asdict(sa),
            "side_b": asdict(sb),
            "errors_a": errs_a[name],
            "errors_b": errs_b[name],
            "comparison": asdict(comp),
            "welch_p": welch_p,
            "relative_band": band,
        }
    return rows, details


def _emit_json(data: dict[str, Any], output: Path | None) -> None:
    encoded = json.dumps(data, indent=2) + "\n"
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(encoded, encoding="utf-8")
    else:
        sys.stdout.write(encoded)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local benchmark harness for insomnia-run"
    )
    parser.add_argument("--suite", default=None)
    parser.add_argument("--runs", type=int)
    parser.add_argument("--a2-size-mb", type=int, default=60)
    parser.add_argument("--a3-tiers", default="small,medium,hostile")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--repo-root", type=Path, default=DEFAULT_REPO_ROOT)
    parser.add_argument("--ab-python-b")
    parser.add_argument("--ab-repo-b", type=Path)
    parser.add_argument("--with-cov", action="store_true")
    parser.add_argument("--diagnostic", action="store_true")
    parser.add_argument("--output", type=Path)
    return parser


def _parse_suites(raw: str) -> set[str]:
    suites = {s.strip().lower() for s in raw.split(",") if s.strip()}
    if "all" in suites:
        return set(_VALID_SUITES)
    unknown = sorted(suites - _VALID_SUITES)
    if not suites or unknown:
        raise SystemExit(f"Invalid --suite value: {raw}")
    return suites


def _parse_a3_tiers(raw: str) -> tuple[str, ...]:
    tiers = tuple(t.strip().lower() for t in raw.split(",") if t.strip())
    unknown = [t for t in tiers if t not in _VALID_A3_TIERS]
    if not tiers or unknown:
        raise SystemExit(f"Invalid --a3-tiers value: {raw}")
    return tiers


def _is_same_python(python_bin: str) -> bool:
    has_sep = os.sep in python_bin or bool(os.altsep and os.altsep in python_bin)
    resolved = python_bin if has_sep else shutil.which(python_bin)
    if resolved is None:
        return False
    return os.path.abspath(resolved) == os.path.abspath(sys.executable)


def _run_a3_subprocess(
    *, python_bin: str, repo_root: Path, runs: int, tiers: tuple[str, ...]
) -> dict[str, Any]:
    script = str(Path(__file__).resolve())
    timeout = max(300, runs * max(1, len(tiers)) * 30)
    try:
        proc = subprocess.run(
            [
                python_bin,
                "-IB",
                script,
                "--suite",
                "a3",
                "--runs",
                str(runs),
                "--a3-tiers",
                ",".join(tiers),
                "--repo-root",
                str(repo_root.resolve()),
            ],
            cwd=repo_root.resolve(),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"error": f"A3 subprocess timed out after {timeout}s."}
    except OSError as exc:
        return {"error": f"A3 subprocess launch failed: {exc}"}
    if proc.returncode != 0:
        return {"error": f"A3 subprocess failed (exit {proc.returncode})."}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"error": f"A3 subprocess returned invalid JSON: {exc}"}
    suites_obj = data.get("suites") if isinstance(data, dict) else None
    a3_obj = suites_obj.get("a3") if isinstance(suites_obj, dict) else None
    if not isinstance(a3_obj, dict):
        return {
            "error": "A3 subprocess returned invalid JSON: expected object suites.a3"
        }
    return dict(a3_obj)


def _safe_run_diagnostics(*, python_bin: str, repo_root: Path) -> dict[str, Any]:
    try:
        return run_diagnostics(python_bin=python_bin, repo_root=repo_root)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return {"error": str(exc)}


def _resolve_cli_options(
    args: argparse.Namespace,
) -> tuple[bool, set[str], int, int, tuple[str, ...]]:
    is_ab = bool(args.ab_python_b or args.ab_repo_b)
    default_suites = {"a1"} if is_ab else {"a1", "a2", "a3"}
    suites = default_suites if args.suite is None else _parse_suites(args.suite)
    if is_ab and suites != {"a1"}:
        raise SystemExit("A/B mode supports only --suite a1")
    if args.runs is not None and args.runs < 1:
        raise SystemExit("--runs must be at least 1")
    if args.a2_size_mb < 1 or args.a2_size_mb > _MAX_A2_SIZE_MB:
        raise SystemExit(f"--a2-size-mb must be between 1 and {_MAX_A2_SIZE_MB}")
    default_runs = 5 if args.runs is None else args.runs
    a4_runs = 1 if args.runs is None else args.runs
    tiers = _parse_a3_tiers(args.a3_tiers) if "a3" in suites else ()
    return is_ab, suites, default_runs, a4_runs, tiers


def _run_selected_suites(
    *,
    suites: set[str],
    args: argparse.Namespace,
    repo_root: Path,
    default_runs: int,
    a4_runs: int,
    tiers: tuple[str, ...],
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    if "a1" in suites:
        results["a1"] = run_a1_startup(
            python_bin=args.python, runs=default_runs, repo_root=repo_root
        )
    if "a2" in suites:
        results["a2"] = run_a2_archive(
            python_bin=args.python,
            repo_root=repo_root,
            size_mb=args.a2_size_mb,
            runs=default_runs,
        )
    if "a3" in suites:
        if _is_same_python(args.python):
            try:
                results["a3"] = run_a3_reports(
                    repo_root=repo_root, runs=default_runs, tiers=tiers
                )
            except (ImportError, RuntimeError) as exc:
                results["a3"] = {"error": str(exc)}
        else:
            results["a3"] = _run_a3_subprocess(
                python_bin=args.python,
                repo_root=repo_root,
                runs=default_runs,
                tiers=tiers,
            )
    if "a4" in suites:
        results["a4"] = run_a4_pytest(
            python_bin=args.python,
            repo_root=repo_root,
            runs=a4_runs,
            with_cov=args.with_cov,
        )
    return results


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    is_ab, suites, default_runs, a4_runs, tiers = _resolve_cli_options(args)
    repo_root = args.repo_root.resolve()
    payload: dict[str, Any] = {
        "benchmark_version": BENCHMARK_VERSION,
        "comparable_from": dict(COMPARABLE_FROM),
        "host": collect_host_metadata(repo_root, args.python),
        "suites": {},
    }
    if is_ab:
        rows, details = _run_ab_a1(
            python_a=args.python,
            repo_a=repo_root,
            python_b=args.ab_python_b or args.python,
            repo_b=(args.ab_repo_b or repo_root).resolve(),
            runs=default_runs,
        )
        payload["ab_a1"] = details
        payload["ab_markdown"] = format_markdown_table(rows)
    else:
        payload["suites"] = _run_selected_suites(
            suites=suites,
            args=args,
            repo_root=repo_root,
            default_runs=default_runs,
            a4_runs=a4_runs,
            tiers=tiers,
        )
    if args.diagnostic:
        payload["diagnostics"] = _safe_run_diagnostics(
            python_bin=args.python, repo_root=repo_root
        )
    _emit_json(payload, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
