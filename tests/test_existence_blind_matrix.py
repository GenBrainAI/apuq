"""Class guard: no lookup or id parse before the grant decision (audit F1/F2/F3, 2026-11-17).

The routes come from ``app.routes`` and the tools from the MCP tool list, never from a hand table: a new
route or tool that takes a queue or a goal ref fails here until it is in MATRIX/MCP_MATRIX (or named as a
carve-out), and then it must answer an outsider alike for an existing queue, a missing queue, a missing goal
and a malformed id. Two outsiders probe every row: a bootstrap identity with no grant on the queue, and a
credential issued on the outsider's own queue. The owner is the control: the same requests reach the lookup
(a non-403 answer on the real queue, 404 for a missing or malformed goal id), so a uniform outsider answer
is blindness, not a dead instrument.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.errors import MissingGrant
from apuq.http import create_app
from apuq.model import ScopedIdentity
from conftest import acc

OWNER, STRANGER, RUNNER, VIEWER = "alice", "mallory", "runner", "viewer"
REAL, MISS, OWN = "qreal", "qmiss", "mq"  # OWN: the strangers' own queue (mallory owns it)
REFS = ["qreal:1", "qreal:999", "qreal:abc", "qreal:01", "qmiss:1"]
QUEUES = [REAL, MISS]
TOKENS = {p: c * 64 for p, c in [(OWNER, "a"), (STRANGER, "b"), (RUNNER, "c"), (VIEWER, "d")]}
ACC = acc()
COMMIT = {"commit_id": "c1", "claim_generation": 1, "expected_revision": 0, "response": "r"}

# Routes that take no queue or goal ref from the caller. POST /queues creates the queue it names: the caller
# learns only that their own create succeeded or conflicted (409), which is the operation itself.
NO_QUEUE_INPUT = {("GET", "/queues"), ("GET", "/healthz"), ("GET", "/whoami"), ("POST", "/queues"), ("GET", "/openapi.json"),
                  ("GET", "/docs"), ("HEAD", "/docs"), ("GET", "/docs/oauth2-redirect"),
                  ("HEAD", "/docs/oauth2-redirect"), ("GET", "/redoc"), ("HEAD", "/redoc"),
                  ("HEAD", "/openapi.json")}
# The 2026-12-02 maintainer update removes queue detail from the bootstrap exception.
# Only the grants route retains its prior owner/existence disclosure to bootstrap
# callers; scoped credentials are still checked like every other matrix row.
RULING4_BOOTSTRAP = {("GET", "/queues/{queue}/grants")}

# (method, path) -> variants; each variant is (kind, build). kind "queue": build(X) with X in QUEUES;
# kind "ref": build(R, own) with R in REFS and own the caller's own queue. build returns (url, json).
MATRIX = {
    ("GET", "/queues/{queue}"): [("queue", lambda x: (f"/queues/{x}", None))],
    ("GET", "/queues/{queue}/grants"): [("queue", lambda x: (f"/queues/{x}/grants", None))],
    ("POST", "/queues/{queue}/grants"): [("queue", lambda x: (f"/queues/{x}/grants", {"principal": "p", "right": "view"}))],
    ("DELETE", "/queues/{queue}/grants/{principal}/{right}"): [("queue", lambda x: (f"/queues/{x}/grants/p/view", None))],
    ("GET", "/queues/{queue}/refusals"): [("queue", lambda x: (f"/queues/{x}/refusals", None))],
    ("GET", "/queues/{queue}/credentials"): [("queue", lambda x: (f"/queues/{x}/credentials", None))],
    ("POST", "/queues/{queue}/credentials"): [("queue", lambda x: (f"/queues/{x}/credentials", {"identity": "x1", "rights": ["view"]}))],
    ("DELETE", "/queues/{queue}/credentials/{cid}"): [("queue", lambda x: (f"/queues/{x}/credentials/nocid", None))],
    ("GET", "/queues/{queue}/goals"): [("queue", lambda x: (f"/queues/{x}/goals", None))],
    ("POST", "/queues/{queue}/goals"): [
        ("queue", lambda x: (f"/queues/{x}/goals", {"goal": "g", "acceptance": ACC})),
        # F1: the target is the caller's own queue; only the source ref varies.
        ("ref", lambda r, own: (f"/queues/{own}/goals", {"goal": "g", "acceptance": ACC, "send_from": r}))],
    ("POST", "/queues/{queue}/goals/batch"): [
        ("queue", lambda x: (f"/queues/{x}/goals/batch", {"goals": [{"goal": "g", "acceptance": ACC}]})),
        ("ref", lambda r, own: (f"/queues/{own}/goals/batch", {
            "goals": [{"goal": "g", "acceptance": ACC, "send_from": r}]}))],
    ("POST", "/queues/{queue}/claim"): [("queue", lambda x: (f"/queues/{x}/claim", None))],
    ("POST", "/queues/{queue}/conversations"): [("queue", lambda x: (f"/queues/{x}/conversations", {"id": "cnew", "objective": "o"}))],
    ("GET", "/queues/{queue}/conversations/{name}"): [("queue", lambda x: (f"/queues/{x}/conversations/conv1", None))],
    ("GET", "/goals/{ref}"): [("ref", lambda r, own: (f"/goals/{r}", None))],
    ("GET", "/goals/{ref}/log"): [("ref", lambda r, own: (f"/goals/{r}/log", None))],
    ("POST", "/goals/{ref}/claim"): [("ref", lambda r, own: (f"/goals/{r}/claim", None))],
    ("POST", "/goals/{ref}/transition"): [
        ("ref", (lambda a: lambda r, own: (f"/goals/{r}/transition", {"action": a}))(a))
        for a in ("heartbeat", "pass", "cancel", "accept", "unblock")],
    ("GET", "/goals/{ref}/input"): [("ref", lambda r, own: (f"/goals/{r}/input?claim_generation=1", None))],
    ("POST", "/goals/{ref}/commit"): [("ref", lambda r, own: (f"/goals/{r}/commit", COMMIT))],
    ("GET", "/goals/{ref}/commits/{commit_id}"): [("ref", lambda r, own: (f"/goals/{r}/commits/c1", None))],
}

# tool -> variants, as MATRIX but building the tool's arguments.
MCP_MATRIX = {
    "list": [("queue", lambda x: {"queue": x})],
    "claim": [("queue", lambda x: {"queue": x})],
    "enqueue": [("queue", lambda x: {"queue": x, "goal": "g", "acceptance": ACC})],
    "send": [("queue", lambda x: {"queue": x, "goal": "g", "acceptance": ACC}),
             ("ref", lambda r, own: {"queue": own, "goal": "g", "acceptance": ACC, "from_ref": r})],
    "conversation": [("queue", lambda x: {"queue": x, "id": "conv1"})],
    "create_conversation": [("queue", lambda x: {"queue": x, "id": "cnew", "objective": "o"})],
    "heartbeat": [("ref", lambda r, own: {"ref": r})],
    "close": [("ref", lambda r, own: {"ref": r, "evidence": "e"})],
    "complete": [("ref", lambda r, own: {"ref": r, "evidence": "e"})],
    "release": [("ref", lambda r, own: {"ref": r, "claim_generation": 1})],
    "input": [("ref", lambda r, own: {"ref": r, "claim_generation": 1})],
    "commit": [("ref", lambda r, own: {"ref": r, **COMMIT})],
    "receipt": [("ref", lambda r, own: {"ref": r, "commit_id": "c1"})],
}


def api_routes(app):
    out = set()
    for route in app.routes:
        if isinstance(route, APIRoute):
            path = route.path.replace("{principal:path}", "{principal}")
            out |= {(m, path) for m in route.methods}
        elif getattr(route, "path", None) in {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}:
            out |= {(m, route.path) for m in (getattr(route, "methods", None) or {"GET"})}
    return out


def world(db):
    """alice owns qreal (goal qreal:1 claimed by runner, conversation qreal:conv1); mallory owns mq and
    issued the scoped credential ``ext`` (view+run+write) on it; runner holds run, viewer view on qreal."""
    s = APUQ(SQLiteStore(db))
    s.create_queue(REAL, OWNER)
    s.create_queue(OWN, STRANGER)
    for who in (RUNNER, VIEWER):
        s.create_queue(who + "-q", who)
    s.grant(OWNER, REAL, RUNNER, "run")
    s.grant(OWNER, REAL, VIEWER, "view")
    s.create_conversation(OWNER, REAL, id="conv1", objective="private objective", instructions="")
    s.claim(RUNNER, s.add_goal(OWNER, REAL, "private goal", acceptance=ACC).ref)
    s.store.close()


@pytest.fixture
def served(db):
    world(db)
    app = create_app(db, {hashlib.sha256(t.encode()).hexdigest(): p for p, t in TOKENS.items()})
    with TestClient(app) as client:
        issued = client.post(f"/queues/{OWN}/credentials", json={"identity": "ext", "rights": ["view", "run", "write"]},
                             headers={"Authorization": "Bearer " + TOKENS[STRANGER]})
        assert issued.status_code == 201, issued.text
        yield app, client, {**TOKENS, "ext": issued.json()["token"]}


def normal(body) -> str:
    text = json.dumps(body, sort_keys=True)
    for ref in sorted(REFS, key=len, reverse=True):
        text = text.replace(ref, "<REF>")
    for name in QUEUES:
        text = text.replace(name, "<Q>")
    return text


def outcomes(variants, call, own):
    """Every (variant, input) answer, as (status, error type, normalized body)."""
    for i, (kind, build) in enumerate(variants):
        inputs = QUEUES if kind == "queue" else REFS
        yield i, kind, {x: call(*(build(x) if kind == "queue" else build(x, own))) for x in inputs}


def check_blind(answers, who, label):
    distinct = {(status, normal(body)) for status, body in answers.values()}
    assert len(distinct) == 1, f"{label}: {who} tells inputs apart: " + json.dumps(
        {k: [s, b] for k, (s, b) in answers.items()}, indent=1)
    status, body = next(iter(answers.values()))
    assert status == 403 and body.get("error") in {"MissingGrant", "RoleRefused"}, (label, who, status, body)


def check_owner_control(kind, answers, label):
    if kind == "queue":
        assert answers[REAL][0] not in {401, 403, 422}, (label, answers[REAL])
    else:
        for ref in ("qreal:999", "qreal:abc", "qreal:01"):
            assert answers[ref][0] == 404, (label, ref, answers[ref])


def unlisted(app):
    return api_routes(app) - set(MATRIX) - NO_QUEUE_INPUT


def test_every_http_route_is_in_the_matrix(served):
    app, _, _ = served
    routes = api_routes(app)
    unknown = unlisted(app)
    assert not unknown, f"route(s) not in the existence-blind matrix: {sorted(unknown)}"
    assert not set(MATRIX) - routes, f"matrix rows with no route: {sorted(set(MATRIX) - routes)}"
    for method, path in NO_QUEUE_INPUT & routes:
        assert "{" not in path, (method, path)


@pytest.mark.parametrize("route", sorted(MATRIX), ids=lambda r: f"{r[0]} {r[1]}")
def test_http_route_answers_outsiders_alike(served, route):
    _, client, tokens = served

    def caller(who):
        def call(url, body):
            r = client.request(route[0], url, json=body, headers={"Authorization": "Bearer " + tokens[who]})
            return r.status_code, r.json()
        return call

    for i, kind, answers in outcomes(MATRIX[route], caller(OWNER), REAL):
        check_owner_control(kind, answers, f"{route} #{i} owner")
    for who in (STRANGER, "ext"):
        for i, kind, answers in outcomes(MATRIX[route], caller(who), OWN):
            if who == STRANGER and route in RULING4_BOOTSTRAP:
                assert (answers[REAL][0], answers[MISS][0]) == (200, 404), (route, answers)  # ruling 4 pin
                continue
            check_blind(answers, who, f"{route} #{i}")


def test_guard_catches_a_new_route(served):
    """Known-negative for the guard itself: a route added without a matrix row is reported."""
    app, _, _ = served
    app.get("/queues/{queue}/new-thing")(lambda queue: {})
    assert unlisted(app) == {("GET", "/queues/{queue}/new-thing")}


def test_every_mcp_tool_is_in_the_matrix():
    pytest.importorskip("mcp")
    from apuq.mcp_server import TOOLS
    assert set(TOOLS) == set(MCP_MATRIX)


def mcp_caller(db, who):
    from apuq.mcp_server import LocalTools

    class As(LocalTools):
        def actor(self):
            return who

    tools = As(db, "", "")

    def call(arguments, name):
        r = tools.call(name, arguments)
        data = r.structuredContent
        return (data["status"] if r.isError else 200), data
    return call


@pytest.mark.parametrize("tool", sorted(MCP_MATRIX))
def test_mcp_tool_answers_outsiders_alike(db, tool):
    pytest.importorskip("mcp")
    world(db)
    ext = ScopedIdentity("ext", OWN, ["view", "run", "write"])
    variants = [(k, (lambda b: (lambda *a: (b(*a), tool)))(b)) for k, b in MCP_MATRIX[tool]]
    for i, kind, answers in outcomes(variants, mcp_caller(db, OWNER), REAL):
        check_owner_control(kind, answers, f"mcp {tool} #{i} owner")
    for who in (STRANGER, ext):
        for i, kind, answers in outcomes(variants, mcp_caller(db, who), OWN):
            check_blind(answers, who, f"mcp {tool} #{i}")


def test_probes_leave_no_trace_of_the_missing_queue(served):
    """N1: the refusal store is read back where its reader reads it. Outsider probes on the real queue
    are on the owner's refusal page; no probe of the missing queue created it or named it in any row."""
    app, client, tokens = served
    for who in (STRANGER, "ext"):
        h = {"Authorization": "Bearer " + tokens[who]}
        for x in QUEUES:
            assert client.post(f"/queues/{x}/claim", headers=h).status_code == 403
            assert client.post(f"/queues/{x}/goals", json={"goal": "g", "acceptance": ACC}, headers=h).status_code == 403
    page = client.get(f"/queues/{REAL}/refusals", headers={"Authorization": "Bearer " + tokens[OWNER]})
    assert page.status_code == 200
    mine = [(r["identity"], r["op"], r["code"]) for r in page.json()["refusals"]]
    for who in (STRANGER, "ext"):
        assert (who, "claim", 403) in mine and (who, "enqueue", 403) in mine, mine


def test_refusal_rows_never_name_the_missing_queue(db):
    """N1, store side: the same probes through core, then the raw tables."""
    world(db)
    s = APUQ(SQLiteStore(db))
    for who in (STRANGER, ScopedIdentity("ext", OWN, ["view", "run", "write"])):
        for x in QUEUES:
            with pytest.raises(MissingGrant):
                s.claim_next(who, x)
            with pytest.raises(MissingGrant):
                s.add_goal(who, x, "g", acceptance=ACC)
    with sqlite3.connect(db) as c:
        named = {r[0] for r in c.execute("SELECT queue FROM refusals")}
        queues = {r[0] for r in c.execute("SELECT name FROM queues")}
    assert MISS not in named and MISS not in queues
    assert REAL in named  # the control: rows on the real queue were written


def test_scoped_identity_on_a_missing_queue_has_no_rights(db):
    """N2: rights() returns nothing for a missing queue, and a credential scoped to another queue
    still gets nothing on a real one."""
    world(db)
    s = APUQ(SQLiteStore(db))
    gone = ScopedIdentity("ext", "gone", ["view", "run", "write"])
    assert s.rights("gone", gone) == set() and s.rights(REAL, gone) == set()
    with pytest.raises(MissingGrant):
        s.require_access(gone, "gone", "view")
    assert s.rights(REAL, OWNER) and s.rights(MISS, OWNER) == set()  # control: the owner has rights on REAL


def test_send_source_right_is_run_on_both_transports(served, db):
    """planning NIT 2 on #86: core.send is the one gate on the source. A run-only worker of qreal:1
    sends from it over HTTP and MCP alike; a view-only caller (no run, not the owner) is refused alike."""
    pytest.importorskip("mcp")
    _, client, tokens = served
    for who, expect in ((RUNNER, 201), (VIEWER, 403)):
        body = {"goal": "follow-up", "acceptance": ACC, "send_from": "qreal:1"}
        http = client.post(f"/queues/{who}-q/goals", json=body, headers={"Authorization": "Bearer " + tokens[who]})
        status, data = mcp_caller(db, who)({"queue": f"{who}-q", "goal": "follow-up", "acceptance": ACC,
                                            "from_ref": "qreal:1"}, "send")
        if expect == 201:
            assert http.status_code == 201, http.text
            assert status == 200 and data["goal"]["origin"] == "qreal:1", data
        else:
            assert http.status_code == status == 403, (http.text, data)
            assert http.json()["missing_grant"] == data["missing_grant"] == {
                "right": "run", "queue": REAL, "principal": VIEWER}
