"""Token-Bindung: nur Tokens der erlaubten OIDC-Clients kommen durch."""
from __future__ import annotations

import importlib
from urllib.parse import parse_qs

import httpx
import pytest
from starlette.testclient import TestClient

from mcp_server.oidc_guard import (
    allowed_client_ids,
    check_introspection,
    looks_like_non_access_token,
)

srv = importlib.import_module("mcp_server.server")

OWN = frozenset({"own-mcp"})
REAL_ASYNC_CLIENT = httpx.AsyncClient


def test_default_is_own_client_only():
    assert allowed_client_ids("own-mcp") == OWN
    assert allowed_client_ids("own-mcp", " ") == OWN


def test_explicit_list_replaces_default():
    assert allowed_client_ids("own-mcp", "a, b,,") == frozenset({"a", "b"})


@pytest.mark.parametrize(
    "data",
    [
        {"active": True, "client_id": "other-app"},  # foreign client
        {"active": True},  # field missing
        {"active": True, "client_id": ""},
        {"active": True, "client_id": ["own-mcp"]},  # wrong type
        {"active": False, "client_id": "own-mcp"},
        {"active": "true", "client_id": "own-mcp"},  # not a real boolean
        {"active": True, "client_id": "own-mcp", "token_use": "refresh_token"},
        ["active"],
        None,
    ],
)
def test_denied(data):
    ok, _ = check_introspection(data, OWN)
    assert ok is False


def test_own_client_accepted():
    assert check_introspection({"active": True, "client_id": "own-mcp"}, OWN) == (True, "ok")
    ok, _ = check_introspection(
        {"active": True, "client_id": "own-mcp", "token_use": "access_token"}, OWN
    )
    assert ok is True


def test_empty_allow_list_denies():
    ok, _ = check_introspection({"active": True, "client_id": "own-mcp"}, frozenset())
    assert ok is False


def test_refresh_token_prefix():
    assert looks_like_non_access_token("authelia_rt_abc")
    assert not looks_like_non_access_token("authelia_at_abc")


# --- wiring: the HTTP gate really uses the check -------------------------------

ISSUER = {
    "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
    "tok-foreign": (200, {"active": True, "client_id": "photo-app"}),
    "tok-nofield": (200, {"active": True}),
    "tok-inactive": (200, {"active": False}),
    "tok-error": (500, {"active": True, "client_id": "own-mcp"}),
}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
HEADERS = {"Accept": "application/json, text/event-stream"}


def _configure(monkeypatch, *, key):
    monkeypatch.setattr(srv, "MCP_API_KEY", key)
    monkeypatch.setattr(srv, "OIDC_INTROSPECTION_URL", "https://issuer.example/introspect")
    monkeypatch.setattr(srv, "OIDC_CLIENT_ID", "own-mcp")
    monkeypatch.setattr(srv, "OIDC_CLIENT_SECRET", "s3cret")
    monkeypatch.setattr(srv, "OIDC_ALLOWED_CLIENTS", allowed_client_ids("own-mcp"), raising=False)
    # A session manager can only be run once, so every test client needs its own.
    monkeypatch.setattr(srv, "session_manager", srv.StreamableHTTPSessionManager(
        app=srv.server, stateless=True, json_response=True))


def _fake_issuer(monkeypatch):
    seen: list[dict] = []

    def handler(request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        seen.append(form)
        status, body = ISSUER[form["token"]]
        return httpx.Response(status, json=body)

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(srv.httpx, "AsyncClient", factory)
    return seen


def _call(client, token):
    return client.post("/mcp", json=LIST, headers={**HEADERS, "Authorization": f"Bearer {token}"})


@pytest.mark.parametrize("key", ["static-key-for-tests", ""])
def test_http_gate(monkeypatch, key):
    _configure(monkeypatch, key=key)
    seen = _fake_issuer(monkeypatch)
    with TestClient(srv.app) as client:
        assert _call(client, "tok-own").status_code == 200
        if key:
            assert _call(client, key).status_code == 200
        for bad in ("tok-foreign", "tok-nofield", "tok-inactive", "tok-error"):
            assert _call(client, bad).status_code == 401, bad
        # refresh tokens never reach the issuer
        before = len(seen)
        assert _call(client, "authelia_rt_xyz").status_code == 401
        assert len(seen) == before
        # no header and empty bearer never authenticate, even with an empty key
        assert client.post("/mcp", json=LIST, headers=HEADERS).status_code == 401
        assert _call(client, "").status_code == 401
        assert len(seen) == before
    assert all(d.get("token_type_hint") == "access_token" for d in seen)


@pytest.mark.parametrize("missing", ["OIDC_INTROSPECTION_URL", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"])
def test_refuses_to_start_without_auth(monkeypatch, missing):
    _configure(monkeypatch, key="")
    monkeypatch.setattr(srv, missing, "")
    with pytest.raises(RuntimeError):
        with TestClient(srv.app):
            pass
