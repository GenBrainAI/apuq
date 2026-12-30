"""A 409 StaleClaim on /goals/{ref}/commit is a refusal like every other worker move (D-2026-10-21-store-errors).

Found by bagent-first on Linux (APU b8daa5fd + apuq 4d958db2, row U-A15k): a commit with an old
claim_generation answered 409 StaleClaim, but GET /queues/{q}/refusals and the store's refusals
table held nothing for it, while the 403s on the same run each left a record.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3

import pytest

from conftest import OWNER, WORKER, acc

KEYS = {"at", "code", "identity", "op", "queue", "reason", "seq"}


@pytest.fixture
def api(tmp_path, clock):
    from fastapi.testclient import TestClient
    from apuq.http import create_app
    tokens = {i: secrets.token_urlsafe(48) for i in (OWNER, WORKER)}
    db = tmp_path / "h.db"
    app = create_app(str(db), {hashlib.sha256(t.encode()).hexdigest(): i for i, t in tokens.items()}, clock=clock)
    c = TestClient(app)
    c.auth_as = lambda i: {"Authorization": f"Bearer {tokens[i]}"}
    c.tokens, c.db = tokens, db
    O = c.auth_as(OWNER)
    c.post("/queues", json={"name": "Q", "apu_type": "w", "protocol": "conversation"}, headers=O).raise_for_status()
    c.post("/queues/Q/grants", json={"principal": WORKER, "right": "write"}, headers=O).raise_for_status()
    c.post("/queues/Q/conversations", headers=O,
           json={"id": "c", "objective": "o", "instructions": "i", "context": {"doc": "d"}}).raise_for_status()
    r = c.post("/queues/Q/goals", headers=O, json={"goal": "conversation task", "acceptance": acc(),
                                                  "conversation": "Q:c", "context_refs": ["doc"]})
    r.raise_for_status()
    c.ref = r.json()["ref"]
    claimed = c.post(f"/goals/{c.ref}/claim", headers=c.auth_as(WORKER))
    assert claimed.status_code == 200, "claim refused"
    assert claimed.json()["claim_generation"] == 1, "unexpected claim generation"
    return c


def commit(api, generation, commit_id):
    return api.post(f"/goals/{api.ref}/commit", headers=api.auth_as(WORKER),
                    json={"commit_id": commit_id, "claim_generation": generation, "expected_revision": 0,
                          "response": "secret-shaped response body 7f3a"})


def refusals(api):
    r = api.get("/queues/Q/refusals", headers=api.auth_as(OWNER))
    assert r.status_code == 200, "refusals read failed"
    assert "refusals" in r.json(), "refusals field missing"
    return r.json()["refusals"]


def stored(api):
    with sqlite3.connect(f"file:{api.db}?mode=ro", uri=True) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("SELECT * FROM refusals ORDER BY seq")]


def test_stale_commit_is_409_and_reads_back_as_a_stale_claim_refusal(api):
    r = commit(api, 0, "late")
    assert r.status_code == 409, "stale commit not refused"
    assert r.json()["error"] == "StaleClaim", "wrong refusal type"
    rows = refusals(api)                                      # the reader's path
    assert [(x["op"], x["code"], x["reason"], x["identity"], x["queue"]) for x in rows] == \
        [("commit", 409, "stale_claim", WORKER, "Q")], "stale commit left no refusal record"
    assert all(set(x) == KEYS for x in rows), "refusal keys differ from the other refusals"
    assert [(x["op"], x["reason"]) for x in stored(api)] == [("commit", "stale_claim")], "store row missing"
    text = json.dumps(rows) + json.dumps(stored(api))
    assert "secret-shaped" not in text, "refusal record carries the commit body"
    assert "late" not in text, "refusal record carries the commit id"
    assert not any(t in text for t in api.tokens.values()), "refusal record carries a bearer"
    # The goal itself is untouched: no execution was published.
    log = api.get(f"/goals/{api.ref}/log", headers=api.auth_as(OWNER)).json()["log"]
    assert not [e for e in log if e["event"] == "execution_committed"], "stale commit was published"


def test_known_negative_right_generation_commits_and_writes_no_refusal(api):
    r = commit(api, 1, "e1")
    assert r.status_code == 200, "current commit refused"
    assert refusals(api) == [], "a successful commit wrote a refusal"
    assert stored(api) == [], "a successful commit wrote a refusal row"
