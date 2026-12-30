"""CSO probe: an identity without any grant must not read receipts or execution input over MCP."""
import json
import pytest
pytest.importorskip("mcp")
from conftest import OWNER, WORKER, acc
from protocol_fixtures import conversation_q as q
from test_mcp_work_cycle import tools_for, OUTSIDER

def test_outsider_receipt_and_input_refused_without_content(q, db, clock, tmp_path):
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_conversation(OWNER, "Q", id="p", objective="finish", instructions="secret-instruction-marker",
                          context={"doc": "secret-context-marker"})
    g = q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:p", context_refs=["doc"])
    claimed = q.claim(WORKER, g.ref)
    q.commit_execution(WORKER, g.ref, commit_id="c1", claim_generation=claimed.claim_generation,
                       expected_revision=0, response="secret-response-marker")
    outsider = tools_for(db, clock, tmp_path, OUTSIDER)
    r = outsider.call("receipt", {"ref": g.ref, "commit_id": "c1"})
    assert r.isError and r.structuredContent["status"] == 403, r.structuredContent
    assert "secret-response-marker" not in json.dumps(r.structuredContent)
    i = outsider.call("input", {"ref": g.ref, "claim_generation": claimed.claim_generation})
    assert i.isError and i.structuredContent["status"] == 403, i.structuredContent
    assert "secret-context-marker" not in json.dumps(i.structuredContent)
    rows = q.store.refusals("Q")
    assert any(r["op"] == "mcp.receipt" and r["code"] == 403 for r in rows), rows
    assert any(r["op"] == "mcp.input" and r["code"] == 403 for r in rows), rows



def test_receipt_refused_for_goal_queue_outsider_cannot_read(q, db, clock, tmp_path):
    """Cross-queue: the goal lives in R, its conversation in Q. The actor may write Q (so the
    conversation check passes) but holds no grant on R. Only the goal-queue read guard refuses it."""
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_queue("R", OWNER, domain="test", apu_type="w", protocol="conversation")
    q.grant(OWNER, "R", WORKER, "write")
    q.grant(OWNER, "Q", OUTSIDER, "write")
    q.create_conversation(OWNER, "Q", id="p", objective="finish", instructions="cross-queue")
    g = q.add_goal(OWNER, "R", "task", acceptance=acc(), conversation="Q:p")
    claimed = q.claim(WORKER, g.ref)
    q.commit_execution(WORKER, g.ref, commit_id="c3", claim_generation=claimed.claim_generation,
                       expected_revision=0, response="cross-response-marker")
    outsider = tools_for(db, clock, tmp_path, OUTSIDER)
    r = outsider.call("receipt", {"ref": g.ref, "commit_id": "c3"})
    assert r.isError and r.structuredContent["status"] == 403, r.structuredContent
    assert "cross-response-marker" not in json.dumps(r.structuredContent)
    rows = q.store.refusals("R")
    assert any(x["op"] == "mcp.receipt" and x["code"] == 403 for x in rows), rows


def test_receipt_refused_when_conversation_has_receipt_in_unreadable_queue(q, db, clock, tmp_path):
    """Mutation B probe: the outsider may read the conversation queue Q and the goal A in Q, so
    get_commit's own checks pass. The conversation also holds a receipt for goal B in R, which the
    outsider cannot read. Only the per-receipt loop in _conversation_access refuses the read of A."""
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_queue("R", OWNER, domain="test", apu_type="w", protocol="conversation")
    q.grant(OWNER, "R", WORKER, "write")
    q.grant(OWNER, "Q", OUTSIDER, "write")
    q.create_conversation(OWNER, "Q", id="p", objective="finish", instructions="loop-probe")
    a = q.add_goal(OWNER, "Q", "task-a", acceptance=acc(), conversation="Q:p")
    ca = q.claim(WORKER, a.ref)
    q.commit_execution(WORKER, a.ref, commit_id="ca", claim_generation=ca.claim_generation,
                       expected_revision=0, response="loop-own-response")
    b = q.add_goal(OWNER, "R", "task-b", acceptance=acc(), conversation="Q:p")
    cb = q.claim(WORKER, b.ref)
    q.commit_execution(WORKER, b.ref, commit_id="cb", claim_generation=cb.claim_generation,
                       expected_revision=1, response="loop-r-response-marker")
    outsider = tools_for(db, clock, tmp_path, OUTSIDER)
    r = outsider.call("receipt", {"ref": a.ref, "commit_id": "ca"})
    assert r.isError and r.structuredContent["status"] == 403, r.structuredContent
    assert "loop-own-response" not in json.dumps(r.structuredContent)
    assert "loop-r-response-marker" not in json.dumps(r.structuredContent)
    rows = q.store.refusals("Q")
    assert any(x["op"] == "mcp.receipt" and x["code"] == 403 for x in rows), rows
