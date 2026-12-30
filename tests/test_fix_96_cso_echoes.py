"""apuq #96 CSO-CHANGES B1/B2 (seeds/cso/2026-11-29-apuq-96-cso.md): two messages still echoed a caller value raw.

B1, guards.py:81 ``unknown guard predicate: {name}``: a guard ``B + "(x)"`` passes CALL, so the 64-character name came
back whole (the earlier guard row fed B without ``(`` and stopped at :77). B2, core.py:282 ``verifier {verifier} must
not be the assignee {assignee}``: assignee == verifier == B put B in the body twice. Both now go through
names.shown(). The control rows show a short value is still named.
"""

from __future__ import annotations

import hashlib
import json
import secrets

import pytest

from apuq import guards
from apuq.errors import APUQError
from apuq.mcp_server import LocalTools
from conftest import OWNER, acc, http_queue

BEARER = "Ab" * 32                          # 64 token characters
SEEN = BEARER[:48]                          # any 48-run of it is the leak


def core_messages(q, value):
    out = {}
    for label, call in {"guard:81": lambda: guards.parse(value + "(x)"),
                        "verifier:282": lambda: q.add_goal(OWNER, "Q", "x", acceptance=acc(),
                                                           assignee=value, verifier=value)}.items():
        with pytest.raises(APUQError) as caught:
            call()
        out[label] = str(caught.value)          # the HTTP "detail" and the MCP error_data "detail"
    return out


def test_core_messages_do_not_echo_a_bearer(q):
    for label, text in core_messages(q, BEARER).items():
        assert SEEN not in text, label


def test_control_core_messages_still_show_a_short_value(q):
    for label, text in core_messages(q, "zz").items():
        assert "zz" in text, (label, text)


def _bodies(server, queue, value):
    http_queue(server, queue)
    with server.client(OWNER) as c:
        return {"guard": c.post(f"/queues/{queue}/goals",
                                json={"goal": "x", "acceptance": acc(), "guard": [value + "(x)"]}),
                "verifier": c.post(f"/queues/{queue}/goals",
                                   json={"goal": "x", "acceptance": acc(), "assignee": value, "verifier": value})}


def test_http_error_bodies_do_not_echo_a_bearer(server):
    for label, r in _bodies(server, "F1", BEARER).items():
        assert r.status_code == 422 and SEEN not in r.text, (label, r.status_code)


def test_control_http_still_names_a_short_value(server):
    for label, r in _bodies(server, "F2", "zz").items():
        assert r.status_code == 422 and "zz" in r.text, (label, r.text)


@pytest.fixture
def owner_tools(q, db, tmp_path):
    token = secrets.token_urlsafe(48)
    registry = tmp_path / "hashes.json"
    credential = tmp_path / "caller.token"
    registry.write_text(json.dumps({"version": 1, "identities": {OWNER: hashlib.sha256(token.encode()).hexdigest()}}))
    credential.write_text(token)
    credential.chmod(0o600)
    return LocalTools(db, str(registry), str(credential))


def _mcp_verifier(tools, value):
    r = tools.call("enqueue", {"queue": "Q", "goal": "x", "acceptance": acc(), "assignee": value, "verifier": value})
    assert r.isError and r.structuredContent["status"] == 422, r.structuredContent
    return json.dumps(r.structuredContent) + "".join(getattr(c, "text", "") for c in r.content)


def test_mcp_error_data_does_not_echo_a_bearer(owner_tools):
    assert SEEN not in _mcp_verifier(owner_tools, BEARER)


def test_control_mcp_error_data_still_names_a_short_value(owner_tools):
    assert "zz" in _mcp_verifier(owner_tools, "zz")
