"""Optional GitHub publication; callers supply already-redacted report content."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeGuard
from urllib.parse import unquote, urlsplit

from .privacy import escape_workflow_command

if TYPE_CHECKING:
    import ssl


COMMENT_WARNING = (
    "Insomnia Run could not publish the report comment; see the workflow report."
)
COMMENT_SKIP_NOTICE = "Insomnia Run skipped the report comment for an untrusted target."
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_COMMENT_BYTES = 65_000
_MAX_COMMENT_PAGES = 100
_GHES_API_PATH = "/api/v3"
_INVALID_PR_NUMBER = "Invalid pull request number."
_REQUEST_TIMEOUT_SECONDS = 15.0
_HTTPS_SCHEME = "https"
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_GENERATION = re.compile(
    r"<!-- insomnia-run:generation:v1:([1-9]\d{0,19}):([1-9]\d{0,19}) -->",
    re.ASCII,
)
_DEPENDABOT = {"dependabot[bot]", "dependabot-preview[bot]"}


@dataclass(frozen=True)
class CommentScope:
    """Stable workflow path, job ID, matrix values, and caller-selected tag."""

    workflow: str
    job: str
    matrix: Mapping[str, Any] = field(default_factory=dict)
    tag: str = "default"


@dataclass(frozen=True, order=True)
class CommentGeneration:
    """Workflow run_number and run_attempt, not a commit or a wall-clock time."""

    run_number: int
    run_attempt: int

    def __post_init__(self) -> None:
        if not (_positive_int(self.run_number) and _positive_int(self.run_attempt)):
            raise ValueError("Comment generations must be positive integers.")


@dataclass(frozen=True)
class CommentContext:
    """Repository, event payload, and actor from the trusted runner context."""

    repository: str
    event_name: str
    event: Mapping[str, Any]
    actor: str
    server_url: str = "https://github.com"


@dataclass(frozen=True)
class CommentPublication:
    status: Literal["created", "updated", "unchanged", "skipped", "stale", "warning"]
    comment_id: str = ""
    warning: str = ""
    notice: str = ""

    def outputs(self) -> dict[str, str]:
        return {"comment-status": self.status, "comment-id": self.comment_id}


@dataclass(frozen=True)
class ApiResponse:
    status: int
    data: object


class Transport(Protocol):
    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> ApiResponse: ...


def _origin(server_url: str) -> tuple[str, str]:
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in server_url):
        raise ValueError("Invalid GitHub server origin.")
    parsed = urlsplit(server_url)
    host = parsed.hostname or ""
    labels = host.split(".")
    valid_host = len(host) <= 253 and all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
        for label in labels
    )
    if (
        parsed.scheme != "https"
        or not valid_host
        or parsed.netloc.lower() not in {host, host + ":443"}
        or parsed.path not in {"", "/"}
        or "?" in server_url
        or "#" in server_url
    ):
        raise ValueError("Invalid GitHub server origin.")
    return "https://" + host, host


def artifact_upload_supported(server_url: str) -> bool:
    """Cloud artifact actions support github.com and data-resident GHEC, not GHES."""
    try:
        _, host = _origin(server_url)
    except ValueError:
        return False
    return host == "github.com" or host.endswith(".ghe.com")


def github_api_url(server_url: str) -> str:
    """Derive the instance API; never route an enterprise token to github.com."""
    origin, host = _origin(server_url)
    if host == "github.com":
        return "https://api.github.com"
    if host.endswith(".ghe.com"):
        return "https://api." + host
    return origin + _GHES_API_PATH


def comment_marker(scope: CommentScope) -> str:
    identity = json.dumps(
        [scope.workflow, scope.job, dict(scope.matrix), scope.tag],
        sort_keys=True,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"<!-- insomnia-run:comment:v1:{digest} -->"


@dataclass(frozen=True)
class _RequestTarget:
    scheme: str
    host: str
    port: int
    path_and_query: str


@dataclass(frozen=True)
class _ProxySpec:
    host: str
    port: int
    auth_header: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _PoolKey:
    scheme: str
    host: str
    port: int
    proxy_host: str | None
    proxy_port: int | None
    proxy_auth_digest: str
    cert_file: str | None
    cert_dir: str | None


def _has_control_chars(value: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in value)


def _has_whitespace_or_control_chars(value: str) -> bool:
    return any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)


def _is_loopback_host(host: str) -> bool:
    return host.lower().removesuffix(".") in _LOOPBACK_HOSTS


def _is_valid_ascii_port(raw: str) -> bool:
    return raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 65535


def _parse_request_target(url: str) -> _RequestTarget:
    if _has_whitespace_or_control_chars(url) or "#" in url:
        raise ValueError("Invalid GitHub API URL.")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        not host
        or "\\" in parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Invalid GitHub API URL.")
    if parsed.scheme != _HTTPS_SCHEME and not (
        parsed.scheme == "http" and _is_loopback_host(host)
    ):
        raise ValueError("GitHub API URL must use https.")
    default_port = 443 if parsed.scheme == _HTTPS_SCHEME else 80
    port = parsed.port if parsed.port is not None else default_port
    if not (1 <= port <= 65535):
        raise ValueError("Invalid GitHub API port.")
    path = parsed.path or "/"
    path_and_query = f"{path}?{parsed.query}" if parsed.query else path
    return _RequestTarget(parsed.scheme, host, port, path_and_query)


def _split_host_and_port(entry: str) -> tuple[str, int | None]:
    if entry.startswith("["):
        end = entry.find("]")
        if end == -1:
            return entry, None
        host = entry[1:end]
        rest = entry[end + 1 :]
        if not rest:
            return host, None
        if rest.startswith(":") and _is_valid_ascii_port(rest[1:]):
            return host, int(rest[1:])
        return entry, None
    if entry.count(":") == 1:
        host, maybe_port = entry.rsplit(":", 1)
        if _is_valid_ascii_port(maybe_port):
            return host, int(maybe_port)
    return entry, None


def _matches_no_proxy_entry(host: str, port: int, raw_entry: str) -> bool:
    entry = raw_entry.strip().lower()
    if not entry:
        return False
    if entry == "*":
        return True
    if "/" in entry:
        import ipaddress

        try:
            network = ipaddress.ip_network(entry, strict=False)
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        return address in network
    pattern_host, pattern_port = _split_host_and_port(entry)
    if pattern_port is not None and pattern_port != port:
        return False
    norm_pattern = pattern_host.lstrip(".").removesuffix(".")
    norm_host = host.lower().removesuffix(".")
    if not norm_pattern:
        return False
    import ipaddress

    try:
        return ipaddress.ip_address(norm_host) == ipaddress.ip_address(norm_pattern)
    except ValueError:
        return norm_host == norm_pattern or norm_host.endswith("." + norm_pattern)


def _env_override(lower: str, upper: str) -> str:
    if lower in os.environ:
        return os.environ[lower].strip()
    return os.environ.get(upper, "").strip()


def _matches_no_proxy(host: str, port: int) -> bool:
    raw = _env_override("no_proxy", "NO_PROXY")
    return any(_matches_no_proxy_entry(host, port, item) for item in raw.split(","))


def _encode_proxy_auth(
    raw_netloc: str, username: str | None, password: str | None
) -> str | None:
    if "@" in raw_netloc:
        raw_userinfo = raw_netloc.rsplit("@", 1)[0]
        if _has_control_chars(raw_userinfo) or _has_control_chars(
            unquote(raw_userinfo)
        ):
            raise ValueError("Invalid proxy credentials.")
    if username is None and password is None:
        return None
    user = unquote(username or "")
    secret = unquote(password or "")
    if _has_control_chars(user) or _has_control_chars(secret):
        raise ValueError("Invalid proxy credentials.")
    if not user and not secret:
        return None
    import base64

    encoded = base64.b64encode(f"{user}:{secret}".encode("utf-8")).decode("ascii")
    return "Basic " + encoded


def _resolve_proxy(target: _RequestTarget) -> _ProxySpec | None:
    if target.scheme == "http" and _is_loopback_host(target.host):
        return None
    if _matches_no_proxy(target.host, target.port):
        return None
    raw_proxy = _env_override("https_proxy", "HTTPS_PROXY")
    if not raw_proxy:
        return None
    if (
        _has_whitespace_or_control_chars(raw_proxy)
        or "?" in raw_proxy
        or "#" in raw_proxy
    ):
        raise ValueError("Invalid proxy URL.")
    parsed = urlsplit(raw_proxy)
    if parsed.scheme != "http" or not parsed.hostname or "\\" in parsed.netloc:
        raise ValueError("Unsupported proxy scheme; only http:// proxies are allowed.")
    if parsed.path not in {"", "/"}:
        raise ValueError("Invalid proxy URL.")
    port = parsed.port if parsed.port is not None else 80
    if not (1 <= port <= 65535):
        raise ValueError("Invalid proxy port.")
    auth_header = _encode_proxy_auth(parsed.netloc, parsed.username, parsed.password)
    return _ProxySpec(parsed.hostname, port, auth_header)


def _normalize_ssl_env(name: str) -> str | None:
    value = (os.environ.get(name) or "").strip()
    if not value:
        return None
    if _has_control_chars(value):
        raise ValueError(f"Invalid {name} environment value.")
    return value


def _build_ssl_context() -> ssl.SSLContext:
    import ssl

    # Let OpenSSL load SSL_CERT_FILE/SSL_CERT_DIR (including multi-dir paths)
    # together with the complementary default CA store.
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _sanitize_request_headers(headers: Mapping[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for key, value in headers.items():
        if _has_control_chars(key) or _has_control_chars(value):
            raise ValueError("Invalid HTTP header.")
        if key.lower() == "proxy-authorization":
            continue
        clean[key] = value
    return clean


class _PooledHttpsTransport:
    """Per-invocation keep-alive HTTP/HTTPS transport scoped to one publish call."""

    def __init__(self, *, timeout: float = _REQUEST_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout
        self._conns: dict[_PoolKey, Any] = {}
        self._ssl_context: ssl.SSLContext | None = None
        self._ssl_key: tuple[str | None, str | None] | None = None

    def __enter__(self) -> _PooledHttpsTransport:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        while self._conns:
            _, conn = self._conns.popitem()
            try:
                conn.close()
            except OSError:
                pass

    def _get_ssl_context(
        self, cert_file: str | None, cert_dir: str | None
    ) -> ssl.SSLContext:
        key = (cert_file, cert_dir)
        if self._ssl_context is None or self._ssl_key != key:
            self._ssl_context = _build_ssl_context()
            self._ssl_key = key
        return self._ssl_context

    def _open_connection(
        self,
        target: _RequestTarget,
        proxy: _ProxySpec | None,
        cert_file: str | None = None,
        cert_dir: str | None = None,
    ) -> Any:
        import http.client
        import socket

        if target.scheme == "http":
            conn: Any = http.client.HTTPConnection(
                target.host, target.port, timeout=self._timeout
            )
        else:
            ssl_context = self._get_ssl_context(cert_file, cert_dir)
            if proxy is not None:
                conn = http.client.HTTPSConnection(
                    proxy.host, proxy.port, timeout=self._timeout, context=ssl_context
                )
                tunnel_headers = (
                    {"Proxy-Authorization": proxy.auth_header}
                    if proxy.auth_header
                    else None
                )
                conn.set_tunnel(target.host, target.port, headers=tunnel_headers)
            else:
                conn = http.client.HTTPSConnection(
                    target.host, target.port, timeout=self._timeout, context=ssl_context
                )
        try:
            conn.connect()
            if conn.sock is not None:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            conn.close()
            raise
        return conn

    def _send_once(
        self,
        conn: Any,
        method: str,
        target: _RequestTarget,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[ApiResponse, bool]:
        conn.request(method, target.path_and_query, body=body, headers=headers)
        response = conn.getresponse()
        reusable = False
        try:
            if response.status not in {200, 201}:
                return ApiResponse(response.status, None), False
            data = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(data) > _MAX_RESPONSE_BYTES:
                raise ValueError("GitHub API response exceeded the size limit.")
            reusable = bool(response.isclosed() and not response.will_close)
            if method == "HEAD":
                return ApiResponse(response.status, None), reusable
            parsed = json.loads(data)
            return ApiResponse(response.status, parsed), reusable
        finally:
            response.close()

    def _pool_key(
        self,
        target: _RequestTarget,
        proxy: _ProxySpec | None,
        cert_file: str | None,
        cert_dir: str | None,
    ) -> _PoolKey:
        auth_digest = (
            hashlib.sha256(proxy.auth_header.encode("utf-8")).hexdigest()
            if proxy is not None and proxy.auth_header
            else ""
        )
        return _PoolKey(
            target.scheme,
            target.host.lower(),
            target.port,
            proxy.host.lower() if proxy is not None else None,
            proxy.port if proxy is not None else None,
            auth_digest,
            cert_file,
            cert_dir,
        )

    def _try_exchange(
        self,
        conn: Any,
        method: str,
        target: _RequestTarget,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[ApiResponse, bool]:
        try:
            return self._send_once(conn, method, target, headers, body)
        except Exception:
            conn.close()
            raise

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> ApiResponse:
        import http.client

        target = _parse_request_target(url)
        clean_headers = _sanitize_request_headers(headers)
        proxy = _resolve_proxy(target)
        cert_file = (
            _normalize_ssl_env("SSL_CERT_FILE")
            if target.scheme == _HTTPS_SCHEME
            else None
        )
        cert_dir = (
            _normalize_ssl_env("SSL_CERT_DIR")
            if target.scheme == _HTTPS_SCHEME
            else None
        )
        key = self._pool_key(target, proxy, cert_file, cert_dir)
        upper_method = method.upper()

        conn = self._conns.pop(key, None)
        reused = conn is not None
        if conn is None:
            conn = self._open_connection(target, proxy, cert_file, cert_dir)

        retryable = (
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            ConnectionResetError,
            BrokenPipeError,
            ConnectionAbortedError,
        )
        try:
            result, reusable = self._try_exchange(
                conn, upper_method, target, clean_headers, body
            )
        except retryable:
            if not (reused and upper_method in _IDEMPOTENT_METHODS):
                raise
            conn = self._open_connection(target, proxy, cert_file, cert_dir)
            result, reusable = self._try_exchange(
                conn, upper_method, target, clean_headers, body
            )

        if reusable:
            self._conns[key] = conn
        else:
            conn.close()
        return result


def _default_https_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None
) -> ApiResponse:
    with _PooledHttpsTransport() as pool:
        return pool(method, url, headers, body)


_https_transport: Transport = _default_https_transport


def _positive_int(value: object) -> TypeGuard[int]:
    return type(value) is int and value > 0


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Invalid GitHub API object.")
    return value


def _login(value: object) -> str:
    return str(value.get("login", "")).lower() if isinstance(value, dict) else ""


def _trusted_pr(pull: object, repository: str, repository_id: object) -> bool:
    if not isinstance(pull, dict) or _login(pull.get("user")) in _DEPENDABOT:
        return False
    if not _positive_int(repository_id):
        return False
    # A workflow repository can itself be a fork; require identity, not ancestry.
    for side in ("head", "base"):
        branch = pull.get(side)
        repo = branch.get("repo") if isinstance(branch, dict) else None
        if (
            not isinstance(repo, dict)
            or not _positive_int(repo.get("id"))
            or repo["id"] != repository_id
            or str(repo.get("full_name", "")).lower() != repository.lower()
        ):
            return False
    return True


def _owned_comment(
    entry: object, author_id: int, author_login: str, marker: str
) -> tuple[CommentGeneration, int, str] | None:
    comment = _object(entry)
    user, text = comment.get("user"), comment.get("body")
    if not isinstance(user, dict) or not _positive_int(user.get("id")):
        return None
    if user["id"] != author_id or _login(user).removesuffix(
        "[bot]"
    ) != author_login.lower().removesuffix("[bot]"):
        return None
    if not isinstance(text, str) or not text.startswith(marker + "\n"):
        return None
    lines = text.split("\n", 3)
    match = _GENERATION.fullmatch(lines[1])
    comment_id = comment.get("id")
    if not match or not _positive_int(comment_id) or len(lines) != 4 or lines[2] != "":
        return None
    return CommentGeneration(int(match[1]), int(match[2])), comment_id, text


def _comment_pages(
    request: Callable[[str, str, object], object], comments_url: str
) -> Iterable[object]:
    for page in range(1, _MAX_COMMENT_PAGES + 1):
        comments = request("GET", f"{comments_url}?per_page=100&page={page}", None)
        if not isinstance(comments, list) or len(comments) > 100:
            raise ValueError("Invalid comment page.")
        yield from comments
        if len(comments) < 100:
            return
    raise ValueError("Comment pagination exceeded the limit.")


def publish_pr_comment(
    *,
    context: CommentContext,
    scope: CommentScope,
    generation: CommentGeneration,
    redacted_body: str,
    token: str,
    enabled: bool = True,
    issue_number: int | None = None,
    transport: Transport | None = None,
) -> CommentPublication:
    """Replace this job's comment; failures warn and do not decide run success.

    Callers must serialize all writers sharing a marker. GitHub has no atomic
    comment upsert: the generation guard prevents stale writes only under that
    serialization. No retry follows an ambiguous create response.
    """
    if not enabled or not token:
        return CommentPublication("skipped")
    if issue_number is None and context.event_name not in {
        "pull_request",
        "pull_request_target",
    }:
        return CommentPublication("skipped")
    try:
        if transport is not None:
            return _publish(
                context,
                scope,
                generation,
                redacted_body,
                token,
                transport,
                issue_number,
            )
        if _https_transport is _default_https_transport:
            with _PooledHttpsTransport() as pool:
                return _publish(
                    context, scope, generation, redacted_body, token, pool, issue_number
                )
        return _publish(
            context,
            scope,
            generation,
            redacted_body,
            token,
            _https_transport,
            issue_number,
        )
    except Exception:
        # Publication is optional; exception text and API bodies may hold secrets.
        return CommentPublication("warning", warning=COMMENT_WARNING)


def _publish(
    context: CommentContext,
    scope: CommentScope,
    generation: CommentGeneration,
    redacted_body: str,
    token: str,
    transport: Transport,
    issue_number: int | None,
) -> CommentPublication:
    event = context.event
    if (
        context.actor.lower() in _DEPENDABOT
        or _login(event.get("sender")) in _DEPENDABOT
    ):
        return CommentPublication("skipped", notice=COMMENT_SKIP_NOTICE)
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", context.repository
    ):
        raise ValueError("Invalid repository.")
    if any(ord(c) < 32 or ord(c) == 127 for c in token):
        raise ValueError("Invalid publication token.")
    api = github_api_url(context.server_url)
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "insomnia-run",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    def request(method: str, url: str, payload: object = None) -> object:
        data = (
            json.dumps(payload, ensure_ascii=True).encode("utf-8")
            if payload is not None
            else None
        )
        response = transport(method, url, headers, data)
        if response.status != (201 if method == "POST" and url != graphql else 200):
            raise ValueError("GitHub API request failed.")
        return response.data

    graphql = (
        api.removesuffix(_GHES_API_PATH) + "/api/graphql"
        if api.endswith(_GHES_API_PATH)
        else api + "/graphql"
    )
    target = _verified_target(context, issue_number, request, api)
    if target is None:
        return CommentPublication("skipped", notice=COMMENT_SKIP_NOTICE)
    number, repo_url = target
    author = _authenticated_author(request, graphql)
    return _upsert_comment(
        request, repo_url, number, author, scope, generation, redacted_body
    )


def _verified_target(
    context: CommentContext,
    issue_number: int | None,
    request: Callable[[str, str, object], object],
    api: str,
) -> tuple[int, str] | None:
    number, repository_id, repo_url = _target(context, issue_number, request, api)
    if number is None:
        return None
    is_pull_request = True
    if issue_number is not None:
        issue_url = f"{repo_url}/issues/{number}"
        issue = _object(request("GET", issue_url, None))
        if (
            not _positive_int(issue.get("id"))
            or not _positive_int(issue.get("number"))
            or issue["number"] != number
            or issue.get("repository_url") != repo_url
            or issue.get("url") != issue_url
        ):
            raise ValueError("Mismatched issue identity.")
        if _login(issue.get("user")) in _DEPENDABOT:
            return None
        is_pull_request = "pull_request" in issue
    if is_pull_request:
        live_pull = request("GET", f"{repo_url}/pulls/{number}", None)
        if not _trusted_pr(live_pull, context.repository, repository_id):
            return None
        if _object(live_pull).get("number") != number:
            raise ValueError("Mismatched pull request number.")
    return number, repo_url


def _authenticated_author(
    request: Callable[[str, str, object], object], graphql: str
) -> tuple[int, str]:
    viewer_response = _object(
        request("POST", graphql, {"query": "query { viewer { databaseId login } }"})
    )
    if viewer_response.get("errors"):
        raise ValueError("GitHub identity query failed.")
    viewer = _object(_object(viewer_response.get("data")).get("viewer"))
    author_id, author_login = viewer.get("databaseId"), viewer.get("login")
    if (
        not _positive_int(author_id)
        or not isinstance(author_login, str)
        or not author_login
    ):
        raise ValueError("Unknown authenticated comment author.")

    return author_id, author_login


def _upsert_comment(
    request: Callable[[str, str, object], object],
    repo_url: str,
    number: int,
    author: tuple[int, str],
    scope: CommentScope,
    generation: CommentGeneration,
    redacted_body: str,
) -> CommentPublication:
    marker = comment_marker(scope)
    body = f"{marker}\n<!-- insomnia-run:generation:v1:{generation.run_number}:{generation.run_attempt} -->\n\n{redacted_body}"
    if len(body.encode("utf-8")) > _MAX_COMMENT_BYTES:
        raise ValueError("Comment exceeded the size limit.")
    comments_url = f"{repo_url}/issues/{number}/comments"
    existing = (
        _owned_comment(entry, *author, marker)
        for entry in _comment_pages(request, comments_url)
    )
    latest = max((entry for entry in existing if entry is not None), default=None)
    if latest is not None:
        previous, comment_id, text = latest
        if previous > generation:
            return CommentPublication("stale", str(comment_id))
        if text == body:
            return CommentPublication("unchanged", str(comment_id))
        response = _object(
            request("PATCH", f"{repo_url}/issues/comments/{comment_id}", {"body": body})
        )
        if not _positive_int(response.get("id")) or response["id"] != comment_id:
            raise ValueError("Mismatched updated comment ID.")
        return CommentPublication("updated", str(comment_id))
    response = _object(request("POST", comments_url, {"body": body}))
    if not _positive_int(response.get("id")):
        raise ValueError("Invalid created comment ID.")
    return CommentPublication("created", str(response["id"]))


def _target(
    context: CommentContext,
    issue_number: int | None,
    request: Callable[[str, str, object], object],
    api: str,
) -> tuple[int | None, object, str]:
    repo_url = f"{api}/repos/{context.repository}"
    repository_id = None
    if context.event_name in {"pull_request", "pull_request_target"}:
        repository_id = _object(context.event.get("repository")).get("id")
        if not _trusted_pr(
            context.event.get("pull_request"), context.repository, repository_id
        ):
            return None, repository_id, repo_url
    if issue_number is not None:
        if not _positive_int(issue_number):
            raise ValueError(_INVALID_PR_NUMBER)
        repository = _object(request("GET", repo_url, None))
        if str(
            repository.get("full_name", "")
        ).lower() != context.repository.lower() or not _positive_int(
            repository.get("id")
        ):
            raise ValueError("Mismatched repository identity.")
        return (
            issue_number,
            repository["id"],
            f"{api}/repos/{repository['full_name']}",
        )
    pull = context.event.get("pull_request")
    number = _object(pull).get("number")
    if (
        not _positive_int(number)
        or type(context.event.get("number")) is not int
        or context.event["number"] != number
    ):
        raise ValueError(_INVALID_PR_NUMBER)
    return number, repository_id, repo_url


def failure_annotations(
    redacted_messages: Iterable[str], *, enabled: bool = True, limit: int = 10
) -> list[str]:
    """Return bounded workflow commands without inventing source locations."""
    if not enabled:
        return []
    commands = []
    for message in islice(redacted_messages, max(0, min(limit, 10))):
        prefix = "::error title=Insomnia Run::"
        remaining = 2000 - len(prefix.encode("utf-8"))
        parts = [prefix]
        for char in message:
            if 0xD800 <= ord(char) <= 0xDFFF:
                char = "\ufffd"
            if (ord(char) < 32 or ord(char) == 127) and char not in "\r\n":
                char = " "
            escaped = escape_workflow_command(char)
            size = len(escaped.encode("utf-8", errors="replace"))
            if size > remaining:
                break
            parts.append(escaped)
            remaining -= size
        commands.append("".join(parts))
    return commands


def _environment_publication(env: Mapping[str, str]) -> CommentPublication:
    if env.get("ACTION_COMMENT_ENABLED", "").lower() != "true":
        return CommentPublication("skipped")
    event = _object(
        json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    )
    matrix = json.loads(env.get("ACTION_COMMENT_MATRIX") or "null")
    if matrix is not None and not isinstance(matrix, dict):
        raise ValueError("Invalid workflow matrix.")
    workflow = env["GITHUB_WORKFLOW_REF"].split("@", 1)[0]
    issue_number = env.get("ACTION_COMMENT_NUMBER", "").strip()
    if issue_number and not re.fullmatch(r"[1-9]\d*", issue_number, re.ASCII):
        raise ValueError(_INVALID_PR_NUMBER)
    return publish_pr_comment(
        context=CommentContext(
            repository=env["GITHUB_REPOSITORY"],
            event_name=env["GITHUB_EVENT_NAME"],
            event=event,
            actor=env["GITHUB_ACTOR"],
            server_url=env.get("GITHUB_SERVER_URL", "https://github.com"),
        ),
        scope=CommentScope(
            workflow,
            env["GITHUB_JOB"],
            matrix or {},
            env.get("ACTION_COMMENT_TAG", "default"),
        ),
        generation=CommentGeneration(
            int(env["GITHUB_RUN_NUMBER"]), int(env["GITHUB_RUN_ATTEMPT"])
        ),
        redacted_body=Path(env["ACTION_COMMENT_REPORT"]).read_text(encoding="utf-8"),
        token=env.get("ACTION_COMMENT_TOKEN", ""),
        issue_number=int(issue_number) if issue_number else None,
    )


def main() -> None:
    """Action adapter: comment errors never replace the execution exit policy."""
    try:
        result = _environment_publication(os.environ)
    except Exception:
        result = CommentPublication("warning", warning=COMMENT_WARNING)
    try:
        from .action_runtime import write_outputs

        write_outputs(Path(os.environ["GITHUB_OUTPUT"]), result.outputs())
    except Exception:
        result = CommentPublication("warning", warning=COMMENT_WARNING)
    if result.warning:
        print("::warning::" + COMMENT_WARNING)
    elif result.notice:
        print("::notice::" + escape_workflow_command(result.notice))


if __name__ == "__main__":
    main()
