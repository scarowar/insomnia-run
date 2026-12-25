import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from insomnia_run.publication import ApiResponse, _https_transport


def test_publication_uses_https_proxy_without_exposing_token_in_connect(monkeypatch):
    received = []

    class RejectingProxy(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(1)
            request = b""
            while b"\r\n\r\n" not in request and len(request) < 8192:
                chunk = self.request.recv(8192 - len(request))
                if not chunk:
                    break
                request += chunk
            received.append(request)
            self.request.sendall(
                b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )

    original_getaddrinfo = socket.getaddrinfo

    def local_proxy_dns_only(host, *args, **kwargs):
        if host == "api.example.invalid":
            raise socket.gaierror(socket.EAI_NONAME, "Direct target DNS is unavailable")
        return original_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_proxy_dns_only)
    for key in ("https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")

    with socketserver.TCPServer(("127.0.0.1", 0), RejectingProxy) as proxy:
        proxy.timeout = 1
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.server_address[1]}")
        worker = threading.Thread(target=proxy.handle_request, daemon=True)
        worker.start()
        try:
            with pytest.raises(OSError):
                _https_transport(
                    "GET",
                    "https://api.example.invalid/user",
                    {"Authorization": "Bearer private-publication-token"},
                    None,
                )
        finally:
            worker.join(timeout=3)

    assert not worker.is_alive()
    assert len(received) == 1, "Publication bypassed the configured HTTPS_PROXY"
    assert received[0].startswith(b"CONNECT api.example.invalid:443 HTTP/1.")
    assert b"private-publication-token" not in received[0]
    assert b"authorization:" not in received[0].lower()


def test_publication_does_not_follow_redirects_with_authorization(monkeypatch):
    paths = []

    class RedirectingApi(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/next")
                payload = b""
            else:
                self.send_response(200)
                payload = b"{}"
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    for key in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    with HTTPServer(("127.0.0.1", 0), RedirectingApi) as server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        worker.start()
        try:
            result = _https_transport(
                "GET",
                f"http://127.0.0.1:{server.server_address[1]}/start",
                {"Authorization": "Bearer synthetic-publication-token"},
                None,
            )
        finally:
            server.shutdown()
            worker.join(timeout=3)

    assert not worker.is_alive()
    assert result == ApiResponse(302, None)
    assert paths == ["/start"]


def _clear_proxy_env(monkeypatch):
    for key in (
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(key, raising=False)


def test_no_proxy_bypasses_unsupported_proxy_scheme_for_local_server(monkeypatch):
    class OkApi(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "socks5://bad-proxy.invalid:1080")
    monkeypatch.setenv("NO_PROXY", "api.example.invalid")
    from insomnia_run import publication

    assert (
        publication._resolve_proxy(
            publication._parse_request_target("https://api.example.invalid/user")
        )
        is None
    )

    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "*")
    assert publication._matches_no_proxy("api.example.invalid", 443) is False

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:8080")
    monkeypatch.setenv("https_proxy", "")
    assert (
        publication._resolve_proxy(
            publication._parse_request_target("https://api.example.invalid/user")
        )
        is None
    )

    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("https_proxy", "socks5://bad-proxy.invalid:1080")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    with HTTPServer(("127.0.0.1", 0), OkApi) as server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        worker.start()
        try:
            result = _https_transport(
                "GET",
                f"http://127.0.0.1:{server.server_address[1]}/ok",
                {},
                None,
            )
        finally:
            server.shutdown()
            worker.join(timeout=3)

    assert result == ApiResponse(200, {"ok": True})


@pytest.mark.parametrize(
    "proxy_url",
    [
        "https://proxy.example.invalid:8443",
        "socks5://proxy.example.invalid:1080",
        "socks5h://proxy.example.invalid:1080",
        "proxy.example.invalid:8080",
        r"http://user:pass@proxy.example.invalid\@evil.invalid:8080",
    ],
)
def test_unsupported_proxy_schemes_fail_closed(monkeypatch, proxy_url):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", proxy_url)
    with pytest.raises(ValueError):
        _https_transport("GET", "https://api.example.invalid/user", {}, None)


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://user%0d%0aX-Injected:pass@127.0.0.1:8080",
        "http://user:pa%0ass@127.0.0.1:8080",
        "http://user%00:pass@127.0.0.1:8080",
        "http://user%7f:pass@127.0.0.1:8080",
    ],
)
def test_proxy_auth_rejects_encoded_control_characters(monkeypatch, proxy_url):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", proxy_url)
    with pytest.raises(ValueError):
        _https_transport("GET", "https://api.example.invalid/user", {}, None)


def test_proxy_auth_sent_only_on_connect_header(monkeypatch):
    import base64

    received = []

    class AuthProxy(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(1)
            raw = b""
            while b"\r\n\r\n" not in raw and len(raw) < 8192:
                chunk = self.request.recv(8192 - len(raw))
                if not chunk:
                    break
                raw += chunk
            received.append(raw)
            self.request.sendall(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )

    _clear_proxy_env(monkeypatch)
    with socketserver.TCPServer(("127.0.0.1", 0), AuthProxy) as proxy:
        proxy.timeout = 1
        monkeypatch.setenv(
            "HTTPS_PROXY",
            f"http://proxyuser:proxypass@127.0.0.1:{proxy.server_address[1]}",
        )
        worker = threading.Thread(target=proxy.handle_request, daemon=True)
        worker.start()
        try:
            with pytest.raises(OSError):
                _https_transport(
                    "GET",
                    "https://api.example.invalid/user",
                    {"Authorization": "Bearer secret-gh-token"},
                    None,
                )
        finally:
            worker.join(timeout=3)

    expected = base64.b64encode(b"proxyuser:proxypass").decode("ascii")
    assert len(received) == 1
    header_text = received[0].decode("latin-1")
    assert f"Proxy-Authorization: Basic {expected}" in header_text
    assert "secret-gh-token" not in header_text
    assert "\nauthorization:" not in header_text.lower()


def test_non_loopback_http_target_fails_closed(monkeypatch):
    _clear_proxy_env(monkeypatch)
    with pytest.raises(ValueError):
        _https_transport("GET", "http://api.github.com/user", {}, None)


@pytest.mark.parametrize(
    "no_proxy,host,port,expected",
    [
        ("*", "api.github.com", 443, True),
        ("example.com", "example.com", 443, True),
        ("example.com", "api.example.com", 443, True),
        ("example.com", "badexample.com", 443, False),
        (".example.com", "api.example.com", 443, True),
        ("api.example.com:8443", "api.example.com", 8443, True),
        ("api.example.com:8443", "api.example.com", 443, False),
        ("127.0.0.0/8", "127.0.0.9", 8080, True),
        ("::1/128", "::1", 443, True),
        ("0:0:0:0:0:0:0:1", "::1", 443, True),
        ("[0:0:0:0:0:0:0:1]:443", "::1", 443, True),
        ("2001:0db8::1", "2001:db8::1", 443, True),
        ("[::1]:8443", "::1", 8443, True),
        ("[::1]:8443", "::1", 443, False),
        ("[::1]:99999", "::1", 443, False),
        ("[::1]:0", "::1", 443, False),
        ("[::1]:\u00b2", "::1", 2, False),
        ("[::1]:\u0663", "::1", 3, False),
        ("[::1]:", "::1", 443, False),
        ("[::1]:notaport", "::1", 443, False),
        ("[::1]trailing", "::1", 443, False),
        ("api.example.com:\u00b2", "api.example.com", 2, False),
        ("api.example.com:\u0663", "api.example.com", 3, False),
    ],
)
def test_no_proxy_matching_rules(monkeypatch, no_proxy, host, port, expected):
    from insomnia_run import publication

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("NO_PROXY", no_proxy)
    assert publication._matches_no_proxy(host, port) is expected


def test_bare_at_proxy_url_omits_empty_auth_header(monkeypatch):
    from insomnia_run import publication

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://@127.0.0.1:8080")
    spec = publication._resolve_proxy(
        publication._parse_request_target("https://api.example.invalid/user")
    )
    assert spec is not None
    assert spec.auth_header is None


def test_all_proxy_ignored_for_https_like_urllib(monkeypatch):
    from insomnia_run import publication

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("ALL_PROXY", "socks5://proxy.example.invalid:1080")
    spec = publication._resolve_proxy(
        publication._parse_request_target("https://api.example.invalid/user")
    )
    assert spec is None
