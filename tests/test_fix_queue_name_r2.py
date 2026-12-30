"""apuq #94 r2 (ceo ruling 14:0xZ 2026-11-29, bagent-first boundary probe at ae6e53dc).

At ae6e53dc queue_problem also refused a run of 48 or more token characters, so a 128-character queue "ab-ab-...ab"
(valid before #94) was refused 422. The refusal log stores a queue name as given (refusals.py), so the clause gave
queues no traceability and only refused names users could make before: a regression. Ruling: a queue name is QUEUE
fullmatch, 1 to 128, not "." or ".."; no 48-run clause. Identities keep it (equal to refusals.safe_identity).
"""

from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient

from apuq import SQLiteStore
from apuq.http import create_app

OWNER, OTOKEN = "owner-q", "o" * 48
LONG = ("ab-" * 43)[:128]            # 128 characters, every one a token character: a 128-run
ACCEPTED = [LONG, "a" * 48, "x" + "Y" * 50, "K" * 128]
REFUSED = ["a\n", ".", "..", "q" * 129]  # known-negatives: refused at ae6e53dc and at the head


@pytest.fixture
def client(tmp_path):
    db = str(tmp_path / "apuq.db")
    c = TestClient(create_app(db, {hashlib.sha256(OTOKEN.encode()).hexdigest(): OWNER}), raise_server_exceptions=False)
    c.headers["Authorization"] = f"Bearer {OTOKEN}"
    c.db = db
    return c


def test_the_probe_name_is_128_token_characters():
    assert len(LONG) == 128 and set(LONG) == {"a", "b", "-"}


@pytest.mark.parametrize("name", ACCEPTED)
def test_a_queue_name_with_a_48_run_is_created_and_reachable_by_ref(client, name):
    r = client.post("/queues", json={"name": name})
    assert r.status_code == 201, (len(name), r.status_code, r.text[:200])
    add = client.post("/queues/%s/goals" % name, json={"goal": "g", "acceptance": [{"check": "c", "known_negative": True}]})
    assert add.status_code == 201, add.text[:200]
    assert client.get("/goals/%s:1" % name).status_code == 200
    assert SQLiteStore(client.db).get_queue(name) is not None  # read back at the store


@pytest.mark.parametrize("name", REFUSED)
def test_known_negative_queue_names_are_still_refused(client, name):
    assert client.post("/queues", json={"name": name}).status_code == 422, repr(name)
    assert SQLiteStore(client.db).get_queue(name) is None


def test_known_negative_the_same_128_run_as_an_identity_is_refused(client):
    assert client.post("/queues", json={"name": "pq"}).status_code == 201
    r = client.post("/queues/pq/credentials", json={"identity": LONG, "rights": ["view"]})
    assert r.status_code == 422, (r.status_code, r.text[:200])
    assert client.get("/queues/pq/credentials").json()["credentials"] == []


# r2 opens 48-run queue names, so the refusal log must keep their name too. core.record_refusal kept a refusal's
# queue only when safe_identity(queue) was not "[redacted]", i.e. the identity rule with its 48-run clause, so a
# stranger's 403 on such a queue was stored with queue NULL and its owner could not read it (secrev #94 NIT-2).
@pytest.mark.parametrize("op", ["write", "claim"])
@pytest.mark.parametrize("name", [LONG, "a" * 48, "pq"])   # "pq": control, recorded before the fix too
def test_a_refusal_on_a_valid_queue_is_recorded_under_its_name(tmp_path, name, op):
    from apuq import APUQ
    from apuq.errors import APUQError
    q = APUQ(SQLiteStore(str(tmp_path / "apuq.db")))
    q.create_queue(name, OWNER)
    with pytest.raises(APUQError):
        if op == "write":   # a stranger's write (enqueue) is refused 403
            q.add_goal("stranger", name, "g", acceptance=[{"check": "c", "known_negative": True}])
        else:
            q.claim_next("stranger", name)
    rows = q.refusal_rows(OWNER, name)
    assert [(r["queue"], r["identity"], r["code"]) for r in rows] == [(name, "stranger", 403)], rows
