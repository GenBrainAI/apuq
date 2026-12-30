"""A stale heartbeat, release, block or usage report is a refusal like a stale commit (D-2026-10-21-store-errors).

Follow-up to apuq #91: those four worker moves answered 409 StaleClaim but left no row at
GET /queues/{q}/refusals (README "Not recorded" list). And a commit's 409 RevisionConflict was
recorded with the catch-all reason operation_refused instead of its own.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3

import pytest

from conftest import OWNER, WORKER, acc

KEYS = {"at", "code", "identity", "op", "queue", "reason", "seq"}
MOVES = {  # op -> extra transition fields
    "heartbeat": {},
    "release": {"note": "secret-shaped note 9c1d"},
    "block": {"kind": "money", "note": "secret-shaped note 9c1d"},
    "usage": {"tokens": 5},
}


def make_api(tmp_path, clock, conversation):
    from fastapi.testclient import TestClient
    from apuq.http import create_app
    tokens = {i: secrets.token_urlsafe(48) for i in (OWNER, WORKER)}
    db = tmp_path / "h.db"
    app = create_app(str(db), {hashlib.sha256(t.encode()).hexdigest(): i for i, t in tokens.items()}, clock=clock)
    c = TestClient(app)
    c.auth_as = lambda i: {"Authorization": f"Bearer {tokens[i]}"}
    c.tokens, c.db = tokens, db
    O = c.auth_as(OWNER)
    c.post("/queues", json={"name": "Q", "apu_type": "w", "protocol": "conversation" if conversation else "goals"}, headers=O).raise_for_status()
    c.post("/queues/Q/grants", json={"principal": WORKER, "right": "write"}, headers=O).raise_for_status()
    goal = {"goal": "a task", "acceptance": acc()}
    if conversation:
        c.post("/queues/Q/conversations", headers=O,
               json={"id": "c", "objective": "o", "instructions": "i", "context": {"doc": "d"}}).raise_for_status()
        goal.update(conversation="Q:c", context_refs=["doc"])
    r = c.post("/queues/Q/goals", headers=O, json=goal)
    r.raise_for_status()
    c.ref = r.json()["ref"]
    claimed = c.post(f"/goals/{c.ref}/claim", headers=c.auth_as(WORKER))
    assert claimed.status_code == 200, "claim refused"
    assert claimed.json()["claim_generation"] == 1, "unexpected claim generation"
    return c


@pytest.fixture(params=[False, True], ids=["plain", "conversation"])
def api(request, tmp_path, clock):
    return make_api(tmp_path, clock, request.param)


def move(api, op, generation):
    return api.post(f"/goals/{api.ref}/transition", headers=api.auth_as(WORKER),
                    json={"action": op, "claim_generation": generation, **MOVES[op]})


def refusals(api):
    r = api.get("/queues/Q/refusals", headers=api.auth_as(OWNER))
    assert r.status_code == 200, "refusals read failed"
    assert "refusals" in r.json(), "refusals field missing"
    return r.json()["refusals"]


def stored(api):
    with sqlite3.connect(f"file:{api.db}?mode=ro", uri=True) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("SELECT * FROM refusals ORDER BY seq")]


@pytest.mark.parametrize("op", sorted(MOVES))
def test_stale_worker_move_is_409_and_reads_back_as_one_stale_claim_refusal(api, op):
    before = api.get(f"/goals/{api.ref}", headers=api.auth_as(OWNER)).json()
    r = move(api, op, 0)
    assert r.status_code == 409, "stale move not refused"
    assert r.json()["error"] == "StaleClaim", "wrong refusal type"
    rows = refusals(api)                                      # the reader's path
    assert [(x["op"], x["code"], x["reason"], x["identity"], x["queue"]) for x in rows] == \
        [(op, 409, "stale_claim", WORKER, "Q")], "stale move left no single stale_claim record"
    assert all(set(x) == KEYS for x in rows), "refusal keys differ from the other refusals"
    assert [(x["op"], x["reason"]) for x in stored(api)] == [(op, "stale_claim")], "store row missing"
    text = json.dumps(rows) + json.dumps(stored(api))
    assert "secret-shaped" not in text, "refusal record carries the request body"
    assert not any(t in text for t in api.tokens.values()), "refusal record carries a bearer"
    after = api.get(f"/goals/{api.ref}", headers=api.auth_as(OWNER)).json()
    assert (after["state"], after["version"]) == (before["state"], before["version"]), "stale move changed the goal"


@pytest.mark.parametrize("op", sorted(MOVES))
def test_known_negative_right_generation_move_writes_no_refusal(api, op):
    r = move(api, op, 1)
    assert r.status_code == 200, "current move refused"
    assert refusals(api) == [], "a successful move wrote a refusal"
    assert stored(api) == [], "a successful move wrote a refusal row"


def test_revision_conflict_records_its_own_reason(tmp_path, clock):
    api = make_api(tmp_path, clock, True)
    r = api.post(f"/goals/{api.ref}/commit", headers=api.auth_as(WORKER),
                 json={"commit_id": "e1", "claim_generation": 1, "expected_revision": 7,
                       "response": "secret-shaped response 4b2e"})
    assert r.status_code == 409, "revision conflict not refused"
    assert r.json()["error"] == "RevisionConflict", "wrong refusal type"
    assert [(x["op"], x["code"], x["reason"]) for x in refusals(api)] == \
        [("commit", 409, "revision_conflict")], "revision conflict recorded under the catch-all reason"
    assert "secret-shaped" not in json.dumps(stored(api)), "refusal record carries the commit body"
