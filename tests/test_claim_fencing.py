"""Per-claim fencing for every goal."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3

import pytest

from apuq import APUQ, SQLiteStore
from apuq.errors import Conflict, InvalidGoal, RoleRefused, StaleClaim
from apuq.model import LEASE_SECONDS
from conftest import OWNER, VERIFIER, WORKER, acc
from protocol_fixtures import conversation_q

A = {"media_type": "text/plain", "content": "result A from the stale execution E1"}
B = {"media_type": "text/plain", "content": "result B from the current execution E2"}


def goal(q: APUQ) -> str:
    return q.add_goal(OWNER, "Q", "a visible outcome", acceptance=acc()).ref


def reclaimed(q: APUQ, clock, worker: str = WORKER) -> str:
    """W claims (g=1, execution E1), the lease expires, W claims again (g=2, E2): goal in_progress."""
    ref = goal(q)
    assert q.claim(worker, ref).claim_generation == 1
    clock.advance(LEASE_SECONDS + 1)
    g = q.claim(worker, ref)          # the claim sweeps the expired lease first
    assert (g.claim_generation, g.state, g.worker) == (2, "in_progress", worker)
    return ref


# 1. every claim bumps the generation; sweep, release and fail do not

def test_1_claims_bump_the_generation_and_nothing_else_does(q, clock):
    ref = goal(q)
    assert q.get(ref).claim_generation == 0
    assert q.claim(WORKER, ref).claim_generation == 1
    assert q.release(WORKER, ref, claim_generation=1).claim_generation == 1
    assert q.claim(WORKER, ref).claim_generation == 2
    q.evidence(WORKER, ref, {"sha": "a"}, claim_generation=2)
    assert q.fail(VERIFIER, ref, "again").claim_generation == 2      # fail keeps the claim
    clock.advance(LEASE_SECONDS + 1)
    q.sweep("Q")
    assert q.get(ref).state == "todo" and q.get(ref).claim_generation == 2
    assert q.claim(WORKER, ref).claim_generation == 3
    claims = [e.detail["claim_generation"] for e in q.log(ref) if e.event == "claim"]
    assert claims == [1, 2, 3]


# 2. a stale heartbeat

def test_2_stale_heartbeat_is_409_and_writes_nothing(q, clock):
    ref = reclaimed(q, clock)
    before, log = q.get(ref), len(q.log(ref))
    with pytest.raises(StaleClaim) as e:
        q.heartbeat(WORKER, ref, claim_generation=1)
    assert e.value.status == 409 and isinstance(e.value, Conflict)
    assert (e.value.current, e.value.presented) == (2, 1)
    assert q.get(ref) == before and len(q.log(ref)) == log
    assert q.heartbeat(WORKER, ref, claim_generation=2).version == before.version + 1


# 3. the same identity's late result, while E2 is still in_progress (L1)

def test_3_late_result_of_the_same_identity_is_rejected_while_e2_works(q, clock):
    ref = reclaimed(q, clock)
    before, log = q.get(ref), len(q.log(ref))
    with pytest.raises(StaleClaim):
        q.evidence(WORKER, ref, {"sha": "e1"}, A, claim_generation=1)
    g = q.get(ref)
    assert (g.state, g.result, g.version) == ("in_progress", None, before.version)
    assert len(q.log(ref)) == log and not [e for e in q.log(ref) if e.event == "evidence"]
    done = q.evidence(WORKER, ref, {"sha": "e2"}, B, claim_generation=2)
    assert (done.state, done.result) == ("testing", B)


# 4. a stale evidence writes one content-free refusal row (§4: kept)

def test_4_stale_evidence_writes_exactly_one_refusal_row_without_content(q, clock):
    ref = reclaimed(q, clock)
    with pytest.raises(StaleClaim):
        q.evidence(WORKER, ref, {"sha": "e1"}, A, claim_generation=1)
    rows = q.refusal_rows(OWNER, "Q")
    assert [(r["op"], r["code"], r["reason"]) for r in rows] == [("close", 409, "stale_claim")]
    assert "stale execution" not in json.dumps(rows)


# 5. stale release, block and usage

@pytest.mark.parametrize("call", [
    lambda q, ref: q.release(WORKER, ref, "n", claim_generation=1),
    lambda q, ref: q.block(WORKER, ref, "credential", "n", claim_generation=1),
    lambda q, ref: q.report_usage(WORKER, ref, 500, claim_generation=1),
])
def test_5_stale_release_block_usage_are_409_and_change_nothing(q, clock, call):
    ref = reclaimed(q, clock)
    before = q.get(ref)
    with pytest.raises(StaleClaim):
        call(q, ref)
    g = q.get(ref)
    assert (g.state, g.worker, g.tokens_used, g.version) == ("in_progress", WORKER, 0, before.version)


# 6. regression guard: old clients during release N

def test_6_old_clients_without_a_generation_still_work_and_are_logged_null(q):
    ref = goal(q)
    q.claim(WORKER, ref)
    q.heartbeat(WORKER, ref)
    q.evidence(WORKER, ref, {"sha": "old client"})
    moves = [e.detail["claim_generation"] for e in q.log(ref) if e.event in ("heartbeat", "evidence")]
    assert moves == [None, None]


# 7. release N+1, or --require-claim-generation

def test_7_required_mode_refuses_an_omitted_generation(db, clock):
    q = APUQ(SQLiteStore(db), clock=clock, require_claim_generation=True)
    q.create_queue("Q", OWNER, apu_type="w")
    ref = goal(q)
    g = q.claim(WORKER, ref)
    with pytest.raises(InvalidGoal, match="claim_generation is required for heartbeat") as e:
        q.heartbeat(WORKER, ref)
    assert e.value.status == 422
    assert q.heartbeat(WORKER, ref, claim_generation=g.claim_generation).state == "in_progress"


def test_7_known_negative_without_the_option_an_omitted_generation_is_accepted(q):
    ref = goal(q)
    q.claim(WORKER, ref)
    assert q.heartbeat(WORKER, ref).state == "in_progress"


def test_7_serve_flag_reaches_the_app(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from apuq import cli
    tokens = {i: secrets.token_urlsafe(48) for i in (OWNER, WORKER)}
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"version": 1, "identities": {
        i: hashlib.sha256(t.encode()).hexdigest() for i, t in tokens.items()}}))
    served = {}
    # Patch run on the real module: `apuq serve` also imports uvicorn.config (serve_log_config), which a
    # stand-in package in sys.modules would hide unless an earlier test had imported it (task-9df757a3).
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, **k: served.update(app=app))
    assert cli.main(["serve", "--db", str(tmp_path / "q.db"), "--tokens", str(path),
                     "--require-claim-generation"]) == 0
    c = TestClient(served["app"])
    auth = lambda i: {"Authorization": f"Bearer {tokens[i]}"}
    c.post("/queues", json={"name": "Q", "apu_type": "w"}, headers=auth(OWNER)).raise_for_status()
    ref = c.post("/queues/Q/goals", json={"goal": "g", "acceptance": acc()}, headers=auth(OWNER)).json()["ref"]
    cg = c.post(f"/goals/{ref}/claim", headers=auth(WORKER)).json()["claim_generation"]
    r = c.post(f"/goals/{ref}/transition", json={"action": "heartbeat"}, headers=auth(WORKER))
    assert (r.status_code, r.json()["error"]) == (422, "InvalidGoal")
    r = c.post(f"/goals/{ref}/transition", json={"action": "heartbeat", "claim_generation": cg}, headers=auth(WORKER))
    assert r.status_code == 200


# 8. identity is checked before the generation

def test_8_another_identity_with_the_right_generation_is_403_not_409(q):
    ref = goal(q)
    g = q.claim(WORKER, ref)
    with pytest.raises(RoleRefused) as e:
        q.heartbeat("w/2", ref, claim_generation=g.claim_generation)
    assert e.value.status == 403


# 9. a re-claim racing between the check and the write

def test_9_reclaim_between_check_and_write_is_a_conflict_and_stores_nothing(db, clock, monkeypatch):
    q = APUQ(SQLiteStore(db), clock=clock)
    q.create_queue("Q", OWNER, apu_type="w")
    ref = goal(q)
    g = q.claim(WORKER, ref)
    other = APUQ(SQLiteStore(db), clock=clock)
    real_move = APUQ._move
    fired = []

    def racing_move(self, goal_, changes, events, wip_limit=None):
        if self is q and not fired:          # E1 has passed its checks; E2 takes over now
            fired.append(1)
            other.release(WORKER, ref, claim_generation=g.claim_generation)
            other.claim(WORKER, ref)
        return real_move(self, goal_, changes, events, wip_limit)

    monkeypatch.setattr(APUQ, "_move", racing_move)
    with pytest.raises(Conflict):
        q.evidence(WORKER, ref, {"sha": "e1"}, A, claim_generation=g.claim_generation)
    after = q.get(ref)
    assert (after.state, after.result, after.claim_generation) == ("in_progress", None, 2)


# 10. MCP

def test_10_mcp_claim_returns_the_generation_and_a_stale_close_is_409(tmp_path):
    pytest.importorskip("mcp")
    from apuq.mcp_server import LocalTools
    token = secrets.token_urlsafe(48)
    (tmp_path / "hashes.json").write_text(json.dumps({"version": 1, "identities": {
        WORKER: hashlib.sha256(token.encode()).hexdigest()}}))
    (tmp_path / "caller.token").write_text(token)
    db = str(tmp_path / "mcp.db")
    q = APUQ(SQLiteStore(db))
    q.create_queue("Q", OWNER, apu_type="w")
    ref = goal(q)
    tools = LocalTools(db, str(tmp_path / "hashes.json"), str(tmp_path / "caller.token"))
    claimed = tools.call("claim", {"queue": "Q"}).structuredContent["goal"]
    assert claimed["ref"] == ref and claimed["claim_generation"] == 1
    q.release(WORKER, ref, claim_generation=1)
    q.claim(WORKER, ref)                                      # generation 2
    before = q.get(ref)
    stale = tools.call("close", {"ref": ref, "evidence": "e1", "result": A, "claim_generation": 1})
    assert stale.isError and stale.structuredContent["status"] == 409
    assert stale.structuredContent["error"] == "StaleClaim" and stale.structuredContent["claim_generation"] == 2
    assert q.get(ref) == before
    hb = tools.call("heartbeat", {"ref": ref, "claim_generation": 2})
    assert not hb.isError and hb.structuredContent["goal"]["claim_generation"] == 2


# 11. migration

def pre_fencing_store(path: str) -> None:
    from apuq.store import SCHEMA
    old = SCHEMA.replace("    claim_generation INTEGER NOT NULL DEFAULT 0,\n", "")
    assert old != SCHEMA
    c = sqlite3.connect(path)
    c.executescript(old)
    c.execute("INSERT INTO queues (name, owner, domain, apu_type, wip) VALUES ('Q', ?, '', 'w', 3)", (OWNER,))
    c.execute("INSERT INTO goals (queue, id, goal, owner, state, acceptance, size, priority, guard, brief,"
              " constraints, assignee_auto, tokens_used, half_budget_logged, over_budget, created_at, version)"
              " VALUES ('Q', 1, 'old goal', ?, 'todo', ?, 'M', 3, '[]', '', '', 0, 0, 0, 0, 'then', 1)",
              (OWNER, json.dumps(acc())))
    c.commit()
    c.close()


def test_11_old_store_gains_the_column_and_read_only_openers_read_zero(db):
    pre_fencing_store(db)
    assert SQLiteStore(db, read_only=True).get_goal("Q", 1).claim_generation == 0
    q = APUQ(SQLiteStore(db))
    assert q.get("Q:1").claim_generation == 0
    assert q.claim(WORKER, "Q:1").claim_generation == 1
    cols = [r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(goals)")]
    assert cols.count("claim_generation") == 1


def test_11_known_negative_without_the_migration_a_claim_fails(db, monkeypatch):
    pre_fencing_store(db)
    monkeypatch.setattr(SQLiteStore, "_migrate_claim_generation", lambda self: None)
    q = APUQ(SQLiteStore(db))
    with pytest.raises(sqlite3.OperationalError, match="no such column: claim_generation"):
        q.claim(WORKER, "Q:1")


# 12. response bodies: tests/test_response_bodies.py (fixture differs from 8e57b5c only by this key)
# 13. OpenAPI

def test_13_openapi_carries_the_field_on_requests_and_responses():
    from pathlib import Path
    import yaml
    spec = yaml.safe_load((Path(__file__).resolve().parents[1] / "docs/api/openapi.yaml").read_text())
    s = spec["components"]["schemas"]
    assert "claim_generation" in s["TransitionIn"]["properties"]
    assert s["Goal"]["properties"]["claim_generation"]["type"] == "integer"
    assert "claim_generation" in s["Goal"]["required"]


# 14 and 16 over HTTP, 15 on an ordinary goal

@pytest.fixture
def client(tmp_path, clock):
    from fastapi.testclient import TestClient
    from apuq.http import create_app
    tokens = {i: secrets.token_urlsafe(48) for i in (OWNER, WORKER, VERIFIER)}
    app = create_app(str(tmp_path / "h.db"), {hashlib.sha256(t.encode()).hexdigest(): i for i, t in tokens.items()},
                     clock=clock)
    c = TestClient(app)
    c.auth_as = lambda i: {"Authorization": f"Bearer {tokens[i]}"}
    c.post("/queues", json={"name": "Q", "apu_type": "w"}, headers=c.auth_as(OWNER)).raise_for_status()
    c.post("/queues/Q/grants", json={"principal": VERIFIER, "right": "verify"}, headers=c.auth_as(OWNER))
    return c


def test_14_claim_generation_on_a_non_worker_action_is_422(client):
    ref = client.post("/queues/Q/goals", json={"goal": "g", "acceptance": acc()}, headers=client.auth_as(OWNER)).json()["ref"]
    cg = client.post(f"/goals/{ref}/claim", headers=client.auth_as(WORKER)).json()["claim_generation"]
    client.post(f"/goals/{ref}/transition", json={"action": "evidence", "evidence": "e", "claim_generation": cg},
                headers=client.auth_as(WORKER)).raise_for_status()
    r = client.post(f"/goals/{ref}/transition", json={"action": "pass", "claim_generation": cg},
                    headers=client.auth_as(VERIFIER))
    assert (r.status_code, r.json()["error"]) == (422, "InvalidGoal")


def test_15_headline_on_an_ordinary_goal_over_http(client, clock):
    """A-0117: re-claim by the same identity, then a late result from the old claim: 409, nothing stored."""
    W = client.auth_as(WORKER)
    ref = client.post("/queues/Q/goals", json={"goal": "g", "acceptance": acc()}, headers=client.auth_as(OWNER)).json()["ref"]
    request_matches = client.post(f"/goals/{ref}/claim", headers=W).json()["claim_generation"] == 1
    assert request_matches, 'authenticated request contract failed'
    clock.advance(LEASE_SECONDS + 1)
    request_matches = client.post(f"/goals/{ref}/claim", headers=W).json()["claim_generation"] == 2
    assert request_matches, 'authenticated request contract failed'
    before = client.get(f"/goals/{ref}", headers=W).json()
    r = client.post(f"/goals/{ref}/transition", headers=W,
                    json={"action": "evidence", "evidence": "e1", "result": A, "claim_generation": 1})
    assert (r.status_code, r.json()["error"], r.json()["claim_generation"]) == (409, "StaleClaim", 2)
    request_matches = client.get(f"/goals/{ref}", headers=W).json() == before
    assert request_matches, 'authenticated request contract failed'
    log = client.get(f"/goals/{ref}/log", headers=W).json()["log"]
    assert not [e for e in log if e["event"] == "evidence"]


def test_15_headline_on_a_conversation_goal(conversation_q, clock):
    """Row 15 on a conversation goal (G032 merged on fencing, B-0471): the same identity re-claims; a late
    commit from the old claim gets 409 StaleClaim and nothing is stored."""
    q = conversation_q
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_conversation(OWNER, "Q", id="c", objective="o", instructions="i", context={"doc": "d"})
    ref = q.add_goal(OWNER, "Q", "conversation task", acceptance=acc(), conversation="Q:c", context_refs=["doc"]).ref
    assert q.claim(WORKER, ref).claim_generation == 1          # execution E1
    clock.advance(LEASE_SECONDS + 1)
    assert q.claim(WORKER, ref).claim_generation == 2          # same identity re-claims: E2
    before = (q.get(ref).version, q.get_conversation(OWNER, "Q:c")["revision"])
    with pytest.raises(StaleClaim) as caught:
        q.commit_execution(WORKER, ref, commit_id="late-e1", claim_generation=1, expected_revision=0,
                           response="late result from E1")
    assert (caught.value.current, caught.value.presented) == (2, 1)
    assert (q.get(ref).version, q.get_conversation(OWNER, "Q:c")["revision"]) == before   # nothing stored
    assert q.store.get_record("execution", f"{ref}:1") is None
    r = q.commit_execution(WORKER, ref, commit_id="e2", claim_generation=2, expected_revision=0, response="E2")
    assert r["revision"] == 1                                    # the current execution still commits


@pytest.mark.parametrize("value", ["1", 1.0, True])
def test_16_json_claim_generation_is_strict(client, value):
    ref = client.post("/queues/Q/goals", json={"goal": "g", "acceptance": acc()}, headers=client.auth_as(OWNER)).json()["ref"]
    client.post(f"/goals/{ref}/claim", headers=client.auth_as(WORKER)).raise_for_status()
    r = client.post(f"/goals/{ref}/transition", json={"action": "heartbeat", "claim_generation": value},
                    headers=client.auth_as(WORKER))
    assert r.status_code == 422
    r = client.post(f"/goals/{ref}/transition", json={"action": "heartbeat", "claim_generation": 1},
                    headers=client.auth_as(WORKER))
    assert r.status_code == 200          # the positive control: the integer itself is accepted


def test_16_query_claim_generation_is_canonical_decimal(client):
    """Row 16's query half: GET /goals/{ref}/input?claim_generation= accepts only a canonical decimal."""
    owner, worker = client.auth_as(OWNER), client.auth_as(WORKER)
    client.post("/queues", json={"name": "C", "apu_type": "w", "protocol": "conversation"}, headers=owner).raise_for_status()
    client.post("/queues/C/grants", json={"principal": WORKER, "right": "write"}, headers=owner).raise_for_status()
    client.post("/queues/C/conversations", json={"id": "c", "objective": "o", "context": {"doc": "d"}},
                headers=owner).raise_for_status()
    ref = client.post("/queues/C/goals", json={"goal": "g", "acceptance": acc(), "conversation": "C:c",
                                               "context_refs": ["doc"]}, headers=owner).json()["ref"]
    cg = client.post(f"/goals/{ref}/claim", headers=worker).json()["claim_generation"]
    assert cg == 1
    for value in ("1.0", "01", " 1", "true", "-1", "1e0", ""):
        r = client.get(f"/goals/{ref}/input", params={"claim_generation": value}, headers=worker)
        assert r.status_code == 422, (value, r.text)
    request_matches = client.get(f"/goals/{ref}/input", params={"claim_generation": "1"}, headers=worker).status_code == 200
    assert request_matches, 'authenticated request contract failed'
    stale = client.get(f"/goals/{ref}/input", params={"claim_generation": "7"}, headers=worker)
    assert stale.status_code == 409 and stale.json()["claim_generation"] == 1   # canonical but stale
