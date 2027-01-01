import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from html import escape
from urllib.parse import urlsplit

from .models import (
    InsoResult,
    InsoRunReport,
    InsoStatus,
    RequestExecution,
    RunError,
    RunType,
)


_UTF8 = "utf-8"
_MAX_NAME_BYTES = 160
_MAX_RAW_OUTPUT_BYTES = 8192
_MAX_MESSAGE_BYTES = 2048
_MAX_MARKDOWN_BYTES = 60000
_DETAILS_CLOSE = "\n</details>\n\n"
_LINE_BREAK = "<br /> "
_TESTCASE_PREFIX = "  <testcase "
_OVERVIEW_HEADER = "| Request | Passed | Failed | Skipped | Response |\n| --- | ---: | ---: | ---: | --- |\n"
_FAILURE_HEADER = (
    "### Failed assertions\n\n| Request | Assertion | Failure |\n| --- | --- | --- |\n"
)
_OMITTED_PREVIEW = "Failure reason omitted"
_OMITTED_PREVIEW_BYTES = len((_OMITTED_PREVIEW + " |\n").encode(_UTF8))
_STATUS_LABELS = {
    InsoStatus.PASS: "passed",
    InsoStatus.FAIL: "failed",
    InsoStatus.SKIP: "skipped",
}
_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\uD800-\uDFFF\uFFFE\uFFFF]")
_BACKTICK_RUN_RE = re.compile(r"`+")
_WORKFLOW_BAD_RE = re.compile(r"[<>\\\x00-\x1f\x7f\uD800-\uDFFF]")
_DISPLAY_PREFIX_RE = re.compile(r"^error:\s+(?:(?:Assertion)?Error:\s+)?")
_DISPLAY_ACTUAL_RE = re.compile(
    r" \| ACTUAL: ([^\r\n|]{0,512}) \| EXPECTED: ([^\r\n|]{0,512})$"
)
_TABLE_CODE_RE = re.compile(r"[\\`*_\[\]!~|@#]")
_TABLE_TEXT_RE = re.compile(r"[\\`*_\[\]!~|@#.:]")
_XML_TEXT_TRANS = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;"})
_XML_ATTR_TRANS = str.maketrans(
    {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "\r": "&#13;",
        "\n": "&#10;",
        "\t": "&#09;",
    }
)


def _utf8_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode(_UTF8))


def _html_entity(match: re.Match[str]) -> str:
    return f"&#{ord(match[0])};"


def _xml_escape_text(text: str) -> str:
    return (
        text.translate(_XML_TEXT_TRANS)
        if ("&" in text or "<" in text or ">" in text)
        else text
    )


def _xml_escape_attr(text: str) -> str:
    if (
        "&" in text
        or "<" in text
        or ">" in text
        or '"' in text
        or "\r" in text
        or "\n" in text
        or "\t" in text
    ):
        return text.translate(_XML_ATTR_TRANS)
    return text


def _xml_text(value: str) -> str:
    # XML 1.0 forbids some characters that are valid in Python strings.
    return _XML_INVALID_RE.sub("\ufffd", value)


def _bounded_text(value: str, budget: int) -> str:
    text = _xml_text(value)
    if text.isascii() and len(text) <= budget:
        return text
    encoded = text.encode(_UTF8)
    if len(encoded) > budget:
        marker = " ... (truncated)"
        if budget < len(marker):
            return marker[: max(0, budget)]
        return encoded[: budget - len(marker)].decode(_UTF8, errors="ignore") + marker
    return text


def _bounded_name(value: str) -> str:
    return _bounded_text(" ".join(value.split()), _MAX_NAME_BYTES)


def _formatted_message(result: InsoResult, *, native: bool) -> str:
    raw = result.message or ""
    return _display_message(raw) if native else raw


def _headers_text(headers: Mapping[str, str]) -> str:
    return "\n".join(f"{k}: {v}" for k, v in headers.items())


def _inline_code(value: str) -> str:
    text = _bounded_name(value)
    if "`" not in text:
        return f"` {text} `"
    # GFM limits delimiter runs; the shortest unused run stays small for bounded names.
    used_lengths = {len(match[0]) for match in _BACKTICK_RUN_RE.finditer(text)}
    length = 1
    while length in used_lengths:
        length += 1
    delimiter = "`" * length
    return f"{delimiter} {text} {delimiter}"


def _workflow_link(workflow_url: str | None) -> str:
    fallback = "workflow run"
    if (
        not workflow_url
        or _WORKFLOW_BAD_RE.search(workflow_url)
        or _utf8_len(workflow_url) > 2048
        or any(char.isspace() for char in workflow_url)
    ):
        return fallback
    try:
        url = urlsplit(workflow_url)
        if url.scheme in {"http", "https"} and url.hostname:
            return f"[workflow run](<{workflow_url}>)"
    except ValueError:
        return fallback
    return fallback


def _display_message(value: str) -> str:
    text = (
        _DISPLAY_PREFIX_RE.sub("", value, count=1)
        if value.startswith("error:")
        else value
    )
    trailer = "| ACTUAL: undefined | EXPECTED: undefined"
    if text.endswith(trailer):
        text = text[: -len(trailer)].rstrip()
    if "\n" in text and " | ACTUAL: " in text:
        text = _DISPLAY_ACTUAL_RE.sub(
            r"\nActual: \1\nExpected: \2",
            text,
        )
    return text


def _literal_block(value: str, max_bytes: int | None = None) -> str:
    text = _bounded_text(value, _MAX_MESSAGE_BYTES)
    opening, closing = "<pre><code>", "</code></pre>\n\n"
    block = opening + escape(text, quote=False) + closing
    if max_bytes is None or _utf8_len(block) <= max_bytes:
        return block
    marker = " ... (truncated)"
    available = max_bytes - _utf8_len(opening + closing + marker)
    if available < 1:
        return ""
    pieces = []
    for char in text:
        escaped = escape(char, quote=False)
        size = _utf8_len(escaped)
        if size > available:
            break
        pieces.append(escaped)
        available -= size
    return opening + "".join(pieces) + marker + closing


def _duration(value: float) -> str:
    return "<1 ms" if 0 < value < 0.001 else f"{value:.3f} s"


def _result_block(result: InsoResult) -> str:
    icon = {InsoStatus.PASS: "✅", InsoStatus.FAIL: "❌", InsoStatus.SKIP: "⏭️"}[
        result.status
    ]
    timing = (
        f" ({escape(_duration(result.duration_seconds))})"
        if result.duration_seconds is not None
        else ""
    )
    return f"- {icon} **{_inline_code(result.description)}**{timing}\n"


@dataclass(slots=True)
class _Assertion:
    result: InsoResult
    description: str
    reason: str
    description_bytes: int = 0
    preview: str = ""
    preview_bytes: int = 0
    preview_shown: bool = False
    shown: bool = False
    reason_shown: bool = False


@dataclass(slots=True)
class _RequestGroup:
    execution: RequestExecution | None
    assertions: list[_Assertion]
    label: str
    row: str
    headers: str
    counts: dict[InsoStatus, int]
    label_bytes: int = 0
    row_bytes: int = 0
    row_shown: bool = False
    headers_shown: bool = False
    selected_counts: dict[InsoStatus, int] = field(default_factory=dict)

    def selected(self, status: InsoStatus) -> list[_Assertion]:
        return [a for a in self.assertions if a.result.status == status and a.shown]

    def omissions(self, statuses: tuple[InsoStatus, ...]) -> str:
        parts = []
        for status in statuses:
            missing = sum(
                a.result.status == status and not a.shown for a in self.assertions
            )
            if missing:
                parts.append(
                    f"{missing} {_STATUS_LABELS[status]} {_plural(missing, 'assertion')} omitted"
                )
        reasons = sum(
            a.result.status in statuses
            and a.shown
            and bool(a.reason)
            and not a.reason_shown
            for a in self.assertions
        )
        if reasons:
            parts.append(f"{reasons} assertion {_plural(reasons, 'reason')} omitted")
        return "; ".join(parts)


def _plural(count: int, singular: str) -> str:
    return singular if count == 1 else singular + "s"


def _table_code(value: str) -> str:
    text = escape(_bounded_name(value), quote=False)
    text = _TABLE_CODE_RE.sub(_html_entity, text)
    return f"<code>{text}</code>"


def _table_text(value: str) -> str:
    text = escape(_bounded_name(value), quote=False)
    return _TABLE_TEXT_RE.sub(_html_entity, text)


def _failure_preview(result: InsoResult, *, native: bool) -> str:
    message = _formatted_message(result, native=native)
    lines = message.splitlines()
    preview = lines[0] if lines else "No failure reason provided"
    return _table_text(preview)


def _disclosure(label: str, body: str) -> str:
    return f"<details><summary>{label}</summary>\n\n{body}" + _DETAILS_CLOSE


def _result_groups(
    report: InsoRunReport,
) -> list[tuple[RequestExecution | None, list[InsoResult]]]:
    grouped: list[list[InsoResult]] = [[] for _ in report.executions]
    first_index: dict[int, int] = {}
    for index, execution in enumerate(report.executions):
        first_index.setdefault(execution.id, index)
    unattributed = []
    for result in report.results:
        target = (
            first_index.get(result.execution_id)
            if result.execution_id is not None
            else None
        )
        if target is None:
            unattributed.append(result)
        else:
            grouped[target].append(result)
    groups: list[tuple[RequestExecution | None, list[InsoResult]]] = list(
        zip(report.executions, grouped, strict=True)
    )
    if unattributed:
        groups.append((None, unattributed))
    return sorted(
        groups, key=lambda group: not any(r.status == InsoStatus.FAIL for r in group[1])
    )


def _request_counts(results: list[InsoResult]) -> str:
    return " | ".join(
        str(sum(r.status == status for r in results))
        for status in (InsoStatus.PASS, InsoStatus.FAIL, InsoStatus.SKIP)
    )


def _request_response(execution: RequestExecution) -> str:
    response = []
    if execution.status_code is not None:
        status = " " + _bounded_name(execution.status) if execution.status else ""
        response.append(_table_code(f"HTTP {execution.status_code}{status}"))
    elif execution.status:
        response.append(_table_code(execution.status))
    else:
        response.append("Unknown")
    if execution.duration_seconds is not None:
        response.append(escape(_duration(execution.duration_seconds)))
    return _LINE_BREAK.join(response)


def _request_identity(
    execution: RequestExecution, *, repeated: bool
) -> tuple[str, str]:
    context = []
    if repeated:
        context.append(f"Execution {execution.id}")
    if execution.iteration is not None:
        context.append(f"Iteration {execution.iteration + 1}")
    label = f"\n**{_inline_code(execution.name)}**\n\n"
    name = _table_code(execution.name)
    if context:
        label += "\n".join(context) + "\n\n"
        name += _LINE_BREAK + _LINE_BREAK.join(context)
    return name, label


def _make_assertion(result: InsoResult, name: str, *, native: bool) -> _Assertion:
    reason = (
        _literal_block(_formatted_message(result, native=native))
        if result.message
        else ""
    )
    is_fail = result.status == InsoStatus.FAIL
    description = (
        f"| {name} | {_table_text(result.description)} | "
        if is_fail
        else _result_block(result)
    )
    preview = _failure_preview(result, native=native) if is_fail else ""
    return _Assertion(
        result,
        description,
        reason,
        description_bytes=_utf8_len(description),
        preview=preview,
        preview_bytes=_utf8_len(preview) if preview else 0,
    )


def _make_group(
    execution: RequestExecution | None,
    results: list[InsoResult],
    *,
    native: bool,
    repeated: bool,
) -> _RequestGroup:
    label = "\n**Assertions without request details**\n\n"
    name = "Request details unavailable"
    row = headers = ""
    if execution is not None:
        name, label = _request_identity(execution, repeated=repeated)
        row = f"| {name} | {_request_counts(results)} | {_request_response(execution)} |\n"
        if execution.headers:
            headers = _literal_block(_headers_text(execution.headers))
    assertions = [_make_assertion(result, name, native=native) for result in results]
    return _RequestGroup(
        execution,
        assertions,
        label,
        row,
        headers,
        Counter(r.status for r in results),
        label_bytes=_utf8_len(label),
        row_bytes=_utf8_len(row) if row else 0,
    )


@dataclass(frozen=True, slots=True)
class _RenderedMarkdown:
    text: str
    truncated: bool


class _MarkdownReport:
    def __init__(self, report: InsoRunReport, prefix: str, footer: str, raw: str):
        self.report, self.prefix, self.footer, self.raw = report, prefix, footer, raw
        repeated = {
            name
            for name, count in Counter(
                execution.name for execution in report.executions
            ).items()
            if count > 1
        }
        self.groups = [
            _make_group(
                execution,
                results,
                native=report.source == "native",
                repeated=bool(execution and execution.name in repeated),
            )
            for execution, results in _result_groups(report)
        ]
        self.raw_shown = False
        self.started: set[InsoStatus] = set()
        self.counts = {
            status: sum(group.counts.get(status, 0) for group in self.groups)
            for status in InsoStatus
        }

    def _set_complete(self, complete: bool) -> None:
        self.raw_shown = complete and bool(self.raw)
        self.started = set(self.counts) if complete else set()
        for group in self.groups:
            group.row_shown = complete and bool(group.row)
            group.headers_shown = complete and bool(group.headers)
            group.selected_counts = dict(group.counts) if complete else {}
            for assertion in group.assertions:
                assertion.shown = complete
                assertion.preview_shown = complete and bool(assertion.preview)
                assertion.reason_shown = complete and bool(assertion.reason)

    def _assertion_section(self, status: InsoStatus) -> str:
        if status == InsoStatus.FAIL:
            return self._failed_assertions()
        blocks = []
        for group in self.groups:
            selected = group.selected(status)
            if not selected:
                continue
            blocks.append(group.label)
            for assertion in selected:
                blocks.append(assertion.description)
                if assertion.reason_shown:
                    blocks.extend(("\n", assertion.reason))
            omission = group.omissions((status,))
            if omission:
                blocks.append(
                    f"\n{omission} in this request. Use JSON or JUnit for complete evidence.\n\n"
                )
        if not blocks:
            return ""
        body = "".join(blocks)
        count = self.counts[status]
        return _disclosure(
            f"{_STATUS_LABELS[status].title()} {_plural(count, 'assertion')} ({count})",
            body,
        )

    def _failed_assertions(self) -> str:
        rows: list[str] = []
        notices = []
        for group in self.groups:
            selected = group.selected(InsoStatus.FAIL)
            if not selected:
                continue
            rows.extend(
                assertion.description
                + (assertion.preview if assertion.preview_shown else _OMITTED_PREVIEW)
                + " |\n"
                for assertion in selected
            )
            omission = group.omissions((InsoStatus.FAIL,))
            if omission:
                notices.append(
                    group.label
                    + f"\n{omission} in this request. Use JSON or JUnit for complete evidence.\n\n"
                )
        if not rows:
            return ""
        return _FAILURE_HEADER + "".join(rows) + "\n" + "".join(notices)

    def _failure_output(self) -> str:
        body = "".join(
            group.label
            + f"**{_inline_code(assertion.result.description)}**\n\n"
            + assertion.reason
            for group in self.groups
            for assertion in group.selected(InsoStatus.FAIL)
            if assertion.reason_shown
        )
        return _disclosure("Failure output", body) if body else ""

    def _overview(self) -> str:
        if not self.report.executions:
            return ""
        rows = [group.row for group in self.groups if group.row_shown]
        if not rows:
            return ""
        table = _OVERVIEW_HEADER + "".join(rows) + "\n"
        total = len(self.report.executions)
        if total > 10:
            return _disclosure(f"View requests ({total})", table)
        return "### Requests\n\n" + table

    def _headers(self) -> str:
        body = "".join(
            group.label + group.headers for group in self.groups if group.headers_shown
        )
        return _disclosure("Captured response headers", body) if body else ""

    def _omissions(self) -> str:
        missing = []
        for status in (InsoStatus.FAIL, InsoStatus.SKIP, InsoStatus.PASS):
            count = sum(
                a.result.status == status and not a.shown
                for group in self.groups
                for a in group.assertions
            )
            if count:
                missing.append(
                    f"{count} {_STATUS_LABELS[status]} {_plural(count, 'assertion')}"
                )
        groups = sum(bool(group.row) and not group.row_shown for group in self.groups)
        if groups:
            missing.append(f"{groups} request {_plural(groups, 'group')}")
        headers = sum(
            bool(group.headers) and not group.headers_shown for group in self.groups
        )
        if headers:
            missing.append(f"{headers} response header {_plural(headers, 'group')}")
        if self.raw and not self.raw_shown:
            missing.append("raw diagnostics")
        if not missing:
            return ""
        return (
            "**Details omitted:**\n\n"
            + "".join(f"- {part} omitted.\n" for part in missing)
            + "\nUse JSON or JUnit for complete assertion evidence.\n\n"
        )

    def render(self) -> str:
        return (
            self.prefix
            + self._overview()
            + self._assertion_section(InsoStatus.FAIL)
            + self._failure_output()
            + self._assertion_section(InsoStatus.SKIP)
            + self._assertion_section(InsoStatus.PASS)
            + self._headers()
            + self._omissions()
            + self.footer
            + (self.raw if self.raw_shown else "")
        )

    def _description_cost(self, group: _RequestGroup, assertion: _Assertion) -> int:
        status = assertion.result.status
        cost = assertion.description_bytes
        if status == InsoStatus.FAIL:
            cost += _OMITTED_PREVIEW_BYTES
        if not group.selected_counts.get(status):
            # Reserve the largest local omission notice before adding this group.
            count = group.counts[status]
            reserve = f"\n{count} {_STATUS_LABELS[status]} assertions omitted; {count} assertion reasons omitted in this request. Use JSON or JUnit for complete evidence.\n\n"
            cost += group.label_bytes + _utf8_len(reserve)
        if status not in self.started:
            count = self.counts[status]
            frame = (
                _FAILURE_HEADER + "\n"
                if status == InsoStatus.FAIL
                else _disclosure(
                    f"{_STATUS_LABELS[status].title()} {_plural(count, 'assertion')} ({count})",
                    "",
                )
            )
            cost += _utf8_len(frame)
        return cost

    def _select_descriptions(self, status: InsoStatus, remaining: int) -> int:
        for group in self.groups:
            for assertion in group.assertions:
                if assertion.result.status != status:
                    continue
                cost = self._description_cost(group, assertion)
                if cost <= remaining:
                    assertion.shown = True
                    group.selected_counts[status] = (
                        group.selected_counts.get(status, 0) + 1
                    )
                    self.started.add(status)
                    remaining -= cost
        return remaining

    def _select_previews(self, remaining: int) -> int:
        for group in self.groups:
            for assertion in group.selected(InsoStatus.FAIL):
                cost = assertion.preview_bytes - len(_OMITTED_PREVIEW)
                if cost <= remaining:
                    assertion.preview_shown = True
                    remaining -= cost
        return remaining

    @staticmethod
    def _reason_frame(
        group: _RequestGroup, assertion: _Assertion, *, first: bool
    ) -> str:
        if assertion.result.status != InsoStatus.FAIL:
            return "\n"
        frame = group.label + f"**{_inline_code(assertion.result.description)}**\n\n"
        if first:
            frame += _disclosure("Failure output", "")
        return frame

    def _select_reasons(self, status: InsoStatus, remaining: int) -> int:
        first = True
        for group in self.groups:
            for assertion in group.selected(status):
                if not assertion.reason:
                    continue
                frame = self._reason_frame(group, assertion, first=first)
                frame_bytes = _utf8_len(frame)
                block = _literal_block(
                    _formatted_message(
                        assertion.result, native=self.report.source == "native"
                    ),
                    max_bytes=remaining - frame_bytes,
                )
                if block:
                    assertion.reason = block
                    assertion.reason_shown = True
                    remaining -= frame_bytes + _utf8_len(block)
                    first = False
        return remaining

    def _select_overview(self, remaining: int) -> int:
        total = len(self.report.executions)
        frame = _OVERVIEW_HEADER + "\n"
        frame = (
            _disclosure(f"View requests ({total})", frame)
            if total > 10
            else "### Requests\n\n" + frame
        )
        frame_bytes = _utf8_len(frame)
        first = True
        for group in self.groups:
            if not group.row:
                continue
            cost = group.row_bytes + (frame_bytes if first else 0)
            if cost <= remaining:
                group.row_shown = True
                remaining -= cost
                first = False
        return remaining

    def _select_headers(self, remaining: int) -> int:
        first = True
        for group in self.groups:
            if not group.headers:
                continue
            frame = _disclosure("Captured response headers", "") if first else ""
            frame_bytes = _utf8_len(frame) + group.label_bytes
            available = remaining - frame_bytes
            block = (
                _literal_block(
                    _headers_text(group.execution.headers),
                    max_bytes=available,
                )
                if group.execution
                else ""
            )
            if block:
                group.headers = block
                group.headers_shown = True
                remaining -= frame_bytes + _utf8_len(block)
                first = False
        return remaining

    def bounded_with_status(self, budget: int) -> _RenderedMarkdown:
        self._set_complete(True)
        complete = self.render()
        if _utf8_len(complete) <= budget:
            return _RenderedMarkdown(complete, truncated=False)
        self._set_complete(False)
        remaining = budget - _utf8_len(self.render())
        if remaining < 0:
            status, _ = _report_status(self.report)
            return _RenderedMarkdown(
                _bounded_text(
                    f"Insomnia {status}: {self.report.total_tests} assertions, {self.report.failed_count} failed. Details omitted; use JSON or JUnit output.",
                    budget,
                ),
                truncated=True,
            )
        remaining = self._select_descriptions(InsoStatus.FAIL, remaining)
        remaining = self._select_overview(remaining)
        remaining = self._select_previews(remaining)
        remaining = self._select_reasons(InsoStatus.FAIL, remaining)
        for status in (InsoStatus.SKIP, InsoStatus.PASS):
            remaining = self._select_descriptions(status, remaining)
            remaining = self._select_reasons(status, remaining)
        remaining = self._select_headers(remaining)
        self.raw_shown = bool(self.raw) and _utf8_len(self.raw) <= remaining
        return _RenderedMarkdown(self.render(), truncated=True)


def _junit_time(value: float | Decimal) -> str:
    if type(value) is float:
        text = str(value)
        if (
            "e" not in text
            and "E" not in text
            and text.endswith(("1", "2", "3", "4", "5", "6", "7", "8", "9"))
        ):
            return text
    return format(Decimal(str(value)).normalize(), "f")


def _report_status(report: InsoRunReport) -> tuple[str, str]:
    if report.run_error or report.failed_count:
        return "Failed", "❌"
    if not report.complete:
        return "Incomplete", "⏭️"
    if not report.total_tests:
        return "No Assertions Executed", "⏭️"
    if report.skipped_count == report.total_tests:
        return "Skipped", "⏭️"
    return "Passed", "✅"


def _junit_summary(message: str) -> str:
    return _bounded_text(message.splitlines()[0] if message.splitlines() else "", 512)


def _junit_result_xml(parts: list[str], classname: str, result: InsoResult) -> None:
    description = _xml_text(result.description)
    attrs = (
        f'classname="{_xml_escape_attr(classname)}" '
        f'name="{_xml_escape_attr(description)}"'
    )
    if result.duration_seconds is not None:
        attrs += f' time="{_xml_escape_attr(_junit_time(result.duration_seconds))}"'
    message = _xml_text(result.message) if result.message else None
    if result.status == InsoStatus.FAIL:
        summary = _xml_escape_attr(_junit_summary(message or description))
        body = _xml_escape_text(message or "Inso reported this test as failed.")
        parts.append(
            f'{_TESTCASE_PREFIX}{attrs}>\n    <failure message="{summary}">{body}</failure>\n  </testcase>\n'
        )
    elif result.status == InsoStatus.SKIP:
        msg_attr = (
            f' message="{_xml_escape_attr(_junit_summary(message))}"' if message else ""
        )
        if message is not None:
            parts.append(
                f"{_TESTCASE_PREFIX}{attrs}>\n    <skipped{msg_attr}>{_xml_escape_text(message)}</skipped>\n  </testcase>\n"
            )
        else:
            parts.append(
                f"{_TESTCASE_PREFIX}{attrs}>\n    <skipped{msg_attr} />\n  </testcase>\n"
            )
    else:
        parts.append(f"{_TESTCASE_PREFIX}{attrs} />\n")


def _junit_context(classname: str, execution: RequestExecution | None) -> str:
    if execution is None:
        return classname
    context = f"{classname} / {execution.name} / Execution {execution.id}"
    if execution.iteration is not None:
        context += f" / Iteration {execution.iteration + 1}"
    return _xml_text(context)


def _junit_error_xml(escaped_classname: str, run_error: RunError) -> str:
    message = _xml_text(run_error.message)
    error_attrs = (
        f'type="{_xml_escape_attr(run_error.kind)}" '
        f'message="{_xml_escape_attr(_junit_summary(message))}"'
    )
    error_xml = (
        f"    <error {error_attrs}>{_xml_escape_text(message)}</error>\n"
        if message
        else f"    <error {error_attrs} />\n"
    )
    return (
        f'{_TESTCASE_PREFIX}classname="{escaped_classname}" name="Inso run error">\n'
        + error_xml
        + "  </testcase>\n"
    )


class Reporter:
    @staticmethod
    def _run_label(report: InsoRunReport) -> str:
        return "Collection" if report.run_type == RunType.COLLECTION else "Test Suite"

    def _markdown_summary(self, report: InsoRunReport) -> str:
        status, icon = _report_status(report)
        lines = ["## Insomnia Run", ""]
        if report.target_name:
            lines.extend((f"**{_inline_code(report.target_name)}**", ""))
        requests = (
            str(report.request_count) if report.request_count is not None else "Unknown"
        )
        lines.extend(
            (
                f"{icon} **Result: {status}**",
                "",
                "| Requests | Assertions | Passed | Failed | Skipped |",
                "| ---: | ---: | ---: | ---: | ---: |",
                f"| {requests} | {report.total_tests} | {report.passed_count} | {report.failed_count} | {report.skipped_count} |",
                "",
            )
        )
        if report.request_count is None and report.run_type == RunType.COLLECTION:
            lines.extend(
                (
                    "Request details unavailable; recovered TAP may omit request details and assertion reasons.",
                    "",
                )
            )
        if not report.complete:
            lines.extend(("**Evidence:** Incomplete; completed results only.", ""))
        if not report.total_tests:
            lines.extend(("No assertions executed.", ""))
        error = report.evidence_error
        if error:
            lines.extend(
                ("### Run Error", "", error.kind, "", _literal_block(error.message))
            )
        return "\n".join(lines) + "\n"

    def _render_markdown(
        self,
        report: InsoRunReport,
        workflow_url: str | None = None,
        include_raw_output: bool = False,
        *,
        max_bytes: int = _MAX_MARKDOWN_BYTES,
    ) -> _RenderedMarkdown:
        prefix = self._markdown_summary(report)
        link = _workflow_link(workflow_url)
        footer = (
            f"See the {link} for execution details and available report artifacts.\n\n"
            if link != "workflow run"
            else "Use JSON or JUnit output for complete assertion evidence.\n\n"
        )
        raw = ""
        if include_raw_output and report.raw_output and report.raw_output.strip():
            encoded = _xml_text(report.raw_output.strip()).encode(_UTF8)
            text = encoded[:_MAX_RAW_OUTPUT_BYTES].decode(_UTF8, errors="ignore")
            body = f"<pre><code>{escape(text, quote=False)}</code></pre>\n\n"
            if len(encoded) > _MAX_RAW_OUTPUT_BYTES:
                body += f"Raw output truncated at {_MAX_RAW_OUTPUT_BYTES} bytes.\n\n"
            raw = _disclosure("View raw output", body)
        return _MarkdownReport(report, prefix, footer, raw).bounded_with_status(
            max_bytes
        )

    def generate_markdown(
        self,
        report: InsoRunReport,
        workflow_url: str | None = None,
        include_raw_output: bool = False,
        *,
        max_bytes: int = _MAX_MARKDOWN_BYTES,
    ) -> str:
        return self._render_markdown(
            report,
            workflow_url=workflow_url,
            include_raw_output=include_raw_output,
            max_bytes=max_bytes,
        ).text

    def generate_junit(self, report: InsoRunReport) -> str:
        run_label = self._run_label(report)
        suite_name = f"Insomnia {run_label}"
        classname = _xml_text(report.target_name or suite_name)
        escaped_classname = _xml_escape_attr(classname)
        run_error = report.evidence_error
        suite_attrs = (
            f'name="{_xml_escape_attr(suite_name)}" '
            f'tests="{report.total_tests + int(run_error is not None)}" '
            f'failures="{report.failed_count}" '
            f'errors="{int(run_error is not None)}" '
            f'skipped="{report.skipped_count}"'
        )
        suite_time = self._suite_duration(report)
        if suite_time is not None:
            suite_attrs += f' time="{_xml_escape_attr(suite_time)}"'

        parts: list[str] = []
        executions: dict[int, RequestExecution] = {}
        for item in report.executions:
            executions.setdefault(item.id, item)
        for result in report.results:
            execution = (
                executions.get(result.execution_id)
                if result.execution_id is not None
                else None
            )
            _junit_result_xml(parts, _junit_context(classname, execution), result)

        if run_error:
            parts.append(_junit_error_xml(escaped_classname, run_error))

        if not parts:
            return (
                f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite {suite_attrs} />\n'
            )
        return (
            f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite {suite_attrs}>\n'
            + "".join(parts)
            + "</testsuite>\n"
        )

    def generate_ctrf(
        self,
        report: InsoRunReport,
        *,
        start_time_ms: int | None = None,
        stop_time_ms: int | None = None,
    ) -> str:
        import time

        executions: dict[int, RequestExecution] = {}
        for item in report.executions:
            executions.setdefault(item.id, item)
        tests = [
            _ctrf_test_entry(result, executions, report.target_name)
            for result in report.results
        ]
        run_error = report.evidence_error
        if run_error is not None:
            tests.append(
                {
                    "name": f"Insomnia {self._run_label(report)} execution error",
                    "status": "other",
                    "duration": 0,
                    "message": run_error.message,
                }
            )
        suite_time = self._suite_duration(report)
        total_ms = _duration_ms(Decimal(suite_time)) if suite_time is not None else 0
        stop_ms = (
            stop_time_ms if stop_time_ms is not None else time.time_ns() // 1_000_000
        )
        start_ms = (
            start_time_ms if start_time_ms is not None else max(0, stop_ms - total_ms)
        )
        if stop_ms < start_ms:
            stop_ms = start_ms
        payload = {
            "results": {
                "tool": {"name": "insomnia-run"},
                "summary": {
                    "tests": len(tests),
                    "passed": report.passed_count,
                    "failed": report.failed_count,
                    "pending": 0,
                    "skipped": report.skipped_count,
                    "other": int(run_error is not None),
                    "start": start_ms,
                    "stop": stop_ms,
                },
                "tests": tests,
            }
        }
        return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    @staticmethod
    def _suite_duration(report: InsoRunReport) -> str | None:
        if report.duration_seconds is not None:
            return _junit_time(report.duration_seconds)
        if report.results and all(
            result.duration_seconds is not None for result in report.results
        ):
            duration = sum(
                (
                    Decimal(str(result.duration_seconds or 0))
                    for result in report.results
                ),
                start=Decimal(0),
            )
            return _junit_time(duration)
        return None


def _duration_ms(value: float | Decimal | None) -> int:
    if value is None:
        return 0
    return max(0, round(float(value) * 1000))


def _ctrf_test_entry(
    result: InsoResult,
    executions: Mapping[int, RequestExecution],
    fallback_suite: str | None,
) -> dict[str, object]:
    execution = (
        executions.get(result.execution_id) if result.execution_id is not None else None
    )
    suite = execution.name if execution and execution.name else fallback_suite
    entry: dict[str, object] = {
        "name": result.description,
        "status": _STATUS_LABELS[result.status],
        "duration": _duration_ms(result.duration_seconds),
    }
    if suite:
        entry["suite"] = suite
    if result.message:
        entry["message"] = result.message
    return entry


_DEFAULT_GENERATE_MARKDOWN = Reporter.generate_markdown
