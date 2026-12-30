"""apuq #96 CSO r3 BLOCKING 1 (seeds/cso/2026-11-29-apuq-96-r3-cso.md): a caller int has no size bound.

The allow-list called errors.py ``this call presented {presented}`` and core.py ``wip must be at most ...: {wip!r}``
safe because the value is an "int". An int is not bounded: claim_generation=10**60 or wip=10**60 is 61 digits, and
an all-digit bearer fits names.TOKEN_RUN, so the whole value came back in the 409 or 422 body. Rows: HTTP transition,
input and commit, MCP heartbeat (StaleClaim), and HTTP POST /queues (wip). The controls show that a small generation
is still named (``presented 7``).
"""

from __future__ import annotations

import hashlib
import json
import secrets

import pytest

from conftest import OWNER, WORKER, acc

B = 10**60                                   # 61 digits
SEEN = str(B)[:48]                           # any 48-run of it is the leak


@pytest.fixture
def api(tmp_path, clock):
    from fastapi.testclient import TestClient
    from apuq.http import create_app
    tokens = {i: secrets.token_urlsafe(48) for i in (OWNER, WORKER)}
    app = create_app(str(tmp_path / "h.db"), {hashlib.sha256(t.encode()).hexdigest(): i for i, t in tokens.items()},
                     clock=clock)
    c = TestClient(app)
    c.auth_as = lambda i: {"Authorization": f"Bearer {tokens[i]}"}
    O = c.auth_as(OWNER)
    c.post("/queues", json={"name": "Q", "apu_type": "w", "protocol": "conversation"}, headers=O).raise_for_status()
    c.post("/queues/Q/grants", json={"principal": WORKER, "right": "write"}, headers=O).raise_for_status()
    c.post("/queues/Q/conversations", headers=O,
           json={"id": "c", "objective": "o", "instructions": "i", "context": {"doc": "d"}}).raise_for_status()
    r = c.post("/queues/Q/goals", headers=O, json={"goal": "t", "acceptance": acc(),
                                                  "conversation": "Q:c", "context_refs": ["doc"]})
    r.raise_for_status()
    c.ref = r.json()["ref"]
    claimed = c.post(f"/goals/{c.ref}/claim", headers=c.auth_as(WORKER))
    assert claimed.status_code == 200 and claimed.json()["claim_generation"] == 1, "claim refused"
    return c


def _stale_bodies(api, generation):
    W = api.auth_as(WORKER)
    return {
        "transition": api.post(f"/goals/{api.ref}/transition", headers=W,
                               json={"action": "heartbeat", "claim_generation": generation}),
        "input": api.get(f"/goals/{api.ref}/input", headers=W, params={"claim_generation": str(generation)}),
        "commit": api.post(f"/goals/{api.ref}/commit", headers=W,
                           json={"commit_id": "k", "claim_generation": generation, "expected_revision": 0,
                                 "response": "r"}),
    }


def test_http_stale_claim_does_not_echo_an_unbounded_generation(api):
    bodies = _stale_bodies(api, B)
    assert {k: r.status_code for k, r in bodies.items() if r.status_code not in (409, 422)} == {}, "not refused"
    assert [k for k, r in bodies.items() if SEEN in r.text] == [], "these rows echo the generation"


def test_control_http_stale_claim_still_names_a_small_generation(api):
    for label, r in _stale_bodies(api, 7).items():
        assert r.status_code == 409 and "presented 7" in r.text, (label, r.status_code, r.text[:200])


def test_http_queue_wip_does_not_echo_an_unbounded_int(api):
    r = api.post("/queues", json={"name": "Q2", "apu_type": "w", "wip": B}, headers=api.auth_as(OWNER))
    assert r.status_code == 422 and SEEN not in r.text, r.status_code


def test_control_http_queue_small_wip_is_created(api):
    r = api.post("/queues", json={"name": "Q3", "apu_type": "w", "wip": 7}, headers=api.auth_as(OWNER))
    assert r.status_code in (200, 201), r.status_code


def _mcp_heartbeat(db, tmp_path, generation):
    pytest.importorskip("mcp")
    from apuq import APUQ, SQLiteStore
    from apuq.mcp_server import LocalTools
    q = APUQ(SQLiteStore(db))                # LocalTools runs on the real clock, so claim on a real-clock APUQ
    q.create_queue("Q", OWNER, apu_type="w")
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "t", acceptance=acc()).ref)
    token = secrets.token_urlsafe(48)
    reg, cred = tmp_path / "h.json", tmp_path / "c.token"
    reg.write_text(json.dumps({"version": 1, "identities": {WORKER: hashlib.sha256(token.encode()).hexdigest()}}))
    cred.write_text(token)
    cred.chmod(0o600)
    r = LocalTools(db, str(reg), str(cred)).call("heartbeat", {"ref": g.ref, "claim_generation": generation})
    assert r.isError, "stale heartbeat accepted"
    return json.dumps(r.structuredContent) + "".join(getattr(c, "text", "") for c in r.content)


def test_mcp_heartbeat_does_not_echo_an_unbounded_generation(db, tmp_path):
    assert SEEN not in _mcp_heartbeat(db, tmp_path, B)


def test_control_mcp_heartbeat_still_names_a_small_generation(db, tmp_path):
    assert "presented 7" in _mcp_heartbeat(db, tmp_path, 7)
