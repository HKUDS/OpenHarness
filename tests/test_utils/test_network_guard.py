"""Tests for outbound HTTP target validation."""

from __future__ import annotations

import ipaddress
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from openharness.utils.network_guard import (
    NetworkGuardError,
    fetch_public_http_response,
    validate_http_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:abc/path",
        "https://example.com:70000/path",
        "https://[::1",
    ],
)
def test_validate_http_url_rejects_invalid_authorities(url: str) -> None:
    with pytest.raises(NetworkGuardError, match="invalid HTTP URL"):
        validate_http_url(url)


class FakeAsyncClient:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def get(self, url: str, **kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url, params=kwargs.get("params"))
        return httpx.Response(200, text="ok", request=request)


@pytest.fixture(autouse=True)
def isolated_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(tmp_path / "config"))


@pytest.mark.asyncio
async def test_fetch_public_http_response_direct_rejects_non_public_dns(monkeypatch):
    async def fake_resolve(host: str, port: int):
        return {ipaddress.ip_address("100.64.1.2")}

    monkeypatch.setattr("openharness.utils.network_guard._resolve_host_addresses", fake_resolve)

    with pytest.raises(ValueError, match="synthetic DNS"):
        await fetch_public_http_response("https://example.com/")


@pytest.mark.asyncio
async def test_fetch_public_http_response_synthetic_dns_allows_declared_cidr(monkeypatch):
    async def fake_resolve(host: str, port: int):
        return {ipaddress.ip_address("100.64.1.2")}

    monkeypatch.setenv("OPENHARNESS_WEB_RESOLUTION_MODE", "synthetic_dns")
    monkeypatch.setenv("OPENHARNESS_WEB_SYNTHETIC_DNS_CIDRS", "100.64.0.0/10")
    monkeypatch.setattr("openharness.utils.network_guard._resolve_host_addresses", fake_resolve)
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    response = await fetch_public_http_response("https://example.com/")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_fetch_public_http_response_synthetic_dns_uses_persisted_settings(
    monkeypatch,
):
    from openharness.config.settings import Settings, WebSettings, save_settings

    async def fake_resolve(host: str, port: int):
        return {ipaddress.ip_address("100.64.1.2")}

    save_settings(
        Settings(
            web=WebSettings(
                resolution_mode="synthetic_dns",
                synthetic_dns_cidrs=["100.64.0.0/10"],
            )
        )
    )
    monkeypatch.setattr("openharness.utils.network_guard._resolve_host_addresses", fake_resolve)
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    response = await fetch_public_http_response("https://example.com/")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_fetch_public_http_response_synthetic_dns_requires_declared_cidrs(monkeypatch):
    monkeypatch.setenv("OPENHARNESS_WEB_RESOLUTION_MODE", "synthetic_dns")

    with pytest.raises(ValueError, match="web.synthetic_dns_cidrs"):
        await fetch_public_http_response("https://example.com/")


@pytest.mark.asyncio
async def test_fetch_public_http_response_synthetic_dns_rejects_literal_non_public_ip(
    monkeypatch,
):
    monkeypatch.setenv("OPENHARNESS_WEB_RESOLUTION_MODE", "synthetic_dns")
    monkeypatch.setenv("OPENHARNESS_WEB_SYNTHETIC_DNS_CIDRS", "100.64.0.0/10")

    with pytest.raises(ValueError, match="non-public"):
        await fetch_public_http_response("http://100.64.1.2/")


@pytest.mark.asyncio
async def test_fetch_public_http_response_synthetic_dns_rejects_undeclared_private_dns(
    monkeypatch,
):
    async def fake_resolve(host: str, port: int):
        return {ipaddress.ip_address("10.0.0.1")}

    monkeypatch.setenv("OPENHARNESS_WEB_RESOLUTION_MODE", "synthetic_dns")
    monkeypatch.setenv("OPENHARNESS_WEB_SYNTHETIC_DNS_CIDRS", "100.64.0.0/10")
    monkeypatch.setattr("openharness.utils.network_guard._resolve_host_addresses", fake_resolve)

    with pytest.raises(ValueError, match="non-public"):
        await fetch_public_http_response("https://example.com/")


@pytest.mark.asyncio
async def test_fetch_public_http_response_proxy_mode_does_not_resolve_target_dns(monkeypatch):
    async def fail_resolve(host: str, port: int):
        raise AssertionError("proxy mode should not resolve ordinary target domains locally")

    monkeypatch.setenv("OPENHARNESS_WEB_PROXY", "http://proxy.example.com:7890")
    monkeypatch.setenv("OPENHARNESS_WEB_SYNTHETIC_DNS_CIDRS", "not-a-cidr")
    monkeypatch.setattr("openharness.utils.network_guard._resolve_host_addresses", fail_resolve)
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    response = await fetch_public_http_response("https://example.com/")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_fetch_public_http_response_proxy_mode_rejects_literal_non_public_ip(monkeypatch):
    monkeypatch.setenv("OPENHARNESS_WEB_PROXY", "http://proxy.example.com:7890")

    with pytest.raises(ValueError, match="non-public"):
        await fetch_public_http_response("http://127.0.0.1/")


@pytest.mark.asyncio
async def test_fetch_public_http_response_rejects_non_public_redirect_in_proxy_mode(
    monkeypatch,
):
    class RedirectClient(FakeAsyncClient):
        async def get(self, url: str, **kwargs: object) -> httpx.Response:
            request = httpx.Request("GET", url, params=kwargs.get("params"))
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/"}, request=request)

    monkeypatch.setenv("OPENHARNESS_WEB_PROXY", "http://proxy.example.com:7890")
    monkeypatch.setattr(httpx, "AsyncClient", RedirectClient)

    with pytest.raises(ValueError, match="non-public"):
        await fetch_public_http_response("https://example.com/")


def _fake_dns(monkeypatch, answers: dict[str, list[list[str]]]) -> list[str]:
    """Answer lookups for the given hosts in turn, repeating the last answer."""
    real_getaddrinfo = socket.getaddrinfo
    lookups: list[str] = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        name = host.decode("ascii") if isinstance(host, bytes) else host
        if name not in answers:
            return real_getaddrinfo(host, port, *args, **kwargs)
        lookups.append(name)
        remaining = answers[name]
        ips = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (ip, port, 0, 0) if ":" in ip else (ip, port),
            )
            for ip in ips
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return lookups


@pytest.fixture
def sent_requests(monkeypatch) -> list[httpx.Request]:
    """Record requests at the point where httpx would open a connection."""
    requests: list[httpx.Request] = []

    async def record(self, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://next.example.com/final"})
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", record)
    return requests


@pytest.fixture
def loopback_server(monkeypatch):
    """Serve requests on 127.0.0.1 and declare that address as synthetic DNS."""
    seen: list[tuple[str, str, int]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            seen.append((self.headers["Host"], self.path, self.client_address[1]))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header(
                    "Location", f"http://next.example.com:{self.server.server_port}/final"
                )
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("OPENHARNESS_WEB_RESOLUTION_MODE", "synthetic_dns")
    monkeypatch.setenv("OPENHARNESS_WEB_SYNTHETIC_DNS_CIDRS", "127.0.0.1/32")
    yield server.server_port, seen
    server.shutdown()
    server.server_close()


@pytest.mark.asyncio
async def test_fetch_public_http_response_connects_to_the_checked_address(
    monkeypatch, sent_requests
):
    lookups = _fake_dns(monkeypatch, {"rebind.example.com": [["93.184.216.34"], ["127.0.0.1"]]})

    response = await fetch_public_http_response("https://rebind.example.com:8443/page?a=1")

    assert lookups == ["rebind.example.com"]
    assert [str(request.url) for request in sent_requests] == ["https://93.184.216.34:8443/page?a=1"]
    assert sent_requests[0].headers["Host"] == "rebind.example.com:8443"
    assert sent_requests[0].extensions["sni_hostname"] == "rebind.example.com"
    assert str(response.url) == "https://rebind.example.com:8443/page?a=1"


@pytest.mark.asyncio
async def test_fetch_public_http_response_pins_each_redirect_hop(monkeypatch, sent_requests):
    lookups = _fake_dns(
        monkeypatch,
        {
            "example.com": [["93.184.216.34"], ["127.0.0.1"]],
            "next.example.com": [["2606:4700::1111"], ["::1"]],
        },
    )

    response = await fetch_public_http_response("https://example.com/redirect")

    assert lookups == ["example.com", "next.example.com"]
    assert [str(request.url) for request in sent_requests] == [
        "https://93.184.216.34/redirect",
        "https://[2606:4700::1111]/final",
    ]
    assert sent_requests[1].headers["Host"] == "next.example.com"
    assert sent_requests[1].extensions["sni_hostname"] == "next.example.com"
    assert str(response.url) == "https://next.example.com/final"


@pytest.mark.asyncio
async def test_fetch_public_http_response_resolves_the_name_it_sends(monkeypatch, sent_requests):
    # Python's own IDNA codec would look up fass.example.com instead.
    lookups = _fake_dns(monkeypatch, {"xn--fa-hia.example.com": [["93.184.216.34"]]})

    await fetch_public_http_response("https://fa\u00df.example.com/")

    assert lookups == ["xn--fa-hia.example.com"]
    assert sent_requests[0].headers["Host"] == "xn--fa-hia.example.com"


@pytest.mark.asyncio
async def test_fetch_public_http_response_tries_the_next_checked_address(
    monkeypatch, loopback_server
):
    port, seen = loopback_server
    monkeypatch.setenv("OPENHARNESS_WEB_SYNTHETIC_DNS_CIDRS", "127.0.0.1/32,::1/128")
    lookups = _fake_dns(monkeypatch, {"example.com": [["::1", "127.0.0.1"], ["10.0.0.1"]]})

    response = await fetch_public_http_response(f"http://example.com:{port}/")

    assert response.text == "ok"
    assert lookups == ["example.com"]
    assert [host for host, _, _ in seen] == [f"example.com:{port}"]


@pytest.mark.asyncio
async def test_fetch_public_http_response_does_not_share_connections_between_hosts(
    monkeypatch, loopback_server
):
    port, seen = loopback_server
    _fake_dns(monkeypatch, {"example.com": [["127.0.0.1"]], "next.example.com": [["127.0.0.1"]]})

    response = await fetch_public_http_response(f"http://example.com:{port}/redirect")

    assert response.text == "ok"
    assert [host for host, _, _ in seen] == [f"example.com:{port}", f"next.example.com:{port}"]
    assert seen[0][2] != seen[1][2]
