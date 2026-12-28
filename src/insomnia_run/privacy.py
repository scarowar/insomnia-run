"""Best-effort publication redaction; this is not a secret-detection guarantee."""

import base64
import html
import json
import re
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import fields, is_dataclass
from enum import Enum
from functools import cache
from itertools import islice
from typing import Any, Literal, TypeVar, get_origin, get_type_hints
from urllib.parse import parse_qsl, quote, quote_plus, unquote, unquote_plus, urlsplit

_Model = TypeVar("_Model")


@cache
def _literal_fields(cls: type) -> frozenset[str]:
    model_fields = fields(cls)
    hints: dict[str, Any] = {}
    if any(isinstance(item.type, str) for item in model_fields):
        try:
            hints = get_type_hints(cls)
        except (NameError, TypeError, AttributeError):
            hints = {}
    return frozenset(
        item.name
        for item in model_fields
        if get_origin(hints.get(item.name, item.type)) is Literal
    )


_SURROGATES = re.compile(r"[\uD800-\uDFFF]")
_UTF8 = "utf-8"
_REDACTED = "[REDACTED]"
_REDACTED_RE = re.compile(re.escape(_REDACTED))
_CREDENTIAL_NEEDLES = (
    "auth",
    "cookie",
    "key",
    "token",
    "secret",
    "passw",
    "sig",
    "x-amz-credential",
)
_HEADER_NEEDLES = ("auth", "cookie", "key")


@cache
def _redactable_fields(cls: type) -> tuple[str, ...]:
    literals = _literal_fields(cls)
    return tuple(item.name for item in fields(cls) if item.name not in literals)


_CREDENTIAL_NAME = (
    r"(?:authorization|proxy-authorization|cookie|set-cookie|"
    r"x-api-key|api[_-]?key|access[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|password|passwd|secret|token|"
    r"x-amz-signature|x-amz-credential|signature|sig)"
)
_HEADER = re.compile(
    r"(?im)(\b(?:authorization|proxy-authorization|cookie|set-cookie|x-api-key)"
    r"\s*:\s*)([^\r\n]+)"
)
_ASSIGNMENT = re.compile(
    rf"(?i)([\"']?(?<![A-Za-z0-9])(?:[A-Za-z0-9]{{1,32}}[_-]){{0,4}}"
    rf"{_CREDENTIAL_NAME}[\"']?\s*[:=]\s*)"
)
_ASSIGNMENT_VALUE = re.compile(r"""[^\s&,;<>"']{1,16384}""")
_URL_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{0,31}://)[^\s/@<>\"']{1,1024}@")
_QUERY_VALUE = re.compile(r"([?&])([^\s?&#=<>\"']+)=([^\s&#<>\"']*)")
_QUERY_CREDENTIAL = re.compile(rf"(?i)^{_CREDENTIAL_NAME}$")
_ENV_CREDENTIAL = re.compile(
    rf"(?i)^(?:[A-Za-z0-9]{{1,32}}[_-]){{0,4}}{_CREDENTIAL_NAME}$"
)
_CREDENTIAL_COMPONENT = re.compile(
    r"(?i)(?:^|[_-])(?:token|secret|password|passwd|passphrase|pwd|"
    r"credentials?|private[_-]?key|api[_-]?key|access[_-]?key|"
    r"connection[_-]?string|authorization)(?:$|[_-])"
)


def credential_name(name: str) -> bool:
    return bool(_ENV_CREDENTIAL.fullmatch(name) or _CREDENTIAL_COMPONENT.search(name))


def _quoted_assignment_end(text: str, start: int) -> int:
    quote = text[start]
    end = text.find(quote, start + 1)
    while end != -1:
        preceding = end - 1
        while preceding > start and text[preceding] == "\\":
            preceding -= 1
        if (end - preceding - 1) % 2 == 0:
            return end
        end = text.find(quote, end + 1)
    return len(text)


def _assignment_value_span(text: str, start: int) -> tuple[int, int] | None:
    if start < len(text) and text[start] in ('"', "'"):
        return start + 1, _quoted_assignment_end(text, start)
    end = start
    while match := _ASSIGNMENT_VALUE.match(text, end):
        end = match.end()
    return (start, end) if end > start else None


def _variants(value: str) -> set[str]:
    decoded = {value, unquote(value), unquote_plus(value)}
    try:
        raw = base64.b64decode(value, altchars=b"-_", validate=True)
        plain = raw.decode(_UTF8)
        if len(value) >= 8 and plain.isprintable():
            decoded.add(plain)
    except ValueError:
        pass
    variants = set(decoded)
    for plain in decoded:
        variants.update(
            {
                quote(plain, safe=""),
                quote(plain),
                quote_plus(plain, safe=""),
                json.dumps(plain)[1:-1],
                html.escape(plain),
                base64.b64encode(plain.encode()).decode(),
                base64.urlsafe_b64encode(plain.encode()).decode(),
            }
        )
    variants.update(
        re.sub(r"%[0-9A-F]{2}", lambda match: match[0].lower(), item)
        for item in tuple(variants)
    )
    return variants - {""}


class Redactor:
    def __init__(
        self,
        values: Iterable[str] = (),
        env_vars: Iterable[str] | Mapping[str, str] | None = None,
    ) -> None:
        secrets = list(values)
        pairs: Iterable[tuple[str, str]]
        if isinstance(env_vars, Mapping):
            pairs = env_vars.items()
        elif env_vars is not None:
            pairs = []
            for item in env_vars:
                pairs.extend(parse_qsl(item, keep_blank_values=True))
                key, separator, value = item.partition("=")
                if separator:
                    pairs.append((key, value))
        else:
            pairs = []
        secrets.extend(
            value for key, value in pairs if credential_name(key) or len(value) >= 8
        )
        self.values = tuple(dict.fromkeys(value for value in secrets if value))
        variants = {variant for value in self.values for variant in _variants(value)}
        ordered = sorted(variants, key=len, reverse=True)
        alternation = "|".join(re.escape(value) for value in ordered) if ordered else ""
        self._known_fast = re.compile(alternation) if alternation else None
        self._known = re.compile(f"(?=({alternation}))") if alternation else None

    @staticmethod
    def _assignment_spans(text: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        assignment_end = 0
        for match in _ASSIGNMENT.finditer(text):
            if match.start() < assignment_end:
                continue
            span = _assignment_value_span(text, match.end())
            if span is not None:
                spans.append(span)
                assignment_end = span[1]
        return spans

    def _pattern_spans(self, text: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        if "@" in text and "://" in text:
            spans.extend(
                (match.end(1), match.end() - 1)
                for match in _URL_USERINFO.finditer(text)
            )
        if "=" in text and ("?" in text or "&" in text):
            spans.extend(
                match.span(3)
                for match in _QUERY_VALUE.finditer(text)
                if _QUERY_CREDENTIAL.fullmatch(unquote_plus(match[2]))
            )
        has_colon = ":" in text
        if not (has_colon or "=" in text):
            return spans
        lower = text.lower() if text.isascii() else ""
        check_header = has_colon and (
            not lower or any(n in lower for n in _HEADER_NEEDLES)
        )
        check_assignment = not lower or any(n in lower for n in _CREDENTIAL_NEEDLES)
        if check_header:
            spans.extend(match.span(2) for match in _HEADER.finditer(text))
        if check_assignment:
            spans.extend(self._assignment_spans(text))
        return spans

    def redact(self, text: str) -> str:
        if not text.isascii():
            text = _SURROGATES.sub("\ufffd", text)
        spans = self._known_spans(text)
        spans.extend(self._pattern_spans(text))
        return _replace_spans(text, spans)

    @staticmethod
    def _clamp_known_span(
        start: int,
        end: int,
        markers: list[tuple[int, int]],
        starts: list[int],
    ) -> tuple[int, int] | None:
        marker = bisect_right(starts, start) - 1
        if marker >= 0 and end <= markers[marker][1]:
            return None
        if marker >= 0 and start < markers[marker][1]:
            start = markers[marker][0]
        last = bisect_right(starts, end) - 1
        if last >= 0 and markers[last][0] < end < markers[last][1]:
            end = markers[last][1]
        return start, end

    def _known_spans(self, text: str) -> list[tuple[int, int]]:
        if self._known_fast is None or self._known is None:
            return []
        first = self._known_fast.search(text)
        if first is None:
            return []
        markers = (
            [match.span() for match in _REDACTED_RE.finditer(text)]
            if _REDACTED in text
            else []
        )
        starts = [start for start, _ in markers]
        spans: list[tuple[int, int]] = []
        for match in self._known.finditer(text, first.start()):
            start, end = match.span(1)
            if not starts:
                spans.append((start, end))
                continue
            clamped = self._clamp_known_span(start, end, markers, starts)
            if clamped is not None:
                spans.append(clamped)
        return spans

    def redact_report(self, report: _Model, *, in_place: bool = False) -> _Model:
        target = report if in_place else deepcopy(report)
        self._redact_model(target)
        return target

    def _redact_model(self, model: object) -> None:
        if not is_dataclass(model) or isinstance(model, type):
            return
        for name in _redactable_fields(type(model)):
            setattr(model, name, self._redact_value(getattr(model, name)))

    def _redact_value(self, value: object) -> object:
        if isinstance(value, Enum):
            return value
        if isinstance(value, str):
            return self.redact(value)
        if is_dataclass(value) and not isinstance(value, type):
            self._redact_model(value)
        elif isinstance(value, dict):
            return self._redact_mapping(value)
        elif isinstance(value, list):
            return [self._redact_value(item) for item in value]
        elif isinstance(value, tuple):
            return tuple(self._redact_value(item) for item in value)
        return value

    def _redact_mapping(self, value: dict) -> dict:
        result = {}
        reserved = set(value)
        for key, item in value.items():
            redacted_key = self.redact(key) if isinstance(key, str) else key
            if redacted_key != key:
                base = redacted_key
                occurrence = 1
                while redacted_key in result or redacted_key in reserved:
                    occurrence += 1
                    redacted_key = f"{base} ({occurrence})"
            result[redacted_key] = (
                _REDACTED
                if isinstance(key, str) and credential_name(key)
                else self._redact_value(item)
            )
        return result


def _replace_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    output: list[str] = []
    cursor = 0
    for start, end in merged:
        output.extend((text[cursor:start], _REDACTED))
        cursor = end
    output.append(text[cursor:])
    return "".join(output)


def escape_workflow_command(value: str) -> str:
    """Escape command data, not the separate annotation property syntax."""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def failure_annotations(
    redacted_messages: Iterable[str], *, enabled: bool = True, limit: int = 10
) -> list[str]:
    """Return bounded workflow commands without inventing source locations."""
    if not enabled:
        return []
    commands = []
    for message in islice(redacted_messages, max(0, min(limit, 10))):
        prefix = "::error title=Insomnia Run::"
        remaining = 2000 - len(prefix.encode(_UTF8))
        parts = [prefix]
        for char in message:
            if 0xD800 <= ord(char) <= 0xDFFF:
                char = "\ufffd"
            if (ord(char) < 32 or ord(char) == 127) and char not in "\r\n":
                char = " "
            escaped = escape_workflow_command(char)
            size = len(escaped.encode(_UTF8, errors="replace"))
            if size > remaining:
                break
            parts.append(escaped)
            remaining -= size
        commands.append("".join(parts))
    return commands


PROXY_ENV_VARS = (
    "INPUT_HTTP_PROXY",
    "INPUT_HTTPS_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


_PROXY_AUTHORITY = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9+.\t\r\n-]*:[\t\r\n]*)?/[\t\r\n]*/([^/?#]+)"
)


def _strip_leading_c0_and_whitespace(proxy: str) -> str:
    index = 0
    while index < len(proxy) and (ord(proxy[index]) <= 0x20 or proxy[index].isspace()):
        index += 1
    return proxy[index:]


def _raw_proxy_userinfo(proxy: str) -> tuple[str | None, str | None]:
    authority_match = _PROXY_AUTHORITY.match(proxy)
    if not authority_match:
        return None, None
    userinfo, sep, _ = authority_match.group(1).rpartition("@")
    if not sep:
        return None, None
    user_raw, _, pass_raw = userinfo.partition(":")
    return user_raw, pass_raw


def _urlsplit_proxy_userinfo(proxy: str) -> tuple[str | None, str | None]:
    try:
        parsed = urlsplit(proxy)
    except ValueError:
        return None, None
    return parsed.username, parsed.password


def _append_credential_variants(secrets: list[str], value: str | None) -> None:
    if not value:
        return
    secrets.append(value)
    decoded = unquote(value)
    if decoded and decoded != value:
        secrets.append(decoded)


def proxy_credentials(proxies: Iterable[str | None]) -> list[str]:
    secrets: list[str] = []
    for proxy in proxies:
        if not proxy:
            continue
        normalized = _strip_leading_c0_and_whitespace(proxy)
        for part in (
            *_raw_proxy_userinfo(normalized),
            *_urlsplit_proxy_userinfo(normalized),
        ):
            _append_credential_variants(secrets, part)
    return list(dict.fromkeys(secrets))


def mask_commands(values: Iterable[str]) -> list[str]:
    return [
        "::add-mask::" + escape_workflow_command(value)
        for value in dict.fromkeys(values)
        if value
    ]
