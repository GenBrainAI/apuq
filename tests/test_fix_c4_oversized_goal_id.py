"""An integer beyond SQLite's 64-bit range is refused as input; it never reaches the store as OverflowError.

Cycle-4 finding oversized-goal-id-overflow: a goal reference took any run of digits. A writer could
store guard goal_done(Q:99999999999999999999); every later claim on the queue then raised
"OverflowError: Python int too large to convert to SQLite INTEGER" (HTTP 500) until the owner found
and cancelled that goal. The same error escaped from GET /goals/Q:<24 digits>, from
GET /queues/Q/refusals?after=<24 digits>, from a usage report and from a queue's wip.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq import guards as G
from apuq.core import parse_ref
from apuq.errors import InvalidGoal, InvalidGuard, NotFound
from apuq.http import create_app

OWNER, WORKER = "owner-q", "w/1"
ACC = [{"check": "c", "known_negative": True}]
MAX = 2**63 - 1  # the largest INTEGER SQLite stores
BEYOND = "99999999999999999999"  # 20 digits
FAR = "9" * 24


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "apuq.db")


@pytest.fixture
def q(db) -> APUQ:
    s = APUQ(SQLiteStore(db))
    s.create_queue("Q", OWNER, apu_type="w")
    return s


def test_a_guard_naming_an_id_sqlite_cannot_hold_is_refused_when_the_goal_is_written(q):
    with pytest.raises(InvalidGuard, match="goal_done"):
        q.add_goal(OWNER, "Q", "poison", acceptance=ACC, priority=1, guard=[f"goal_done(Q:{BEYOND})"])
    with pytest.raises(InvalidGuard):
        G.parse(f"goal_done(Q:{MAX + 1})")
    assert q.goals("Q") == []
    # control: the largest id SQLite holds is still a valid reference, in a guard and in a ref
    assert G.parse(f"goal_done(Q:{MAX})").args == (f"Q:{MAX}",)
    assert parse_ref(f"Q:{MAX}") == ("Q", MAX)
    waiting = q.add_goal(OWNER, "Q", "waits", acceptance=ACC, priority=1, guard=[f"goal_done(Q:{MAX})"])
    ready = q.add_goal(OWNER, "Q", "ready", acceptance=ACC)
    assert waiting.state == "todo" and q.claim_next(WORKER, "Q").ref == ready.ref


def test_a_guard_stored_before_the_fix_never_holds_and_no_longer_stops_the_queue(q, db):
    assert q.add_goal(OWNER, "Q", "poisoned", acceptance=ACC, priority=1, guard=["goal_done(Q:7)"]).ref == "Q:1"
    ready = q.add_goal(OWNER, "Q", "ready", acceptance=ACC)
    with sqlite3.connect(db) as con:  # what the earlier release accepted and stored
        con.execute("UPDATE goals SET guard=? WHERE queue='Q' AND id=1", (json.dumps([f"goal_done(Q:{BEYOND})"]),))
    assert q.claim_next(WORKER, "Q").ref == ready.ref  # was OverflowError for every worker
    assert q.claim_next("w/2", "Q") is None
    assert q.get("Q:1").state == "todo"
    with pytest.raises(Exception) as refused:  # a direct claim of the poisoned goal is refused, not a crash
        q.claim("w/2", "Q:1")
    assert type(refused.value).__name__ == "RoleRefused"


def test_core_reads_with_an_out_of_range_integer_are_refusals(q):
    with pytest.raises(NotFound, match="not a goal reference"):
        q.get(f"Q:{FAR}")
    with pytest.raises(NotFound):
        parse_ref(f"Q:{MAX + 1}")
    with pytest.raises(InvalidGoal, match="refusal cursor"):
        q.refusal_rows(OWNER, "Q", after=MAX + 1)
    assert q.refusal_rows(OWNER, "Q", after=MAX) == []  # control: the bound itself is served


def test_a_usage_report_or_wip_beyond_the_range_is_refused_and_nothing_changes(q):
    ref = q.add_goal(OWNER, "Q", "g", acceptance=ACC).ref
    q.claim(WORKER, ref)
    assert q.report_usage(WORKER, ref, 5).tokens_used == 5  # control
    before = (q.get(ref), q.log(ref))
    with pytest.raises(InvalidGoal, match="tokens"):
        q.report_usage(WORKER, ref, 2**63)
    with pytest.raises(InvalidGoal, match="tokens"):
        q.report_usage(WORKER, ref, MAX - 4)  # the total, not only the report, must fit
    assert (q.get(ref), q.log(ref)) == before
    with pytest.raises(InvalidGoal, match="wip"):
        q.create_queue("R", OWNER, wip=2**63)
    assert q.store.get_queue("R") is None
    assert q.create_queue("R", OWNER, wip=MAX).wip == MAX  # control


def test_http_answers_404_and_422_not_500(db):
    token = "t" * 48
    c = TestClient(create_app(db, {hashlib.sha256(token.encode()).hexdigest(): OWNER}),
                   raise_server_exceptions=False)
    c.headers["Authorization"] = f"Bearer {token}"
    assert c.post("/queues", json={"name": "Q"}).status_code == 201
    assert c.get("/goals/Q:999").status_code == 404  # control
    assert c.get("/queues/Q/refusals", params={"after": 5}).status_code == 200  # control
    for path in (f"/goals/Q:{FAR}", f"/goals/Q:{FAR}/log"):
        r = c.get(path)
        assert r.status_code == 404, (path, r.text)
    assert c.post(f"/goals/Q:{FAR}/claim").status_code == 404
    r = c.get("/queues/Q/refusals", params={"after": FAR})
    assert r.status_code == 422, r.text
    r = c.post("/queues/Q/goals", json={"goal": "g", "acceptance": ACC, "guard": [f"goal_done(Q:{BEYOND})"]})
    assert (r.status_code, r.json()["error"]) == (422, "InvalidGuard")
    assert c.post("/queues", json={"name": "W", "wip": 2**63}).status_code == 422
