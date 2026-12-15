"""Streamable HTTP authentication: a bearer token is required off loopback, and the
server refuses to start without one."""

from __future__ import annotations

import anyio
import pytest

from stoplog import mcp_server
from stoplog.mcp_server import (
    BearerAuth,
    HTTPAuthError,
    build_http_app,
    http_token,
    is_loopback,
)

TOKEN = "t" * 40


@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.9.1", "localhost", "LOCALHOST", "::1", "[::1]"])
def test_loopback_hosts(host):
    assert is_loopback(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.0.0.5", "192.168.1.2", "example.com", "localhost.evil.com", ""])
def test_non_loopback_hosts(host):
    assert not is_loopback(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.0.0.5", "my-host.internal"])
def test_public_bind_without_token_refuses(host):
    with pytest.raises(HTTPAuthError, match="STOPLOG_HTTP_TOKEN"):
        http_token(host, {})


def test_blank_token_counts_as_missing():
    with pytest.raises(HTTPAuthError):
        http_token("0.0.0.0", {"STOPLOG_HTTP_TOKEN": "   "})


@pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1"])
def test_short_token_refuses(host):
    with pytest.raises(HTTPAuthError, match="at least 32"):
        http_token(host, {"STOPLOG_HTTP_TOKEN": "short"})


def test_loopback_without_token_is_allowed():
    assert http_token("127.0.0.1", {}) is None


def test_token_is_required_on_loopback_when_set():
    assert http_token("127.0.0.1", {"STOPLOG_HTTP_TOKEN": TOKEN}) == TOKEN
    assert http_token("0.0.0.0", {"STOPLOG_HTTP_TOKEN": TOKEN}) == TOKEN


def test_serve_refuses_before_loading_policy_or_adapter(monkeypatch):
    monkeypatch.delenv("STOPLOG_HTTP_TOKEN", raising=False)

    def boom(*_a, **_k):
        raise AssertionError("policy or adapter loaded before the auth check")

    monkeypatch.setattr("stoplog.policy.load_policy", boom)
    monkeypatch.setattr("stoplog.config.load_connection", boom)
    with pytest.raises(HTTPAuthError):
        mcp_server.serve(None, transport="streamable-http", host="0.0.0.0")


class _Recorder:
    def __init__(self):
        self.called = False

    async def __call__(self, scope, receive, send):
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _request(app, headers, scope_type="http"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {"type": scope_type, "method": "POST", "path": "/mcp", "headers": headers}
    anyio.run(app, scope, receive, send)
    return sent


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"authorization", b"Bearer wrong")],
        [(b"authorization", f"Basic {TOKEN}".encode())],
        [(b"authorization", f"bearer{TOKEN}".encode())],
        [(b"authorization", f"Bearer {TOKEN}x".encode())],
        [(b"x-authorization", f"Bearer {TOKEN}".encode())],
    ],
)
def test_bad_or_missing_token_gets_401_and_never_reaches_the_app(headers):
    inner = _Recorder()
    sent = _request(BearerAuth(inner, TOKEN), headers)
    assert sent[0]["status"] == 401
    assert (b"www-authenticate", b'Bearer realm="stoplog"') in sent[0]["headers"]
    assert not inner.called


@pytest.mark.parametrize("name", [b"authorization", b"Authorization"])
def test_good_token_passes(name):
    inner = _Recorder()
    sent = _request(BearerAuth(inner, TOKEN), [(name, f"Bearer {TOKEN}".encode())])
    assert sent[0]["status"] == 200 and inner.called


def test_lifespan_passes_through():
    inner = _Recorder()
    _request(BearerAuth(inner, TOKEN), [], scope_type="lifespan")
    assert inner.called


def test_build_http_app_wraps_only_when_a_token_is_set(policy_factory):
    from stoplog.engine import Guard
    from stoplog.mcp_server import build_server

    from .conftest import FakeAdapter

    server = build_server(Guard(policy_factory(), FakeAdapter()))
    assert isinstance(build_http_app(server, host="0.0.0.0", environ={"STOPLOG_HTTP_TOKEN": TOKEN}), BearerAuth)
    assert not isinstance(build_http_app(server, host="127.0.0.1", environ={}), BearerAuth)
    with pytest.raises(HTTPAuthError):
        build_http_app(server, host="0.0.0.0", environ={})


_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}


@pytest.mark.parametrize(
    "host,own",
    [
        ("127.0.0.1", "127.0.0.1"),
        ("localhost", "localhost"),
        ("::1", "[::1]"),
        ("[::1]", "[::1]"),
        ("127.0.0.2", "127.0.0.2"),
        ("127.1.2.3", "127.1.2.3"),
        ("LOCALHOST", "localhost"),
    ],
)
def test_tokenless_loopback_refuses_dns_rebinding(policy_factory, host, own):
    """Found 2026-12-14: without a token, the MCP SDK checked Host and Origin only for
    the exact strings 127.0.0.1, localhost and ::1. Bound to any other loopback spelling,
    a web page in the user's browser could rebind its own name to that address and run
    queries. Every tokenless bind now checks Host and Origin."""
    from starlette.testclient import TestClient

    from stoplog.engine import Guard
    from stoplog.mcp_server import build_server

    from .conftest import FakeAdapter

    accept = {"Accept": "application/json, text/event-stream"}
    server = build_server(Guard(policy_factory(), FakeAdapter()), agent_id="a")
    app = build_http_app(server, host=host, environ={})
    with TestClient(app, base_url="http://attacker.example:8765") as c:
        r = c.post("/mcp", json=_INIT, headers={**accept, "Origin": "http://attacker.example:8765"})
        assert r.status_code == 421
    server = build_server(Guard(policy_factory(), FakeAdapter()), agent_id="a")
    app = build_http_app(server, host=host, environ={})
    with TestClient(app, base_url=f"http://{own}:8765") as c:
        assert c.post("/mcp", json=_INIT, headers=accept).status_code == 200
