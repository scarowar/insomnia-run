"""GitHub Actions CI telemetry collector using stdlib HTTPSConnection only."""

from __future__ import annotations

import argparse
import html
import http.client
import json
import math
import os
import re
import ssl
import stat
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_WORKFLOW_RE = re.compile(r"^[A-Za-z0-9_.-]+\.ya?ml$")
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
_MAX_JOB_PAGES = 10
_CONCLUSION_SUCCESS = "success"
_CONCLUSION_SKIPPED = "skipped"
_CONCLUSION_NEUTRAL = "neutral"
_KEY_CONCLUSION = "conclusion"
_KEY_STARTED_AT = "started_at"
_KEY_COMPLETED_AT = "completed_at"
_KEY_EXEC_S = "exec_s"
_KEY_QUEUE_S = "queue_s"
_KEY_BILLED_MIN_NORM = "billed_min_norm"
_KEY_CREATED_TS = "_created_ts"
_KEY_STARTED_TS = "_started_ts"
_KEY_COMPLETED_TS = "_completed_ts"
_KEY_START_TS = "_start_ts"
_KEY_END_TS = "_end_ts"
_KEY_STEPS = "steps"
_KEY_RUNNER = "runner"
_UTF8 = "utf-8"
_REPOS_PREFIX = "/repos/"
_MAX_TS = 1e15
_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]")


def _has_control_or_space(value: str) -> bool:
    return any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)


def validate_repo_slug(repo: str) -> str:
    if not _REPO_RE.fullmatch(repo):
        raise ValueError("Invalid repository slug; expected owner/name.")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise ValueError("Invalid repository slug; dot segments are forbidden.")
    return repo


def validate_workflow_name(workflow: str) -> str:
    if not _WORKFLOW_RE.fullmatch(workflow):
        raise ValueError("Invalid workflow filename.")
    return workflow


def validate_branch_name(branch: str) -> str:
    if not branch or any(ord(ch) < 32 or ord(ch) == 127 for ch in branch):
        raise ValueError("Invalid branch name.")
    return branch


def _validate_https_url(raw: str, label: str) -> tuple[str, str, str, int | None]:
    if _has_control_or_space(raw):
        raise ValueError(f"{label} must not contain whitespace or control characters.")
    parsed = urlsplit(raw.rstrip("/"))
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{label} must use https.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} must not contain userinfo.")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label} must not contain query or fragment components.")
    port = parsed.port
    if port == 0:
        raise ValueError(f"{label} must not use port 0.")
    return parsed.netloc, parsed.hostname.lower(), parsed.path.rstrip("/"), port


def _has_invalid_api_path(path: str) -> bool:
    if "//" in path:
        return True
    decoded = path
    while (next_decoded := unquote(decoded)) != decoded:
        decoded = next_decoded
    if "\\" in decoded or "//" in decoded:
        return True
    segments = decoded.split("/")
    return "." in segments or ".." in segments


def resolve_api_endpoint(
    server_url: str | None = None, api_url: str | None = None
) -> tuple[str, str]:
    if api_url:
        netloc, _hostname, path, _port = _validate_https_url(api_url, "GITHUB_API_URL")
        if _has_invalid_api_path(path):
            raise ValueError("GITHUB_API_URL path must not contain invalid segments.")
        return netloc, path
    origin = server_url or "https://github.com"
    netloc, hostname, path, port = _validate_https_url(origin, "GITHUB_SERVER_URL")
    if path:
        raise ValueError("GITHUB_SERVER_URL must not include a path.")
    normalized_host = hostname.removesuffix(".")
    if normalized_host in ("github.com", "api.github.com"):
        if port not in (None, 443):
            raise ValueError("GITHUB_SERVER_URL for github.com must not override port.")
        return "api.github.com", ""
    if normalized_host.endswith(".ghe.com"):
        if normalized_host.startswith("api."):
            raise ValueError("GITHUB_SERVER_URL must be the tenant host, not api.*.")
        if port not in (None, 443):
            raise ValueError("GITHUB_SERVER_URL for *.ghe.com must not override port.")
        return f"api.{normalized_host}", ""
    return netloc, "/api/v3"


def _parse_ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _os_multiplier(labels: list[str]) -> int:
    lowered = {label.lower() for label in labels}
    if "self-hosted" in lowered:
        return 1
    for label in lowered:
        if label.startswith("macos-"):
            return 10
        if label.startswith("windows-"):
            return 2
    return 1


def compute_job_metrics(
    run_meta: dict[str, Any], job: dict[str, Any]
) -> dict[str, Any]:
    created_ts = _parse_ts(job["created_at"])
    started_ts = _parse_ts(job[_KEY_STARTED_AT])
    completed_ts = _parse_ts(job[_KEY_COMPLETED_AT])
    exec_s = max(0.0, completed_ts - started_ts)
    queue_s = max(0.0, started_ts - created_ts)
    labels = list(job.get("labels") or [])
    multiplier = _os_multiplier(labels)
    billed_1x = int(math.ceil(exec_s / 60.0)) if exec_s > 0 else 0
    raw_sha = run_meta.get("head_sha")
    head_sha = raw_sha[:7] if isinstance(raw_sha, str) else ""
    steps: list[dict[str, Any]] = []
    for step in job.get(_KEY_STEPS) or []:
        s_start = step.get(_KEY_STARTED_AT)
        s_end = step.get(_KEY_COMPLETED_AT)
        if s_start and s_end:
            s_start_ts = _parse_ts(s_start)
            s_end_ts = _parse_ts(s_end)
            steps.append(
                {
                    "name": step.get("name", ""),
                    _KEY_CONCLUSION: step.get(_KEY_CONCLUSION, ""),
                    _KEY_EXEC_S: round(max(0.0, s_end_ts - s_start_ts), 2),
                    _KEY_START_TS: s_start_ts,
                    _KEY_END_TS: s_end_ts,
                }
            )
    return {
        "run_id": run_meta.get("id"),
        "run_number": run_meta.get("run_number"),
        "head_sha": head_sha,
        "job": job.get("name", ""),
        _KEY_RUNNER: job.get("runner_name") or "",
        "labels": labels,
        _KEY_QUEUE_S: round(queue_s, 2),
        _KEY_EXEC_S: round(exec_s, 2),
        "raw_runner_min": round(exec_s / 60.0, 4),
        "billed_min_1x": billed_1x,
        _KEY_BILLED_MIN_NORM: billed_1x * multiplier,
        _KEY_STEPS: steps,
        _KEY_CREATED_TS: created_ts,
        _KEY_STARTED_TS: started_ts,
        _KEY_COMPLETED_TS: completed_ts,
    }


def _percentile(ordered: list[float], pct: float) -> float:
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * pct
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def summarize_runs(
    job_records: list[dict[str, Any]],
    *,
    failed_runs: int = 0,
    failed_jobs: int = 0,
    incomplete_jobs: int = 0,
) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in job_records:
        grouped.setdefault(rec["job"], []).append(rec)
    jobs_summary: dict[str, dict[str, Any]] = {}
    for name, recs in sorted(grouped.items()):
        execs = sorted(float(r[_KEY_EXEC_S]) for r in recs)
        queues = sorted(float(r["queue_s"]) for r in recs)
        jobs_summary[name] = {
            "n": len(recs),
            "median_exec_s": round(_percentile(execs, 0.50), 2),
            "iqr_exec_s": round(_percentile(execs, 0.75) - _percentile(execs, 0.25), 2),
            "min_exec_s": round(execs[0], 2),
            "max_exec_s": round(execs[-1], 2),
            "median_queue_s": round(_percentile(queues, 0.50), 2),
        }
    total_job_seconds = round(sum(float(r[_KEY_EXEC_S]) for r in job_records), 2)
    return {
        "total_job_seconds": total_job_seconds,
        "total_runner_min": round(total_job_seconds / 60.0, 2),
        "failed_runs": failed_runs,
        "failed_jobs": failed_jobs,
        "incomplete_jobs": incomplete_jobs,
        "jobs": jobs_summary,
    }


def _default_ssl_context() -> ssl.SSLContext:
    cafile = (os.environ.get("SSL_CERT_FILE") or "").strip() or None
    capath = (os.environ.get("SSL_CERT_DIR") or "").strip() or None
    context = ssl.create_default_context(cafile=cafile, capath=capath)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def api_get_json(
    host: str,
    path: str,
    *,
    token: str = "",
    timeout: float = 15.0,
    connection_factory: Callable[..., Any] = http.client.HTTPSConnection,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "insomnia-run-telemetry/1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in token):
            raise ValueError("Invalid token header characters.")
        headers["Authorization"] = f"Bearer {token}"
    kwargs: dict[str, Any] = {"timeout": timeout}
    if connection_factory is http.client.HTTPSConnection:
        kwargs["context"] = _default_ssl_context()
    conn = connection_factory(host, **kwargs)
    resp = None
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise RuntimeError(f"Refusing HTTP redirect ({resp.status}).")
        if resp.status != 200:
            raise RuntimeError(f"GitHub API returned HTTP {resp.status}.")
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise RuntimeError("GitHub API response exceeded size limit.")
        try:
            decoded = json.loads(raw.decode(_UTF8))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError("GitHub API returned invalid JSON.") from error
        if not isinstance(decoded, dict):
            raise RuntimeError("GitHub API response must be a JSON object.")
        return decoded
    finally:
        if resp is not None:
            resp.close()
        conn.close()


def _parse_total_count(raw_total: Any, run_id: int) -> int:
    err_msg = f"Run {run_id} returned invalid total_count: {raw_total!r}."
    if isinstance(raw_total, bool) or not isinstance(raw_total, (int, str)):
        raise RuntimeError(err_msg)
    try:
        total = int(raw_total)
    except ValueError:
        raise RuntimeError(err_msg) from None
    if total < 0:
        raise RuntimeError(err_msg)
    return total


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _fetch_run_jobs(
    host: str,
    base_path: str,
    repo: str,
    run_id: int,
    token: str,
    *,
    run_attempt: int | None = None,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    expected_total = 0
    attempt = _positive_int(run_attempt)
    attempt_path = f"/attempts/{attempt}" if attempt is not None else ""
    for page in range(1, _MAX_JOB_PAGES + 1):
        payload = api_get_json(
            host,
            f"{base_path}{_REPOS_PREFIX}{repo}/actions/runs/{run_id}{attempt_path}/jobs"
            f"?per_page=100&page={page}",
            token=token,
        )
        raw_jobs = payload.get("jobs")
        if not isinstance(raw_jobs, list):
            raise RuntimeError(f"Run {run_id} returned invalid jobs list.")
        collected.extend(raw_jobs)
        total = _parse_total_count(payload.get("total_count"), run_id)
        expected_total = total
        if not raw_jobs or len(collected) >= total:
            break
    if len(collected) < expected_total:
        raise RuntimeError(
            f"Run {run_id} job listing truncated at {len(collected)} of {expected_total}."
        )
    return collected


def _classify_job(
    run: dict[str, Any], job: dict[str, Any]
) -> tuple[dict[str, Any] | None, int, int]:
    conclusion = job.get(_KEY_CONCLUSION)
    if conclusion == _CONCLUSION_SUCCESS:
        if (
            job.get("created_at")
            and job.get(_KEY_STARTED_AT)
            and job.get(_KEY_COMPLETED_AT)
        ):
            return compute_job_metrics(run, job), 0, 0
        return None, 0, 1
    if conclusion in (_CONCLUSION_SKIPPED, _CONCLUSION_NEUTRAL):
        return None, 0, 0
    return None, 1, 0


def _validate_run_meta(meta: dict[str, Any], run_id: int, workflow: str) -> None:
    if meta.get("status") != "completed":
        raise ValueError(f"Run {run_id} is not completed yet.")
    run_path = meta.get("path")
    if not isinstance(run_path, str) or not run_path.startswith(".github/workflows/"):
        raise ValueError(
            f"Run {run_id} path must start with .github/workflows/: {run_path!r}."
        )
    raw_workflow_path = run_path.split("@", 1)[0]
    if raw_workflow_path != f".github/workflows/{workflow}":
        raise ValueError(
            f"Run {run_id} belongs to {raw_workflow_path}, not {workflow}."
        )


def _collect_run_jobs(
    *,
    runs: list[dict[str, Any]],
    host: str,
    base_path: str,
    repo: str,
    token: str,
) -> tuple[list[dict[str, Any]], int, int, int]:
    job_records: list[dict[str, Any]] = []
    failed_runs = 0
    failed_jobs = 0
    incomplete_jobs = 0
    for run in runs:
        if run.get("status") not in (None, "completed"):
            continue
        conclusion = run.get(_KEY_CONCLUSION)
        if conclusion in (_CONCLUSION_SKIPPED, _CONCLUSION_NEUTRAL):
            continue
        if conclusion != _CONCLUSION_SUCCESS:
            failed_runs += 1
            continue
        jobs = _fetch_run_jobs(
            host,
            base_path,
            repo,
            int(run["id"]),
            token,
            run_attempt=_positive_int(run.get("run_attempt")),
        )
        for job in jobs:
            record, failed_inc, incomplete_inc = _classify_job(run, job)
            if record is not None:
                job_records.append(record)
            failed_jobs += failed_inc
            incomplete_jobs += incomplete_inc
    return job_records, failed_runs, failed_jobs, incomplete_jobs


def collect_workflow(
    *,
    repo: str,
    workflow: str,
    branch: str,
    limit: int,
    run_id: int | None,
    host: str,
    base_path: str,
    token: str,
) -> dict[str, Any]:
    validate_repo_slug(repo)
    validate_workflow_name(workflow)
    validate_branch_name(branch)
    if limit < 1 or limit > 50:
        raise ValueError("limit must be between 1 and 50.")
    if run_id is not None and run_id < 1:
        raise ValueError("run_id must be a positive integer.")

    if run_id is not None:
        meta = api_get_json(
            host, f"{base_path}{_REPOS_PREFIX}{repo}/actions/runs/{run_id}", token=token
        )
        _validate_run_meta(meta, run_id, workflow)
        runs = [meta]
        effective_branch = str(meta.get("head_branch") or branch)
    else:
        encoded_branch = quote(branch, safe="")
        listing = api_get_json(
            host,
            f"{base_path}{_REPOS_PREFIX}{repo}/actions/workflows/{workflow}/runs"
            f"?branch={encoded_branch}&status=completed&per_page={limit}",
            token=token,
        )
        raw_runs = listing.get("workflow_runs")
        if not isinstance(raw_runs, list):
            raise RuntimeError("Workflow listing missing workflow_runs list.")
        runs = raw_runs[:limit]
        effective_branch = branch

    job_records, failed_runs, failed_jobs, incomplete_jobs = _collect_run_jobs(
        runs=runs, host=host, base_path=base_path, repo=repo, token=token
    )
    return {
        "repo": repo,
        "workflow": workflow,
        "branch": effective_branch,
        "runs_inspected": len(runs),
        "summary": summarize_runs(
            job_records,
            failed_runs=failed_runs,
            failed_jobs=failed_jobs,
            incomplete_jobs=incomplete_jobs,
        ),
        "jobs": job_records,
    }


def _strip_internal_fields(data: dict[str, Any]) -> dict[str, Any]:
    cleaned_jobs = []
    for job in data.get("jobs") or []:
        item = {k: v for k, v in job.items() if not k.startswith("_")}
        item[_KEY_STEPS] = [
            {k: v for k, v in step.items() if not k.startswith("_")}
            for step in job.get(_KEY_STEPS) or []
        ]
        cleaned_jobs.append(item)
    return {**data, "jobs": cleaned_jobs}


def _finite_float(record: dict[str, Any], key: str) -> float | None:
    raw = record.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or abs(value) > _MAX_TS:
        return None
    return value


def _opt_float(record: dict[str, Any], key: str, fallback: float) -> float:
    value = _finite_float(record, key)
    return fallback if value is None else value


def _safe_int(value: Any, default: int = 1) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _escape_xml_text(value: str) -> str:
    return html.escape(_XML_CTRL_RE.sub("", value), quote=True)


def _record_starts(rec: dict[str, Any]) -> list[float]:
    starts: list[float] = []
    raw_created = _finite_float(rec, _KEY_CREATED_TS)
    raw_started = _finite_float(rec, _KEY_STARTED_TS)
    if raw_created is not None:
        starts.append(raw_created)
    if raw_started is not None:
        starts.append(raw_started)
    if raw_created is None and raw_started is None:
        raw_completed = _finite_float(rec, _KEY_COMPLETED_TS)
        if raw_completed is not None:
            starts.append(raw_completed - max(0.0, _opt_float(rec, _KEY_EXEC_S, 0.0)))
    for step in rec.get(_KEY_STEPS) or []:
        s_ts = _finite_float(step, _KEY_START_TS)
        if s_ts is not None:
            starts.append(s_ts)
    return starts


def _job_span_origin(job_records: list[dict[str, Any]]) -> float:
    starts = [ts for rec in job_records for ts in _record_starts(rec)]
    return min(starts) if starts else 0.0


def _job_times(rec: dict[str, Any], origin: float) -> tuple[float, float, float]:
    raw_created = _finite_float(rec, _KEY_CREATED_TS)
    raw_started = _finite_float(rec, _KEY_STARTED_TS)
    exec_s = max(0.0, _opt_float(rec, _KEY_EXEC_S, 0.0))
    if raw_created is not None:
        created = raw_created
        started = (
            raw_started
            if raw_started is not None
            else created + max(0.0, _opt_float(rec, _KEY_QUEUE_S, 0.0))
        )
    elif raw_started is not None:
        created = raw_started
        started = raw_started
    else:
        raw_completed = _finite_float(rec, _KEY_COMPLETED_TS)
        if raw_completed is not None:
            start = max(origin, raw_completed - exec_s)
            return start, start, max(start, raw_completed)
        return origin, origin, origin + exec_s
    completed = _opt_float(rec, _KEY_COMPLETED_TS, started + exec_s)
    return created, started, max(started, completed)


def export_perfetto_trace(
    job_records: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Build Chrome/Perfetto trace event JSON separating queue, exec, and steps."""
    records = job_records or []
    origin = _job_span_origin(records)
    events: list[dict[str, Any]] = []
    for tid, rec in enumerate(records, start=1):
        pid = _safe_int(rec.get("run_id"), 1)
        job_name = str(rec.get("job", f"job-{tid}"))
        events.append(
            {
                "name": "thread_name",
                "ph": "M",
                "pid": pid,
                "tid": tid,
                "args": {"name": job_name},
            }
        )
        created, started, completed = _job_times(rec, origin)
        if started > created:
            events.append(
                {
                    "name": "queue",
                    "cat": "queue",
                    "ph": "X",
                    "pid": pid,
                    "tid": tid,
                    "ts": max(0, round((created - origin) * 1_000_000)),
                    "dur": round((started - created) * 1_000_000),
                }
            )
        events.append(
            {
                "name": job_name,
                "cat": "exec",
                "ph": "X",
                "pid": pid,
                "tid": tid,
                "ts": max(0, round((started - origin) * 1_000_000)),
                "dur": max(0, round((completed - started) * 1_000_000)),
                "args": {
                    _KEY_RUNNER: rec.get(_KEY_RUNNER, ""),
                    _KEY_BILLED_MIN_NORM: _opt_float(rec, _KEY_BILLED_MIN_NORM, 0),
                },
            }
        )
        cursor = started
        for step in rec.get(_KEY_STEPS) or []:
            s_start = max(origin, _opt_float(step, _KEY_START_TS, cursor))
            s_end = max(
                s_start,
                _opt_float(
                    step,
                    _KEY_END_TS,
                    s_start + max(0.0, _opt_float(step, _KEY_EXEC_S, 0.0)),
                ),
            )
            cursor = max(cursor, s_end)
            events.append(
                {
                    "name": str(step.get("name", "")),
                    "cat": "step",
                    "ph": "X",
                    "pid": pid,
                    "tid": tid,
                    "ts": max(0, round((s_start - origin) * 1_000_000)),
                    "dur": max(0, round((s_end - s_start) * 1_000_000)),
                    "args": {_KEY_CONCLUSION: step.get(_KEY_CONCLUSION, "")},
                }
            )
    return {"displayTimeUnit": "ms", "traceEvents": events}


def _group_jobs_by_run(
    job_records: list[dict[str, Any]],
) -> list[tuple[Any, list[dict[str, Any]]]]:
    groups: dict[Any, list[dict[str, Any]]] = {}
    for rec in job_records:
        key = rec.get("run_id")
        groups.setdefault(key, []).append(rec)
    return list(groups.items())


def _waterfall_svg_rows(job_records: list[dict[str, Any]]) -> tuple[int, str]:
    groups = _group_jobs_by_run(job_records)
    run_data = []
    max_span = 1.0
    for run_id, jobs in groups:
        origin = _job_span_origin(jobs)
        timings = [_job_times(rec, origin) for rec in jobs]
        run_span = max(
            (max(0.0, completed - origin) for _, _, completed in timings),
            default=1.0,
        )
        max_span = max(max_span, run_span)
        run_data.append((run_id, jobs, origin, timings))
    span = max(max_span, 1.0)
    show_headers = len(run_data) > 1
    label_w, bar_w, row_h = 260, 620, 26
    right_edge = label_w + bar_w
    header_rows = len(run_data) if show_headers else 0
    total_h = 36 + (len(job_records) + header_rows) * row_h
    parts = [
        f'<line x1="{label_w}" y1="20" x2="{label_w}" y2="{total_h - 8}" stroke="#d0d7de" />',
        f'<text x="{label_w}" y="14" font-size="11" fill="#57606a">0s</text>',
        f'<text x="{right_edge - 42}" y="14" font-size="11" fill="#57606a">{span:.1f}s</text>',
    ]
    row_idx = 0
    for run_id, jobs, origin, timings in run_data:
        if show_headers:
            run_num = jobs[0].get("run_number")
            header_text = (
                f"Run #{run_num}" if run_num is not None else f"Run {run_id or '?'}"
            )
            y = 28 + row_idx * row_h
            parts.append(
                f'<text x="8" y="{y + 14}" font-size="11" font-weight="600" fill="#57606a">{_escape_xml_text(header_text)}</text>'
            )
            row_idx += 1
        for rec, (created, started, completed) in zip(jobs, timings):
            y = 28 + row_idx * row_h
            qx = min(right_edge, label_w + max(0.0, (created - origin) / span) * bar_w)
            qw = min(right_edge - qx, max(0.0, (started - created) / span) * bar_w)
            ex = min(
                right_edge - 1.0, label_w + max(0.0, (started - origin) / span) * bar_w
            )
            ew = min(
                right_edge - ex,
                max(1.0, max(0.0, completed - started) / span * bar_w),
            )
            job_label = _escape_xml_text(str(rec.get("job", ""))[:36])
            tip = _escape_xml_text(
                f"{rec.get('job', '')}: queue {rec.get(_KEY_QUEUE_S, 0)}s, "
                f"exec {rec.get(_KEY_EXEC_S, 0)}s, billed {rec.get(_KEY_BILLED_MIN_NORM, 0)}m"
            )
            parts.append(
                f'<text x="8" y="{y + 13}" font-size="11" fill="#24292f">{job_label}</text>'
            )
            if qw > 0.5:
                parts.append(
                    f'<rect x="{qx:.1f}" y="{y + 3}" width="{qw:.1f}" height="14" rx="2" fill="#d4a72c"><title>{tip}</title></rect>'
                )
            parts.append(
                f'<rect x="{ex:.1f}" y="{y + 3}" width="{ew:.1f}" height="14" rx="2" fill="#0969da"><title>{tip}</title></rect>'
            )
            row_idx += 1
    return total_h, "\n".join(parts)


def render_waterfall_html(data: dict[str, Any]) -> str:
    """Render a zero-CDN self-contained HTML/SVG CI timing waterfall report."""
    summary = data.get("summary") or {}
    jobs = list(data.get("jobs") or [])
    total_h, body = _waterfall_svg_rows(jobs)
    title = _escape_xml_text(f"{data.get('repo', '')} · {data.get('workflow', '')}")
    meta = _escape_xml_text(
        f"Branch: {data.get('branch', '')} | Runs: {data.get('runs_inspected', 0)} | "
        f"Total job time: {summary.get('total_job_seconds', 0)}s "
        f"({summary.get('total_runner_min', 0)} min)"
    )
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        f"<title>{title}</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;margin:20px;color:#24292f;background:#fff}"
        "h1{font-size:18px;margin:0 0 6px}p{font-size:13px;color:#57606a;margin:0 0 14px}"
        ".legend{font-size:12px;margin-bottom:10px}.sw{display:inline-block;width:10px;height:10px;margin-right:4px;border-radius:2px}"
        "</style></head><body>"
        f"<h1>{title}</h1><p>{meta}</p>"
        '<div class="legend"><span class="sw" style="background:#d4a72c"></span>Queue '
        '<span class="sw" style="background:#0969da;margin-left:12px"></span>Execution</div>'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="{total_h}" '
        f'viewBox="0 0 900 {total_h}" role="img" aria-label="CI timing waterfall">'
        f"{body}</svg></body></html>\n"
    )


def _emit_json(data: dict[str, Any], output: Path | None) -> None:
    encoded = json.dumps(data, indent=2) + "\n"
    if output is not None:
        _emit_text(encoded, output)
    else:
        sys.stdout.write(encoded)


def _emit_text(content: str, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(str(output), flags, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Refusing to write to non-regular file: {output}")
        os.ftruncate(fd, 0)
        handle = os.fdopen(fd, "w", encoding=_UTF8)
    except BaseException:
        os.close(fd)
        raise
    with handle:
        handle.write(content)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect GitHub Actions job telemetry via stdlib HTTPS."
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--perfetto-out", type=Path)
    parser.add_argument("--waterfall-out", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.limit < 1 or args.limit > 50:
        raise SystemExit("limit must be between 1 and 50")
    if args.run_id is not None and args.run_id < 1:
        raise SystemExit("run-id must be a positive integer")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    host, base_path = resolve_api_endpoint(
        os.environ.get("GITHUB_SERVER_URL"),
        os.environ.get("GITHUB_API_URL"),
    )
    data = collect_workflow(
        repo=args.repo,
        workflow=args.workflow,
        branch=args.branch,
        limit=args.limit,
        run_id=args.run_id,
        host=host,
        base_path=base_path,
        token=token,
    )
    targets = [p for p in (args.perfetto_out, args.waterfall_out, args.output) if p]
    seen_targets: set[Path] = set()
    for target in targets:
        if target.is_symlink():
            raise OSError(f"Refusing to write through symlink: {target}")
        resolved = target.resolve()
        if resolved in seen_targets:
            raise SystemExit(f"Output paths must be distinct: {target}")
        seen_targets.add(resolved)
    if args.perfetto_out is not None:
        _emit_json(export_perfetto_trace(data["jobs"]), args.perfetto_out)
    if args.waterfall_out is not None:
        _emit_text(render_waterfall_html(data), args.waterfall_out)
    _emit_json(_strip_internal_fields(data), args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
