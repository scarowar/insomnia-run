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
from typing import TypeVar
from urllib.parse import parse_qsl, quote, quote_plus, unquote, unquote_plus, urlsplit

_Model = TypeVar("_Model")
_MODELS_MODULE = "insomnia_run.models"
_BUILTIN_LITERAL_FIELDS: dict[tuple[str, str], frozenset[str]] = {
    (_MODELS_MODULE, "InsoRunReport"): frozenset({"schema_version", "source"}),
    (_MODELS_MODULE, "RunError"): frozenset({"kind"}),
    (_MODELS_MODULE, "InsoResult"): frozenset(),
    (_MODELS_MODULE, "RequestExecution"): frozenset(),
}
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


def _literal_fields(cls: type) -> frozenset[str]:
    known = _BUILTIN_LITERAL_FIELDS.get((cls.__module__, cls.__qualname__))
    if known is not None:
        return known
    from typing import Any, Literal, get_origin, get_type_hints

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
    rf"(?i)((?:\\?[\"'])?(?<![A-Za-z0-9])(?:[A-Za-z0-9]{{1,32}}[_-]){{0,4}}"
    rf"{_CREDENTIAL_NAME}(?:\\?[\"'])?\s*[:=]\s*)"
)
_ASSIGNMENT_VALUE = re.compile(r"""[^\s&,;<>"']{1,16384}""")
_AUTH_SCHEME_WS = re.compile(r"[^\S\r\n]+")
_AUTH_SCHEME_VALUE = re.compile(r"""[^\s&,;<>"']{1,16384}""")
_AUTH_SCHEMES = frozenset(
    {
        "bearer",
        "basic",
        "digest",
        "token",
        "apikey",
        "oauth",
        "hawk",
        "aws4-hmac-sha256",
    }
)
_LINE_HEADER = re.compile(
    rf"(?im)^[ \t]*((?:[A-Za-z0-9]{{1,32}}[_-]){{0,4}}"
    rf"{_CREDENTIAL_NAME}[ \t]*:[ \t]*)([^\r\n]+)"
)
_URL_SCHEME = re.compile(r"(?i)[a-z][a-z0-9+.-]{0,31}://")
_AUTHORITY_END = re.compile(r"[\s/?#<>\"']")
_QUERY_VALUE = re.compile(r"([?&])([^\s?&#=<>\"']+)=([^\s&#<>\"']*)")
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


def _quote_end(text: str, start: int, quote: str, *, escaped: bool) -> int:
    offset = 2 if escaped else 1
    end = text.find(quote, start + offset)
    while end != -1:
        preceding = end - 1
        while preceding > start + offset - 1 and text[preceding] == "\\":
            preceding -= 1
        backslashes = end - preceding - 1
        if (
            (backslashes >= 1 and backslashes % 4 == 1)
            if escaped
            else (backslashes % 2 == 0)
        ):
            return end - 1 if escaped else end
        end = text.find(quote, end + 1)
    return len(text)


def _scan_auth_scheme_arg(text: str, end: int) -> int:
    space = _AUTH_SCHEME_WS.match(text, end)
    if space is None:
        return end
    arg_start = space.end()
    for delim in ('"', "'"):
        if text.startswith("\\" + delim, arg_start):
            return min(len(text), _quote_end(text, arg_start, delim, escaped=True) + 2)
    if arg_start < len(text) and text[arg_start] in ('"', "'"):
        return min(
            len(text), _quote_end(text, arg_start, text[arg_start], escaped=False) + 1
        )
    token = _AUTH_SCHEME_VALUE.match(text, arg_start)
    if token is None:
        return end
    end = token.end()
    while match := _ASSIGNMENT_VALUE.match(text, end):
        end = match.end()
    return end


def _assignment_value_span(text: str, start: int) -> tuple[int, int] | None:
    for delim in ('"', "'"):
        if text.startswith("\\" + delim, start):
            return start + 2, _quote_end(text, start, delim, escaped=True)
    if start < len(text) and text[start] in ('"', "'"):
        return start + 1, _quote_end(text, start, text[start], escaped=False)
    end = start
    while match := _ASSIGNMENT_VALUE.match(text, end):
        end = match.end()
    if end == start:
        return None
    if text[start:end].lower() in _AUTH_SCHEMES:
        end = _scan_auth_scheme_arg(text, end)
    return start, end


def _sanitize_surrogates(value: str) -> str:
    return value if value.isascii() else _SURROGATES.sub("\ufffd", value)


def _url_userinfo_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for scheme in _URL_SCHEME.finditer(text):
        auth_start = scheme.end()
        boundary = _AUTHORITY_END.search(text, auth_start)
        auth_end = boundary.start() if boundary is not None else len(text)
        at = text.rfind("@", auth_start, auth_end)
        if at > auth_start:
            spans.append((auth_start, at))
    return spans


def _decoded_base64_value(value: str) -> str | None:
    if len(value) < 8 or len(value) % 4 == 1:
        return None
    if "=" in value:
        if len(value) % 4 != 0 or value.endswith("==="):
            return None
        padded = value
    else:
        padded = value + "=" * (-len(value) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        plain = raw.decode(_UTF8)
    except ValueError:
        return None
    return plain if plain.isprintable() else None


def _variants(value: str) -> set[str]:
    safe_value = _sanitize_surrogates(value)
    decoded = {value, safe_value, unquote(safe_value), unquote_plus(safe_value)}
    decoded_b64 = _decoded_base64_value(safe_value)
    if decoded_b64 is not None:
        decoded.add(decoded_b64)
    variants = set(decoded)
    for plain in decoded:
        safe_plain = _sanitize_surrogates(plain)
        encoded_bytes = safe_plain.encode(_UTF8)
        b64 = base64.b64encode(encoded_bytes).decode("ascii")
        b64_url = base64.urlsafe_b64encode(encoded_bytes).decode("ascii")
        variants.update(
            {
                quote(safe_plain, safe=""),
                quote(safe_plain),
                quote_plus(safe_plain, safe=""),
                json.dumps(safe_plain)[1:-1],
                html.escape(safe_plain),
                b64,
                b64.rstrip("="),
                b64_url,
                b64_url.rstrip("="),
            }
        )
    variants.update(
        re.sub(r"%[0-9A-F]{2}", lambda match: match[0].lower(), item)
        for item in tuple(variants)
    )
    return variants - {""}


def _append_url_query_pairs(pairs: list[tuple[str, str]], value: str) -> None:
    if "://" not in value or "?" not in value:
        return
    try:
        query = urlsplit(value).query
    except ValueError:
        query = value.partition("?")[2].partition("#")[0]
    if not query:
        return
    for q_key, q_value in parse_qsl(query, keep_blank_values=True):
        if (credential_name(q_key) and len(q_value) >= 4) or len(q_value) >= 8:
            pairs.append((q_key, q_value))


def _env_var_pairs(
    env_vars: Iterable[str] | Mapping[str, str] | None,
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if isinstance(env_vars, Mapping):
        for key, value in env_vars.items():
            pairs.append((key, value))
            _append_url_query_pairs(pairs, value)
        return pairs
    if env_vars is None:
        return pairs
    for item in env_vars:
        key, separator, value = item.partition("=")
        if separator:
            pairs.append((key, value))
        if "://" in value and "?" in value:
            _append_url_query_pairs(pairs, value)
        else:
            pairs.extend(parse_qsl(item, keep_blank_values=True))
    return pairs


def extract_env_var_secrets(
    env_vars: Iterable[str] | Mapping[str, str] | None,
) -> list[str]:
    return [
        value
        for key, value in _env_var_pairs(env_vars)
        if value and (credential_name(key) or len(value) >= 8)
    ]


class Redactor:
    def __init__(
        self,
        values: Iterable[str] = (),
        env_vars: Iterable[str] | Mapping[str, str] | None = None,
    ) -> None:
        secrets = [*values, *extract_env_var_secrets(env_vars)]
        self.values = tuple(dict.fromkeys(value for value in secrets if value))
        variants = {variant for value in self.values for variant in _variants(value)}
        ordered = sorted(variants, key=len, reverse=True)
        alternation = "|".join(re.escape(value) for value in ordered) if ordered else ""
        self._known_fast = re.compile(alternation) if alternation else None
        self._max_variant_len = len(ordered[0]) if ordered else 0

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

    @staticmethod
    def _header_and_assignment_spans(text: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        has_colon = ":" in text
        lower = text.lower() if text.isascii() else ""
        check_header = has_colon and (
            not lower or any(n in lower for n in _HEADER_NEEDLES)
        )
        check_assignment = not lower or any(n in lower for n in _CREDENTIAL_NEEDLES)
        if check_header:
            spans.extend(match.span(2) for match in _HEADER.finditer(text))
        if has_colon and check_assignment:
            spans.extend(match.span(2) for match in _LINE_HEADER.finditer(text))
        if check_assignment:
            spans.extend(Redactor._assignment_spans(text))
        return spans

    def _pattern_spans(self, text: str) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        if "@" in text and "://" in text:
            spans.extend(_url_userinfo_spans(text))
        if "=" in text and ("?" in text or "&" in text):
            spans.extend(
                match.span(3)
                for match in _QUERY_VALUE.finditer(text)
                if credential_name(unquote_plus(match[2]))
            )
        if ":" in text or "=" in text:
            spans.extend(self._header_and_assignment_spans(text))
        return spans

    def redact(self, text: str) -> str:
        text = _sanitize_surrogates(text)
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

    def _extend_known_tail(
        self,
        text: str,
        raw_start: int,
        raw_end: int,
        checked_to: int,
        spans: list[tuple[int, int]],
        markers: list[tuple[int, int]],
        starts: list[int],
    ) -> tuple[int, int]:
        if self._known_fast is None:
            return raw_end, checked_to
        search_from = max(
            checked_to, raw_start + 1, raw_end - self._max_variant_len + 1
        )
        while search_from < raw_end:
            extra = self._known_fast.search(text, search_from)
            if extra is None or extra.start() >= raw_end:
                checked_to = max(checked_to, raw_end)
                break
            search_from = extra.start() + 1
            checked_to = max(checked_to, search_from)
            if extra.end() > raw_end:
                raw_end = extra.end()
                self._append_clamped(extra.start(), extra.end(), spans, markers, starts)
                search_from = max(checked_to, raw_end - self._max_variant_len + 1)
            elif starts:
                self._append_clamped(extra.start(), extra.end(), spans, markers, starts)
        return raw_end, max(checked_to, search_from)

    def _append_clamped(
        self,
        start: int,
        end: int,
        spans: list[tuple[int, int]],
        markers: list[tuple[int, int]],
        starts: list[int],
    ) -> None:
        if not starts:
            spans.append((start, end))
            return
        clamped = self._clamp_known_span(start, end, markers, starts)
        if clamped is not None:
            spans.append(clamped)

    def _known_spans(self, text: str) -> list[tuple[int, int]]:
        if self._known_fast is None:
            return []
        markers = (
            [m.span() for m in _REDACTED_RE.finditer(text)] if _REDACTED in text else []
        )
        starts = [start for start, _ in markers]
        spans: list[tuple[int, int]] = []
        raw_start = -1
        raw_end = -1
        checked_to = 0
        for match in self._known_fast.finditer(text):
            m_start, m_end = match.span()
            if raw_end != -1 and m_start > raw_end:
                raw_end, checked_to = self._extend_known_tail(
                    text, raw_start, raw_end, checked_to, spans, markers, starts
                )
            if raw_end == -1 or m_start > raw_end:
                raw_start, raw_end = m_start, m_end
            elif m_end <= raw_end and not starts:
                continue
            else:
                raw_end = max(raw_end, m_end)
            self._append_clamped(m_start, m_end, spans, markers, starts)
        if raw_end != -1:
            self._extend_known_tail(
                text, raw_start, raw_end, checked_to, spans, markers, starts
            )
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
    sanitized = dict.fromkeys(_sanitize_surrogates(value) for value in values if value)
    return ["::add-mask::" + escape_workflow_command(value) for value in sanitized]
