"""A lone UTF-16 surrogate is refused before any write, and a row that already holds one is still served.

Cycle-4 finding lone-surrogate-poisons-reads: json.dumps escaped "\\ud800" to ASCII, so the store kept
it, but no response can be encoded as UTF-8 with it. One request from a propose-only or run-only
principal made every read of the queue answer 500 for every caller, and nothing can delete the row.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.errors import InvalidGoal
from apuq.http import create_app

OWNER, PROPOSER, WORKER, VERIFIER = "owner-q", "principal-p", "w/1", "verifier-v"
LONE = "\\ud800"  # as it travels in a JSON body: an escape json.loads turns into a lone surrogate


def token(identity: str) -> str:
    return hashlib.sha256(identity.encode()).hexdigest()[:48]


@pytest.fixture
def served(tmp_path):
    db = str(tmp_path / "apuq.db")
    app = create_app(db, {hashlib.sha256(token(i).encode()).hexdigest(): i
                          for i in (OWNER, PROPOSER, WORKER, VERIFIER)})
    client = TestClient(app, raise_server_exceptions=False)

    def call(identity, method, url, raw=None, **kwargs):
        headers = {"Authorization": f"Bearer {token(identity)}"}
        if raw is not None:
            headers["Content-Type"] = "application/json"
            kwargs["content"] = raw.encode("ascii")
        return client.request(method, url, headers=headers, **kwargs)

    assert call(OWNER, "POST", "/queues", json={"name": "Q"}).status_code == 201
    for principal, right in ((PROPOSER, "propose"), (WORKER, "run"), (VERIFIER, "verify")):
        assert call(OWNER, "POST", "/queues/Q/grants",
                    json={"principal": principal, "right": right}).status_code == 201
    return call, db


def goal_body(check: str) -> str:
    return '{"goal":"g","acceptance":[{"check":"%s","known_negative":true}]}' % check


def test_a_lone_surrogate_in_an_acceptance_check_is_422_and_the_queue_stays_readable(served):
    call, db = served
    # control: the same request with plain text is stored and the list is served
    assert call(PROPOSER, "POST", "/queues/Q/goals", raw=goal_body("a")).status_code == 201
    assert call(OWNER, "GET", "/queues/Q/goals").status_code == 200

    r = call(PROPOSER, "POST", "/queues/Q/goals", raw=goal_body("a" + LONE))
    assert r.status_code == 422, r.text
    assert r.json()["error"] == "InvalidGoal"
    listed = call(OWNER, "GET", "/queues/Q/goals")
    assert listed.status_code == 200
    assert [g["ref"] for g in listed.json()["goals"]] == ["Q:1"]  # nothing was written
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT COUNT(*) FROM goals").fetchone() == (1,)


def in_progress(call) -> str:
    r = call(OWNER, "POST", "/queues/Q/goals", raw=goal_body("a"))
    assert r.status_code == 201
    ref = r.json()["ref"]
    assert call(WORKER, "POST", f"/goals/{ref}/claim").status_code == 200
    return ref


def test_lone_surrogate_evidence_is_422_and_the_goal_stays_in_progress(served):
    call, _ = served
    ref = in_progress(call)
    r = call(WORKER, "POST", f"/goals/{ref}/transition", raw='{"action":"evidence","evidence":"%s"}' % LONE)
    assert r.status_code == 422, r.text
    assert r.json()["error"] == "InvalidGoal"
    goal = call(OWNER, "GET", f"/goals/{ref}")
    assert (goal.status_code, goal.json()["state"], goal.json()["evidence"]) == (200, "in_progress", None)
    log = call(OWNER, "GET", f"/goals/{ref}/log")
    assert log.status_code == 200 and "evidence" not in [e["event"] for e in log.json()["log"]]
    assert call(OWNER, "GET", "/queues/Q/goals").status_code == 200

    # control: the same flow with ordinary evidence is 200 everywhere, and non-BMP text round-trips
    ok = call(WORKER, "POST", f"/goals/{ref}/transition", json={"action": "evidence", "evidence": "sha \U0001f600"})
    assert (ok.status_code, ok.json()["state"]) == (200, "testing")
    assert call(OWNER, "GET", f"/goals/{ref}").json()["evidence"] == "sha \U0001f600"
    assert call(OWNER, "GET", f"/goals/{ref}/log").status_code == 200
    assert call(VERIFIER, "POST", f"/goals/{ref}/transition", json={"action": "pass"}).status_code == 200


@pytest.fixture
def q(tmp_path):
    s = APUQ(SQLiteStore(str(tmp_path / "core.db")))
    s.create_queue("Q", OWNER, apu_type="w")
    s.grant(OWNER, "Q", VERIFIER, "verify")
    return s


ACC = [{"check": "c", "known_negative": True}]


@pytest.mark.parametrize("fields", [
    {"acceptance": [{"check": "a\ud800", "known_negative": True}]},
    {"acceptance": ACC, "guard": ["pr_merged(repo\ud800, 1)"]},
    {"acceptance": ACC, "brief": "b\udfff"},
    {"acceptance": ACC, "constraints": "\ud800"},
    {"acceptance": ACC, "assignee": "w/\ud800"},
])
def test_core_refuses_a_lone_surrogate_in_any_goal_field_and_writes_nothing(q, fields):
    with pytest.raises(InvalidGoal, match="surrogate"):
        q.add_goal(OWNER, "Q", "g", **fields)
    assert q.goals("Q") == [] and [e.event for e in q.log(queue="Q")] == ["queue_created", "grant"]
    assert q.add_goal(OWNER, "Q", "g", acceptance=ACC).ref == "Q:1"  # control


@pytest.mark.parametrize("move", ["release", "block", "pass", "fail", "override", "cancel", "evidence-dict"])
def test_core_refuses_a_lone_surrogate_in_a_note_reason_or_evidence_value(q, move):
    ref = q.add_goal(OWNER, "Q", "g", acceptance=ACC).ref
    q.claim(WORKER, ref)
    bad = "n\ud800"
    if move in ("pass", "fail"):
        q.evidence(WORKER, ref, "sha")
    before = (q.get(ref), q.log(ref))
    with pytest.raises(InvalidGoal, match="surrogate"):
        {"release": lambda: q.release(WORKER, ref, bad),
         "block": lambda: q.block(WORKER, ref, "money", bad),
         "pass": lambda: q.pass_(VERIFIER, ref, bad),
         "fail": lambda: q.fail(VERIFIER, ref, bad),
         "override": lambda: q.override(OWNER, ref, bad),
         "cancel": lambda: q.cancel(OWNER, ref, bad),
         "evidence-dict": lambda: q.evidence(WORKER, ref, {"out": ["x", {bad: 1}]})}[move]()
    assert (q.get(ref), q.log(ref)) == before  # no state change and no log event


def test_conversation_text_with_a_lone_surrogate_is_refused_and_not_stored(q):
    with pytest.raises(InvalidGoal, match="surrogate"):
        q.create_conversation(OWNER, "Q", id="c", objective="o\ud800", instructions="")
    with pytest.raises(InvalidGoal, match="surrogate"):
        q.create_conversation(OWNER, "Q", id="c", objective="o", instructions="",
                              messages=[{"role": "user", "content": "\udc00"}])
    assert q.store.get_record("conversation", "Q:c") is None
    assert q.create_conversation(OWNER, "Q", id="c", objective="o", instructions="")["ref"] == "Q:c"  # control


def test_the_store_itself_never_persists_a_lone_surrogate(q):
    """Second line: a caller that reaches the store past the core's checks is refused there too."""
    from apuq.model import Event
    with pytest.raises(InvalidGoal, match="surrogate"):
        q.store.put_record("conversation", "Q:x", {"objective": "\ud800"})
    with pytest.raises(InvalidGoal, match="surrogate"):
        q.store.append(Event("2026-11-14T00:00:00+00:00", "Q", None, OWNER, "note", {"note": "\ud800"}))
    assert q.store.get_record("conversation", "Q:x") is None
    assert "note" not in [e.event for e in q.log(queue="Q")]
    q.store.put_record("conversation", "Q:y", {"objective": "\U0001f600"})  # control: a real pair is text
    assert q.store.get_record("conversation", "Q:y") == {"objective": "\U0001f600"}


def test_a_row_poisoned_before_the_fix_is_served_with_the_replacement_character(served):
    """Rows written by an earlier release cannot be deleted; reads replace the lone surrogate with U+FFFD."""
    call, db = served
    ref = in_progress(call)
    stored = json.dumps("bad \ud800 and good \U0001f600")  # what the earlier release wrote: ASCII escapes
    assert "\\ud800" in stored
    with sqlite3.connect(db) as con:
        con.execute("UPDATE goals SET state='testing', evidence=? WHERE queue='Q' AND id=1", (stored,))
        con.execute("INSERT INTO log (at, queue, goal_id, actor, event, detail) VALUES (?,?,?,?,?,?)",
                    ("2026-11-14T00:00:00+00:00", "Q", 1, WORKER, "evidence", json.dumps({"evidence": "\ud800"})))
    goal = call(OWNER, "GET", f"/goals/{ref}")
    assert goal.status_code == 200
    assert goal.json()["evidence"] == "bad � and good \U0001f600"
    log = call(OWNER, "GET", f"/goals/{ref}/log")
    assert log.status_code == 200 and log.json()["log"][-1]["detail"] == {"evidence": "�"}
    assert call(OWNER, "GET", "/queues/Q/goals").status_code == 200
    assert call(VERIFIER, "POST", f"/goals/{ref}/transition", json={"action": "pass"}).status_code == 200
