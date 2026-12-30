"""A goal's first-class ``result`` (docs/design/result-field.md r3 §8: rows 1-15, with known-negatives)."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3

import pytest
import yaml

from apuq import APUQ, SQLiteStore
from apuq.core import result_bytes, result_sha256
from apuq.errors import InvalidGoal, MissingGrant, ResultTooLarge, RoleRefused, StateRefused
from apuq.model import MAX_RESULT_BYTES
from conftest import OUTSIDER, OWNER, VERIFIER, WORKER, acc, http_goal, http_queue

TEXT = {"media_type": "text/markdown", "content": "## Summary\nthree findings: A, B, C"}


def claimed(q: APUQ, worker: str = WORKER) -> str:
    g = q.add_goal(OWNER, "Q", "a visible outcome", acceptance=acc())
    q.claim(worker, g.ref)
    return g.ref


def refusals(server, queue: str) -> list[dict]:
    with server.client(OWNER) as o:
        r = o.get(f"/queues/{queue}/refusals")
    assert r.status_code == 200, r.text
    return r.json()["refusals"]


def handed_in(server, queue: str, result=TEXT) -> str:
    http_queue(server, queue)
    ref = http_goal(server, queue).json()["ref"]
    with server.client(WORKER) as w:
        w.post(f"/goals/{ref}/claim").raise_for_status()
        r = w.post(f"/goals/{ref}/transition",
                   json={"action": "evidence", "evidence": {"sha": "abc"}, "result": result})
        assert r.status_code == 200, r.text
    return ref


# 1. set with evidence, read from the goal and from the done listing

def test_1_result_set_with_evidence_reads_back_from_goal_and_done_listing(server):
    ref = handed_in(server, "R1")
    with server.client(VERIFIER) as v:
        assert v.get(f"/goals/{ref}").json()["result"] == TEXT
        assert v.post(f"/goals/{ref}/transition", json={"action": "pass"}).json()["state"] == "done"
    with server.client(OWNER) as o:
        assert o.get(f"/goals/{ref}").json()["result"] == TEXT
        done = o.get("/queues/R1/goals", params={"state": "done"}).json()["goals"]
    assert [(g["ref"], g["result"]) for g in done] == [(ref, TEXT)]


def test_1_known_negative_evidence_without_result_reads_null(server):
    http_queue(server, "R1N")
    ref = http_goal(server, "R1N").json()["ref"]
    with server.client(WORKER) as w:
        w.post(f"/goals/{ref}/claim").raise_for_status()
        g = w.post(f"/goals/{ref}/transition", json={"action": "evidence", "evidence": {"sha": "a"}}).json()
    assert "result" in g and g["result"] is None


# 2. only evidence takes a result

@pytest.mark.parametrize("action", ["heartbeat", "release", "pass", "fail", "cancel"])
def test_2_result_on_any_other_action_is_422_and_changes_nothing(server, action):
    queue = f"R2{action}"
    http_queue(server, queue)
    ref = http_goal(server, queue).json()["ref"]
    actor = {"pass": VERIFIER, "fail": VERIFIER, "cancel": OWNER}.get(action, WORKER)
    with server.client(WORKER) as w:
        w.post(f"/goals/{ref}/claim").raise_for_status()
        if action in ("pass", "fail"):
            w.post(f"/goals/{ref}/transition", json={"action": "evidence", "evidence": "x"}).raise_for_status()
    with server.client(OWNER) as o:
        before = o.get(f"/goals/{ref}").json()
    with server.client(actor) as c:
        r = c.post(f"/goals/{ref}/transition", json={"action": action, "reason": "r", "result": TEXT})
    assert r.status_code == 422 and r.json()["error"] == "InvalidGoal"
    with server.client(OWNER) as o:
        assert o.get(f"/goals/{ref}").json() == before


# 3. the size limit: 422 ResultTooLarge over it, accepted exactly at it

def sized(n: int) -> dict:
    """A text/plain result whose canonical encoding is exactly n bytes."""
    r = {"media_type": "text/plain", "content": ""}
    r["content"] = "x" * (n - len(result_bytes(r)))
    assert len(result_bytes(r)) == n
    return r


def test_3_over_the_limit_is_422_with_no_change_and_no_log_event(db, clock):
    q = APUQ(SQLiteStore(db), clock=clock, max_result_bytes=1000)
    q.create_queue("Q", OWNER, apu_type="w")
    ref = claimed(q)
    before, log_before = q.get(ref), len(q.log(ref))
    with pytest.raises(ResultTooLarge) as e:
        q.evidence(WORKER, ref, {"sha": "a"}, sized(1001))
    assert e.value.status == 422 and isinstance(e.value, InvalidGoal)
    assert q.get(ref) == before and len(q.log(ref)) == log_before
    rows = q.refusal_rows(OWNER, "Q")
    assert [(r["op"], r["code"], r["reason"]) for r in rows] == [("close", 422, "result_too_large")]
    assert q.evidence(WORKER, ref, {"sha": "a"}, sized(1000)).result == sized(1000)


def test_3_default_limit_is_256_kib(q):
    assert MAX_RESULT_BYTES == 262144 and q.max_result_bytes == MAX_RESULT_BYTES
    ref = claimed(q)
    with pytest.raises(ResultTooLarge):
        q.evidence(WORKER, ref, {"sha": "a"}, sized(MAX_RESULT_BYTES + 1))
    assert q.evidence(WORKER, ref, {"sha": "a"}, sized(MAX_RESULT_BYTES)).state == "testing"


def test_3_serve_flag_sets_the_limit_and_http_answers_422(tmp_path, monkeypatch):
    import uvicorn
    from fastapi.testclient import TestClient
    from apuq import cli

    tokens = {identity: secrets.token_urlsafe(48) for identity in (OWNER, WORKER)}
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"version": 1, "identities": {
        i: hashlib.sha256(t.encode()).hexdigest() for i, t in tokens.items()}}))
    served = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **k: served.update(app=app))
    argv = ["serve", "--db", str(tmp_path / "q.db"), "--tokens", str(path), "--max-result-bytes", "500"]
    assert cli.main(argv) == 0
    assert cli.main(argv[:-1] + ["0"]) == 2  # known-negative: a limit below 1 is refused
    c = TestClient(served["app"])
    auth = lambda i: {"Authorization": f"Bearer {tokens[i]}"}
    c.post("/queues", json={"name": "Q", "apu_type": "w"}, headers=auth(OWNER)).raise_for_status()
    ref = c.post("/queues/Q/goals", json={"goal": "g", "acceptance": acc()}, headers=auth(OWNER)).json()["ref"]
    c.post(f"/goals/{ref}/claim", headers=auth(WORKER)).raise_for_status()
    r = c.post(f"/goals/{ref}/transition", headers=auth(WORKER),
               json={"action": "evidence", "evidence": "e", "result": sized(501)})
    assert (r.status_code, r.json()["error"]) == (422, "ResultTooLarge")
    request_matches = c.get(f"/goals/{ref}", headers=auth(OWNER)).json()["state"] == "in_progress"
    assert request_matches, 'authenticated request contract failed'
    rows = c.get("/queues/Q/refusals", headers=auth(OWNER)).json()["refusals"]
    assert [(x["code"], x["reason"], x["identity"]) for x in rows] == [(422, "result_too_large", WORKER)]
    assert "x" * 400 not in json.dumps(rows)  # the refusal row carries no content
    r = c.post(f"/goals/{ref}/transition", headers=auth(WORKER),
               json={"action": "evidence", "evidence": "e", "result": sized(500)})
    assert r.status_code == 200 and r.json()["result"] == sized(500)


# 3b. regression guard: the recorder matches ResultTooLarge by type, so other 422s stay unrecorded

def test_3b_regression_guard_other_422s_write_no_refusal_row(server):
    """Regression guard: passes on main too; it fails if the recorder ever matches 422."""
    http_queue(server, "R3B")
    ref = http_goal(server, "R3B").json()["ref"]
    with server.client(WORKER) as w:
        w.post(f"/goals/{ref}/claim").raise_for_status()
        # core-raised InvalidGoal: inside the recorded operation, so only the type rule keeps it out
        missing = w.post(f"/goals/{ref}/transition", json={"action": "evidence", "evidence": ""})
        assert (missing.status_code, missing.json()["error"]) == (422, "InvalidGoal")
        bad = w.post(f"/goals/{ref}/transition",
                     json={"action": "evidence", "evidence": "e", "result": {"media_type": "text/html", "content": ""}})
        assert bad.status_code == 422
        other = w.post(f"/goals/{ref}/transition", json={"action": "heartbeat", "result": TEXT})
        assert other.status_code == 422
    assert refusals(server, "R3B") == []


def test_3b_core_invalid_goal_is_unrecorded_but_result_too_large_is(q):
    ref = claimed(q)
    with pytest.raises(InvalidGoal):
        q.evidence(WORKER, ref, "")
    assert q.refusal_rows(OWNER, "Q") == []
    with pytest.raises(ResultTooLarge):
        q.evidence(WORKER, ref, "e", sized(MAX_RESULT_BYTES + 1))
    assert [r["reason"] for r in q.refusal_rows(OWNER, "Q")] == ["result_too_large"]


# 4. shape

@pytest.mark.parametrize("bad", [
    {"media_type": "text/html", "content": "<p>"},
    {"media_type": "text/plain", "content": {"not": "a string"}},
    {"media_type": "text/plain", "content": "x", "extra": 1},
    {"media_type": "application/json", "content": None},
    {"content": "no media type"},
])
def test_4_bad_shape_is_422_and_changes_nothing(server, bad):
    queue = "R4" + hashlib.sha256(json.dumps(bad).encode()).hexdigest()[:8]
    http_queue(server, queue)
    ref = http_goal(server, queue).json()["ref"]
    with server.client(WORKER) as w:
        w.post(f"/goals/{ref}/claim").raise_for_status()
        r = w.post(f"/goals/{ref}/transition", json={"action": "evidence", "evidence": "e", "result": bad})
        assert r.status_code == 422
        assert w.get(f"/goals/{ref}").json()["state"] == "in_progress"
        # the same call with a well-formed result is accepted, so the 422 above is about the shape
        r = w.post(f"/goals/{ref}/transition", json={"action": "evidence", "evidence": "e", "result": TEXT})
        assert r.status_code == 200 and r.json()["result"] == TEXT


def test_4_json_content_may_be_any_json_value(q):
    ref = claimed(q)
    r = {"media_type": "application/json", "content": {"findings": ["A", "B"], "score": 3}}
    assert q.evidence(WORKER, ref, {"sha": "a"}, r).result == r


# 5. who may read it: view on the queue

def test_5_outsider_and_foreign_scoped_credential_get_403(server):
    ref = handed_in(server, "R5")
    other = handed_in(server, "R5B")
    with server.client(OUTSIDER) as x:
        assert x.get(f"/goals/{ref}").status_code == 403
        assert x.get("/queues/R5/goals", params={"state": "testing"}).status_code == 403
    with server.client(OWNER) as o:
        issued = o.post("/queues/R5B/credentials", json={"identity": "reader", "rights": ["view"]})
        assert issued.status_code == 201
    with server.client(token=issued.json()["token"]) as scoped:
        assert scoped.get(f"/goals/{other}").json()["result"] == TEXT  # its own queue
        assert scoped.get(f"/goals/{ref}").status_code == 403         # another queue


# 6. only the worker sets it

@pytest.mark.parametrize("actor", [VERIFIER, OWNER])
def test_6_verifier_or_owner_sending_a_result_is_403(q, actor):
    ref = claimed(q)
    with pytest.raises((RoleRefused, MissingGrant)) as e:  # verifier lacks run; the owner isn't the worker
        q.evidence(actor, ref, {"sha": "a"}, TEXT)
    assert e.value.status == 403 and q.get(ref).result is None


# 7. the log keeps size and hash, never the content

def test_7_log_records_bytes_and_sha256_but_not_the_content(server):
    secret_text = "UNIQUE-RESULT-CONTENT-" + secrets.token_hex(8)
    r = {"media_type": "text/plain", "content": secret_text}
    ref = handed_in(server, "R7", r)
    with server.client(OWNER) as o:
        stored = o.get(f"/goals/{ref}").json()["result"]
        raw = o.get(f"/goals/{ref}/log")
    record = [e for e in raw.json()["log"] if e["event"] == "evidence"][0]["detail"]["result"]
    data = result_bytes(stored)
    assert record == {"media_type": "text/plain", "bytes": len(data),
                      "sha256": hashlib.sha256(data).hexdigest()}
    assert secret_text not in raw.text
    assert secret_text not in json.dumps(refusals(server, "R7"))


# 8. done is final

def test_8_after_done_a_new_result_is_409_and_the_old_one_stays(q):
    ref = claimed(q)
    q.evidence(WORKER, ref, {"sha": "a"}, TEXT)
    q.pass_(VERIFIER, ref)
    with pytest.raises(StateRefused) as e:
        q.evidence(WORKER, ref, {"sha": "b"}, {"media_type": "text/plain", "content": "changed"})
    assert e.value.status == 409 and q.get(ref).result == TEXT


# 9. fail keeps it; the next evidence replaces it

def test_9_fail_keeps_the_result_and_the_next_evidence_replaces_it(q):
    ref = claimed(q)
    second = {"media_type": "text/plain", "content": "second attempt"}
    q.evidence(WORKER, ref, {"sha": "a"}, TEXT)
    assert q.fail(VERIFIER, ref, "missing C").result == TEXT
    assert q.evidence(WORKER, ref, {"sha": "b"}, second).result == second
    hashes = [e.detail["result"]["sha256"] for e in q.log(ref) if e.event == "evidence"]
    assert hashes == [hashlib.sha256(result_bytes(x)).hexdigest() for x in (TEXT, second)]
    q.fail(VERIFIER, ref, "again")
    assert q.evidence(WORKER, ref, {"sha": "c"}).result is None  # evidence without a result clears it
    evidence = [e.detail for e in q.log(ref) if e.event == "evidence"]
    assert "result" in evidence[-1] and evidence[-1]["result"] is None  # the clear is logged


def test_9_first_evidence_without_a_result_logs_no_result_key(q):
    """Regression guard: unchanged from main, so it passes there too."""
    ref = claimed(q)
    q.evidence(WORKER, ref, {"sha": "a"})
    # claim fencing adds claim_generation (null when omitted, release N) to worker events
    assert [e.detail for e in q.log(ref) if e.event == "evidence"] == [{"evidence": {"sha": "a"},
                                                                        "claim_generation": None}]


# 10. migration of a store created before the column existed

def old_store(path: str) -> None:
    """A database as the previous release left it: no result column, one goal."""
    from apuq.store import SCHEMA
    old = SCHEMA.replace(" evidence TEXT, result TEXT,", " evidence TEXT,")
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


def test_10_old_store_gains_the_column_and_old_goals_read_null(db):
    old_store(db)
    s = SQLiteStore(db)
    SQLiteStore(db).close()  # a second open finds the column and does nothing
    q = APUQ(s)
    assert q.get("Q:1").result is None and q.get("Q:1").goal == "old goal"
    ref = claimed(q)
    assert q.evidence(WORKER, ref, {"sha": "a"}, TEXT).result == TEXT
    cols = [r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(goals)")]
    assert cols.count("result") == 1


def test_10_known_negative_without_the_migration_evidence_with_result_fails(db, monkeypatch):
    old_store(db)
    monkeypatch.setattr(SQLiteStore, "_migrate_result", lambda self: None)
    q = APUQ(SQLiteStore(db))
    q.claim(WORKER, "Q:1")
    with pytest.raises(sqlite3.OperationalError, match="no such column: result"):
        q.evidence(WORKER, "Q:1", {"sha": "a"}, TEXT)


def test_10_with_the_migration_the_same_call_succeeds(db):
    old_store(db)
    q = APUQ(SQLiteStore(db))
    q.claim(WORKER, "Q:1")
    assert q.evidence(WORKER, "Q:1", {"sha": "a"}, TEXT).result == TEXT


# 13. two openers race on an old file: forced interleaving through the named seam, no threads

def interleave(db, monkeypatch, stale_recheck=False):
    """Opener A reads table_info (no column); in the seam, opener B opens and migrates the file;
    then A takes its lock. With ``stale_recheck`` A acts on its first read (re-check removed)."""
    seen = {}
    real_columns = SQLiteStore._goal_columns

    def seam(self):
        if "a" in seen:
            return  # B's own pass through the seam
        seen["a"] = self
        seen["b"] = SQLiteStore(db)

    def columns(self):
        cols = real_columns(self)
        return cols - {"result"} if stale_recheck and self is seen.get("a") else cols

    monkeypatch.setattr(SQLiteStore, "_before_result_migration", seam)
    monkeypatch.setattr(SQLiteStore, "_goal_columns", columns)
    a = SQLiteStore(db)
    return a, seen["b"]


def test_13_forced_interleaving_both_openers_succeed_with_one_column(db, monkeypatch):
    old_store(db)
    a, b = interleave(db, monkeypatch)
    assert APUQ(a).get("Q:1").result is None and APUQ(b).get("Q:1").result is None
    cols = [r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(goals)")]
    assert cols.count("result") == 1


def test_13_known_negative_without_the_recheck_the_same_interleaving_fails(db, monkeypatch):
    old_store(db)
    with pytest.raises(sqlite3.OperationalError, match="duplicate column name"):
        interleave(db, monkeypatch, stale_recheck=True)


# 14. a read-only opener of an un-migrated file

def test_14_read_only_opener_reads_result_null_and_leaves_the_file_unmigrated(db):
    old_store(db)
    s = SQLiteStore(db, read_only=True)
    g = s.get_goal("Q", 1)
    assert g.goal == "old goal" and g.result is None
    cols = [r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(goals)")]
    assert "result" not in cols


def test_14_known_negative_mains_decoder_raises_key_error(db, monkeypatch):
    from apuq.model import Goal
    from apuq.store import BOOL_COLUMNS
    # The JSON columns as of this field (#25), pinned: the current set also has G032's context_refs, which an
    # old store lacks too, and set order would then make the first KeyError 'result' or 'context_refs' at random.
    json_columns = ("acceptance", "guard", "evidence", "result")
    def mains_goal(row):  # b7804b3's _goal: d[k] for every JSON column
        d = dict(row)
        for k in json_columns:
            d[k] = json.loads(d[k]) if d[k] is not None else None
        for k in BOOL_COLUMNS:
            d[k] = bool(d[k])
        return Goal(**d)
    old_store(db)
    monkeypatch.setattr(SQLiteStore, "_goal", staticmethod(mains_goal))
    with pytest.raises(KeyError, match="result"):
        SQLiteStore(db, read_only=True).get_goal("Q", 1)


# 15. pass and override log which result they accepted

def test_15_pass_and_override_log_result_sha256(q):
    ref = claimed(q)
    q.evidence(WORKER, ref, {"sha": "a"}, TEXT)
    q.pass_(VERIFIER, ref)
    assert [e.detail["result_sha256"] for e in q.log(ref) if e.event == "pass"] == [result_sha256(TEXT)]
    kept = claimed(q)
    q.evidence(WORKER, kept, {"sha": "a"}, TEXT)
    q.fail(VERIFIER, kept, "rejected")
    assert q.override(OWNER, kept, "ship it anyway").state == "done"
    assert [e.detail["result_sha256"] for e in q.log(kept) if e.event == "override"] == [result_sha256(TEXT)]
    none = claimed(q)
    q.evidence(WORKER, none, {"sha": "a"})
    q.pass_(VERIFIER, none)
    detail = [e.detail for e in q.log(none) if e.event == "pass"][0]
    assert "result_sha256" in detail and detail["result_sha256"] is None


# 11. OpenAPI shows the request schema (route parity and freshness: tests/test_openapi.py)

def test_11_openapi_has_the_result_request_schema():
    from pathlib import Path
    spec = yaml.safe_load((Path(__file__).resolve().parents[1] / "docs/api/openapi.yaml").read_text())
    schemas = spec["components"]["schemas"]
    assert schemas["Result"]["required"] == ["media_type", "content"]
    assert schemas["Result"]["properties"]["media_type"]["enum"] == [
        "text/plain", "text/markdown", "application/json", "text/uri-list"]
    assert {"$ref": "#/components/schemas/Result"} in schemas["TransitionIn"]["properties"]["result"]["anyOf"]


# MCP: the close/complete tools take the same result, through the same core call

def mcp_tools(tmp_path, **options):
    pytest.importorskip("mcp")
    from apuq.mcp_server import LocalTools
    token = secrets.token_urlsafe(48)
    (tmp_path / "hashes.json").write_text(json.dumps({"version": 1, "identities": {
        WORKER: hashlib.sha256(token.encode()).hexdigest()}}))
    (tmp_path / "caller.token").write_text(token)
    db = str(tmp_path / "mcp.db")
    q = APUQ(SQLiteStore(db))
    q.create_queue("Q", OWNER, apu_type="w")
    return q, LocalTools(db, str(tmp_path / "hashes.json"), str(tmp_path / "caller.token"), **options)


@pytest.mark.parametrize("tool", ["complete", "close"])
def test_mcp_tools_take_a_result_and_refuse_one_over_the_limit(tmp_path, tool):
    q, tools = mcp_tools(tmp_path, max_result_bytes=200)
    ref = claimed(q)
    big = tools.call(tool, {"ref": ref, "evidence": "e", "result": sized(201)})
    assert big.isError and big.structuredContent["status"] == 422
    assert big.structuredContent["error"] == "ResultTooLarge"
    assert q.get(ref).state == "in_progress"
    rows = q.refusal_rows(OWNER, "Q")
    assert [(r["code"], r["reason"]) for r in rows] == [(422, "result_too_large")]
    assert "x" * 100 not in json.dumps(rows)
    ok = tools.call(tool, {"ref": ref, "evidence": "e", "result": TEXT})
    assert not ok.isError and ok.structuredContent["goal"]["result"] == TEXT
    assert q.get(ref).result == TEXT
