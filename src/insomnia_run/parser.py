import re
from dataclasses import dataclass, field

from .models import InsoResult, InsoRunReport, InsoStatus, RunError


_VERSION_RE = re.compile(r"^TAP version (\d+)$", re.ASCII)
_PLAN_RE = re.compile(r"^(\d+)\.\.(\d+)(?:\s+#.*)?$", re.ASCII)
_TEST_LINE_PREFIX_RE = re.compile(r"^(ok|not ok)\s+(\d+)", re.ASCII)
_SKIP_DIRECTIVE_RE = re.compile(r"#\s*SKIP(?:\s|$)", re.IGNORECASE)
_BAILOUT_RE = re.compile(r"^Bail out!", re.IGNORECASE)
_DIAG_START_RE = re.compile(r"([ \t]+)---")
_MAX_TAP_INT_DIGITS = 18


def _parse_tap_int(text: str) -> int | None:
    stripped = text.lstrip("0") or "0"
    if len(stripped) > _MAX_TAP_INT_DIGITS:
        return None
    return int(stripped)


def _parse_test_line(line: str) -> tuple[str, int | None, str] | None:
    match = _TEST_LINE_PREFIX_RE.match(line)
    if match is None:
        return None
    rest = line[match.end() :]
    if not rest:
        description = ""
    elif rest[0].isspace():
        stripped = rest.lstrip()
        if stripped.startswith("-") and len(stripped) > 1 and stripped[1].isspace():
            description = stripped[1:].lstrip()
        else:
            description = stripped
    else:
        return None
    return match.group(1), _parse_tap_int(match.group(2)), description


@dataclass(slots=True)
class _TapState:
    report: InsoRunReport = field(default_factory=lambda: InsoRunReport(plan_end=0))
    planned_tests: int = 0
    block_plan: int | None = None
    block_count: int = 0
    block_active: bool = False
    saw_plan: bool = False
    invalid_tap: bool = False

    def finish_block(self) -> None:
        if self.block_active and (
            self.block_plan is None or self.block_count != self.block_plan
        ):
            self.invalid_tap = True
        self.block_plan = None
        self.block_count = 0
        self.block_active = False

    def start_version(self, version: int) -> None:
        self.finish_block()
        self.block_active = True
        self.report.tap_version = version

    def add_plan(self, start: int, end: int) -> None:
        if self.block_plan is not None:
            self.finish_block()
        if start != 1:
            self.invalid_tap = True
        self.block_plan = max(0, end - start + 1)
        self.planned_tests += self.block_plan
        self.block_active = self.saw_plan = True
        # Legacy test suites put the plan after their assertion lines.
        if self.block_count:
            self.finish_block()

    def add_result(self, source_id: int | None, result: InsoResult) -> None:
        self.block_active = True
        self.block_count += 1
        if source_id is None or source_id != self.block_count:
            self.invalid_tap = True
        self.report.results.append(result)

    def finish(self, *, require_tap: bool, bailed_out: bool) -> InsoRunReport:
        self.finish_block()
        if bailed_out or self.invalid_tap or (require_tap and not self.saw_plan):
            self.report.complete = False
            self.report.run_error = RunError(
                kind="protocol",
                message=(
                    "Inso CLI Error: TAP bailout."
                    if bailed_out
                    else "Inso CLI Error: Missing or incomplete TAP output."
                ),
            )
        self.report.plan_end = max(self.planned_tests, len(self.report.results))
        return self.report


@dataclass(slots=True)
class _TapDiagnostics:
    previous: InsoResult | None = None
    lines: list[str] | None = None
    indent: str = ""

    def flush(self, *, strip_trailing_empty: bool = False) -> None:
        if self.previous is not None and self.lines is not None:
            if strip_trailing_empty:
                while self.lines and not self.lines[-1].strip(" \t"):
                    self.lines.pop()
            self.previous.message = "\n".join(self.lines)
        self.lines = None
        self.previous = None

    def consume(self, raw_line: str) -> bool:
        trimmed = raw_line.rstrip(" \t")
        if self.lines is not None:
            if trimmed == self.indent + "...":
                self.flush(strip_trailing_empty=False)
                return True
            if raw_line.startswith(self.indent):
                self.lines.append(raw_line[len(self.indent) :])
                return True
            if not trimmed:
                self.lines.append("")
                return True
            self.flush(strip_trailing_empty=True)
        if (
            self.previous is not None
            and self.previous.status == InsoStatus.FAIL
            and trimmed.endswith("---")
        ):
            start = _DIAG_START_RE.fullmatch(trimmed)
            if start is not None:
                self.indent, self.lines = start[1], []
                return True
        self.previous = None
        return False


class TapParser:
    VERSION = _VERSION_RE.pattern
    PLAN = _PLAN_RE.pattern
    TEST_LINE = _TEST_LINE_PREFIX_RE.pattern
    SKIP_DIRECTIVE = _SKIP_DIRECTIVE_RE.pattern
    BAILOUT = _BAILOUT_RE.pattern

    def _result(self, directive: str, description: str, result_id: int) -> InsoResult:
        if directive == "ok":
            if "#" in description and _SKIP_DIRECTIVE_RE.search(description):
                status = InsoStatus.SKIP
            else:
                status = InsoStatus.PASS
        else:
            status = InsoStatus.FAIL
        return InsoResult(id=result_id, status=status, description=description)

    def _handle_version(self, line: str, state: _TapState) -> None:
        match = _VERSION_RE.search(line)
        if not match:
            return
        version = _parse_tap_int(match.group(1))
        if version is None:
            state.invalid_tap = True
        else:
            state.start_version(version)

    def _handle_plan(self, line: str, state: _TapState) -> None:
        match = _PLAN_RE.search(line)
        if not match:
            return
        start = _parse_tap_int(match.group(1))
        end = _parse_tap_int(match.group(2))
        if start is None or end is None:
            state.invalid_tap = True
        else:
            state.add_plan(start, end)

    def _parse_protocol_line(
        self, line: str, state: _TapState, diagnostics: _TapDiagnostics
    ) -> bool:
        first = line[0]
        if first in ("B", "b") and _BAILOUT_RE.search(line):
            return True
        if first == "T":
            self._handle_version(line, state)
            return False
        if first.isdigit():
            self._handle_plan(line, state)
            return False
        if first in ("o", "n"):
            parsed = _parse_test_line(line)
            if parsed is not None:
                directive, source_id, description = parsed
                result = self._result(
                    directive, description, len(state.report.results) + 1
                )
                state.add_result(source_id, result)
                diagnostics.previous = result
        return False

    def parse(self, output: str, *, require_tap: bool = False) -> InsoRunReport:
        state = _TapState()
        bailed_out = False
        diagnostics = _TapDiagnostics()
        if "\r" in output:
            output = output.replace("\r\n", "\n").replace("\r", "\n")
        for raw_line in output.split("\n"):
            if diagnostics.consume(raw_line):
                continue
            line = raw_line.rstrip()
            if line and self._parse_protocol_line(line, state, diagnostics):
                bailed_out = True
                break

        diagnostics.flush(strip_trailing_empty=True)
        return state.finish(require_tap=require_tap, bailed_out=bailed_out)
