"""task-ab8647cd, security-check peer NIT on ad204593: the MCP missing_grant body redacts queue and principal as HTTP
does, and the principal redaction is asserted on both surfaces (the HTTP mutant that drops it survived)."""

from __future__ import annotations

import hashlib

from fastapi.testclient import TestClient

from apuq.errors import MissingGrant
from apuq.http import create_app
from apuq.mcp_server import LocalTools

BEARER = "Ab" * 32                          # 64 token characters


def test_mcp_missing_grant_redacts_queue_and_principal():
    grant = LocalTools.error_data(MissingGrant("view", BEARER, BEARER))["missing_grant"]
    assert grant == {"right": "view", "queue": "[redacted]", "principal": "[redacted]"}, grant


def test_control_mcp_missing_grant_keeps_ordinary_values():
    grant = LocalTools.error_data(MissingGrant("view", "pq", "w"))["missing_grant"]
    assert grant == {"right": "view", "queue": "pq", "principal": "w"}, grant


def _http_grant(tmp_path, queue, principal):
    app = create_app(str(tmp_path / "apuq.db"), {hashlib.sha256(b"o" * 48).hexdigest(): "owner-q"})

    def boom():
        raise MissingGrant("view", queue, principal)
    app.add_api_route("/_boom", boom)
    r = TestClient(app, raise_server_exceptions=False).get("/_boom")
    assert r.status_code == 403, (r.status_code, r.text)
    return r.json()["missing_grant"]


def test_http_missing_grant_redacts_the_principal(tmp_path):
    grant = _http_grant(tmp_path, "pq", BEARER)
    assert grant["principal"] == "[redacted]" and grant["queue"] == "pq", grant


def test_control_http_missing_grant_keeps_an_ordinary_principal(tmp_path):
    assert _http_grant(tmp_path, "pq", "w")["principal"] == "w"
