"""Claim of a conversation goal requires the grants its execution requires (CSO ruling 2026-11-27,
apuq claim-grant gap). Before the fix, run(T) + write(C) claimed a conversation goal on T: the
claimant received the goal body that goal_read refuses it, and held the goal and T's WIP until
lease expiry, because heartbeat, release and input need write(T)."""

from __future__ import annotations

import hashlib
import json
import secrets

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.errors import MissingGrant
from apuq.http import create_app
from apuq.mcp_server import LocalTools
from conftest import OWNER, acc

W = "worker-w"
WITHOUT_WRITE = {"run": ["run"], "run+verify": ["run", "verify"]}


class World:
    def __init__(self, tmp_path, clock, t_rights, *, conversation=True):
        tmp_path.mkdir(exist_ok=True)
        self.db = str(tmp_path / "apuq.db")
        self.q = APUQ(SQLiteStore(self.db), clock=clock)
        self.q.create_queue("T", OWNER, protocol="conversation" if conversation else "goals")
        self.q.create_queue("C", OWNER)
        for right in t_rights:
            self.q.grant(OWNER, "T", W, right)
        self.q.grant(OWNER, "C", W, "write")
        self.q.create_conversation(OWNER, "C", id="x", objective="o", instructions="ci")
        self.marker = "MARK-" + secrets.token_hex(16)
        self.ref = self.q.add_goal(OWNER, "T", "goal " + self.marker, acceptance=acc(),
                                   instructions="instr " + self.marker,
                                   brief="brief " + self.marker, constraints="cons " + self.marker,
                                   conversation="C:x" if conversation else None).ref
        self.tokens = {p: secrets.token_urlsafe(48) for p in (OWNER, W)}
        app = create_app(self.db, {hashlib.sha256(t.encode()).hexdigest(): p
                                   for p, t in self.tokens.items()}, clock=clock)
        self.http = TestClient(app)
        registry, token_file = tmp_path / "hashes.json", tmp_path / "w.token"
        registry.write_text(json.dumps({"version": 1, "identities": {
            p: hashlib.sha256(t.encode()).hexdigest() for p, t in self.tokens.items()}}))
        token_file.write_text(self.tokens[W])
        token_file.chmod(0o600)
        self.mcp = LocalTools(self.db, str(registry), str(token_file), clock=clock)

    def h(self, actor=W):
        return {"Authorization": "Bearer " + self.tokens[actor]}

    def claim_next(self, transport):
        """(body as text, goal or None, full payload) through one transport."""
        if transport == "mcp":
            r = self.mcp.call("claim", {"queue": "T"})
            assert not r.isError, r.structuredContent
            data = r.structuredContent
        else:
            r = self.http.post("/queues/T/claim", headers=self.h())
            assert r.status_code == 200, r.text
            data = r.json()
        return json.dumps(data), data["goal"], data

    def snapshot(self):
        g = self.q.get(self.ref)
        return (g.state, g.worker, g.claim_generation, g.version,
                [e.event for e in self.q.log(self.ref)], len(self.q.goals("T", "in_progress")))

    def refusals(self):
        """Read back where the owner reads them: GET /queues/T/refusals."""
        r = self.http.get("/queues/T/refusals", headers=self.h(OWNER))
        assert r.status_code == 200, r.text
        return r.json()["refusals"]


@pytest.fixture(params=["mcp", "http"])
def transport(request):
    return request.param


# RED rows: run(T) [+ verify(T)] and write(C) claim nothing.

@pytest.mark.parametrize("rights", list(WITHOUT_WRITE))
def test_claim_next_without_write_on_goal_queue_claims_nothing(tmp_path, clock, transport, rights):
    w = World(tmp_path, clock, WITHOUT_WRITE[rights])
    before, refusals = w.snapshot(), w.refusals()
    assert before[0] == "todo" and before[1] is None
    body, goal, _ = w.claim_next(transport)
    assert goal is None
    assert w.marker not in body
    assert w.snapshot() == before          # todo, worker None, generation, version, no claim event, WIP
    assert "claim" not in w.snapshot()[4]
    assert w.refusals() == refusals        # claim_next returning null writes no refusal row


@pytest.mark.parametrize("rights", list(WITHOUT_WRITE))
def test_claim_by_ref_without_write_refuses_like_get_and_changes_nothing(tmp_path, clock, rights):
    w = World(tmp_path, clock, WITHOUT_WRITE[rights])
    before, refusals = w.snapshot(), w.refusals()
    get = w.http.get(f"/goals/{w.ref}", headers=w.h())
    claim = w.http.post(f"/goals/{w.ref}/claim", headers=w.h())
    assert claim.status_code == 403, claim.text
    assert w.marker not in claim.text
    if rights == "run":
        # GET refuses this caller: the claim gives the very same refusal, nothing more.
        assert get.status_code == 403
        assert claim.json() == get.json()
    else:
        # verify(T) can read the goal, but execution needs write(T), so claim does too.
        assert get.status_code == 200
        assert claim.json()["error"] == "MissingGrant"
        assert claim.json()["detail"] == f"missing grant: write on T for {W}"
    assert w.snapshot() == before
    new = w.refusals()[len(refusals):]
    assert [(r["op"], r["code"], r["reason"], r["identity"]) for r in new] == [
        ("claim", 403, "missing_grant", W)]
    assert w.marker not in json.dumps(new)


@pytest.mark.parametrize("rights", list(WITHOUT_WRITE))
def test_core_claim_by_ref_refuses_before_any_change(tmp_path, clock, rights):
    w = World(tmp_path, clock, WITHOUT_WRITE[rights])
    before = w.snapshot()
    with pytest.raises(MissingGrant) as e:
        w.q.claim(W, w.ref)
    if rights == "run":
        with pytest.raises(MissingGrant) as read:
            w.q.goal_read(W, w.q.get(w.ref))
        assert str(e.value) == str(read.value)
    else:
        assert e.value.right == "write" and e.value.queue == "T"
    assert w.snapshot() == before


def test_defence_in_depth_claim_response_goes_through_goal_read(tmp_path, clock, transport,
                                                               monkeypatch):
    """If selection and read ever diverge, the claim response fails closed: no goal body."""
    w = World(tmp_path, clock, ["write"])

    def refuse(self, actor, goal):
        raise MissingGrant("write or verify", goal.queue, actor)
    monkeypatch.setattr(APUQ, "goal_read", refuse)
    if transport == "mcp":
        r = w.mcp.call("claim", {"queue": "T"})
        assert r.isError
        text = json.dumps(r.structuredContent)
    else:
        r = w.http.post("/queues/T/claim", headers=w.h())
        assert r.status_code == 403
        text = r.text
        by_ref = World(tmp_path / "ref", clock, ["write"])
        monkeypatch.setattr(APUQ, "goal_read", refuse)
        r2 = by_ref.http.post(f"/goals/{by_ref.ref}/claim", headers=by_ref.h())
        assert r2.status_code == 403 and by_ref.marker not in r2.text
    assert w.marker not in text


# CONTROLS: green before and after.

def test_control_write_on_goal_queue_claims_reads_input_and_releases(tmp_path, clock, transport):
    w = World(tmp_path, clock, ["write"])
    body, goal, data = w.claim_next(transport)
    assert goal is not None and goal["state"] == "in_progress" and w.marker in body
    if transport == "mcp":
        assert "input_error" not in data and data["input"]["goal"] == "goal " + w.marker
        r = w.mcp.call("release", {"ref": w.ref, "note": "", "claim_generation": goal["claim_generation"]})
        assert not r.isError, r.structuredContent
    else:
        r = w.http.get(f"/goals/{w.ref}/input", headers=w.h(),
                       params={"claim_generation": goal["claim_generation"]})
        assert r.status_code == 200, r.text
        r = w.http.post(f"/goals/{w.ref}/transition", headers=w.h(),
                        json={"action": "release", "claim_generation": goal["claim_generation"]})
        assert r.status_code == 200, r.text
    assert w.q.get(w.ref).state == "todo"


def test_control_write_claims_by_ref(tmp_path, clock):
    w = World(tmp_path, clock, ["write"])
    r = w.http.post(f"/goals/{w.ref}/claim", headers=w.h())
    assert r.status_code == 200 and r.json()["state"] == "in_progress"


def test_control_non_conversation_goal_claimable_with_run_only(tmp_path, clock, transport):
    w = World(tmp_path, clock, ["run"], conversation=False)
    _, goal, _ = w.claim_next(transport)
    assert goal is not None and goal["ref"] == w.ref and goal["state"] == "in_progress"
    other = World(tmp_path / "ref", clock, ["run"], conversation=False)
    assert other.http.post(f"/goals/{other.ref}/claim", headers=other.h()).status_code == 200
