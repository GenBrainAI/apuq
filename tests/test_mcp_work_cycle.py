"""G088 transport regression: context-bearing claims and fenced release.

Synthetic issued credentials and the existing SQLite store; no hosted org access.
"""
import hashlib
import json
import secrets

import pytest

pytest.importorskip("mcp")
from apuq.mcp_server import LocalTools
from conftest import OWNER, WORKER, acc
from protocol_fixtures import conversation_q as q


def test_empty_claim_preserves_legacy_null_result(q, adapter):
    response = adapter.call("claim", {"queue": "Q"})
    assert not response.isError, response.structuredContent
    assert response.structuredContent == {"goal": None}
    assert q.count("Q") == 0


@pytest.mark.parametrize("response_text", ["alpha response", "beta response"])
def test_commit_replay_after_adapter_restart_does_not_duplicate(q, adapter, response_text):
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_conversation(OWNER, "Q", id="replay", objective="finish", instructions="retain context")
    g = q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:replay")
    claimed = q.claim(WORKER, g.ref)
    body = {"ref": g.ref, "commit_id": "commit-1",
            "claim_generation": claimed.claim_generation, "expected_revision": 0,
            "response": response_text,
            "followups": [{"queue": "Q", "goal": "continue", "acceptance": acc()}]}
    first = adapter.call("commit", body)
    assert not first.isError, first.structuredContent
    restarted = LocalTools(adapter.db, adapter.registry, adapter.token_file, **adapter.apuq_options)
    replay = restarted.call("commit", body)
    assert not replay.isError, replay.structuredContent
    assert replay.structuredContent == first.structuredContent
    assert q.get_commit(WORKER, g.ref, "commit-1") == first.structuredContent["receipt"]
    assert q.count("Q") == 2
    history = q.get_conversation(WORKER, "Q:replay")
    assert history["revision"] == 1 and len(history["commits"]) == 1
    # Same id with changed content must refuse without changing either store record.
    denied = restarted.call("commit", {**body, "response": "changed replay"})
    assert denied.isError and denied.structuredContent["status"] == 409
    assert q.get_conversation(WORKER, "Q:replay") == history
    assert q.count("Q") == 2


@pytest.fixture
def adapter(q, db, clock, tmp_path):
    token = secrets.token_urlsafe(48)
    registry = tmp_path / "hashes.json"
    credential = tmp_path / "caller.token"
    registry.write_text(json.dumps({"version": 1, "identities": {
        WORKER: hashlib.sha256(token.encode()).hexdigest()}}))
    credential.write_text(token)
    credential.chmod(0o600)
    return LocalTools(db, str(registry), str(credential), clock=clock)


@pytest.mark.parametrize("name,marker", [("alpha", "alpha-context"), ("beta", "beta-context")])
def test_claim_carries_complete_execution_input(q, adapter, name, marker):
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_conversation(OWNER, "Q", id=name, objective="finish",
                          instructions="conversation instructions", context={"doc": marker})
    g = q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation=f"Q:{name}",
                   instructions="task instructions", context_refs=["doc"])
    response = adapter.call("claim", {"queue": "Q"})
    assert not response.isError, response.structuredContent
    data = response.structuredContent
    assert data["goal"]["ref"] == g.ref
    expected = q.execution_input(WORKER, g.ref, data["goal"]["claim_generation"])
    assert data.get("input") == expected
    assert data["input"]["context"] == {"doc": marker}


def test_release_stale_generation_is_refused_then_current_release_persists(q, adapter):
    q.create_queue("plain", OWNER, apu_type="w")
    g = q.add_goal(OWNER, "plain", "task", acceptance=acc())
    first = q.claim(WORKER, g.ref)
    q.release(WORKER, g.ref, claim_generation=first.claim_generation)
    second = q.claim(WORKER, g.ref)
    before = q.get(g.ref)
    stale = adapter.call("release", {"ref": g.ref, "claim_generation": first.claim_generation})
    assert stale.isError and stale.structuredContent["status"] == 409, stale.structuredContent
    assert q.get(g.ref) == before
    current = adapter.call("release", {"ref": g.ref, "claim_generation": second.claim_generation})
    assert not current.isError, current.structuredContent
    assert q.get(g.ref).state == "todo" and q.get(g.ref).worker is None


# --- G088 acceptance 2: the work cycle through MCP, refusals and controls (local, synthetic) ---

OTHER = "w/2"
OUTSIDER = "principal-p"


def tools_for(db, clock, tmp_path, identity):
    """An adapter authenticated as ``identity`` through its own file-held synthetic token."""
    registry = tmp_path / "hashes.json"
    document = json.loads(registry.read_text()) if registry.exists() else {"version": 1, "identities": {}}
    token = secrets.token_urlsafe(48)
    document["identities"][identity] = hashlib.sha256(token.encode()).hexdigest()
    registry.write_text(json.dumps(document))
    credential = tmp_path / (identity.replace("/", "_") + ".token")
    credential.write_text(token)
    credential.chmod(0o600)
    return LocalTools(db, str(registry), str(credential), clock=clock)


def ok(response):
    assert not response.isError, response.structuredContent
    return response.structuredContent


def refused(response, status):
    assert response.isError and response.structuredContent["status"] == status, response.structuredContent
    return response.structuredContent


@pytest.fixture
def pair(q, db, clock, tmp_path):
    """Two workers of APU type ``w`` (write on Q by type) and one identity with no grant."""
    return (tools_for(db, clock, tmp_path, WORKER), tools_for(db, clock, tmp_path, OTHER),
            tools_for(db, clock, tmp_path, OUTSIDER))


def start(adapter, *, budget=64000):
    ok(adapter.call("create_conversation", {"queue": "Q", "id": "c", "objective": "finish objective",
        "instructions": "retain instructions", "context": {"doc": "context-marker"},
        "messages": [{"role": "user", "content": "prior-message-marker"}], "context_budget_chars": budget}))


def bound(adapter, goal="first task"):
    return ok(adapter.call("enqueue", {"queue": "Q", "goal": goal, "acceptance": acc(),
        "conversation": "Q:c", "instructions": "task-instruction-marker", "context_refs": ["doc"]}))["goal"]


def commit_body(claimed, **kw):
    body = {"ref": claimed["goal"]["ref"], "commit_id": "commit-1",
            "claim_generation": claimed["goal"]["claim_generation"],
            "expected_revision": claimed["input"]["revision"], "response": "result-marker"}
    body.update(kw)
    return body


def test_continuation_on_a_different_worker_and_read_back_after_restart(q, db, clock, tmp_path, pair):
    a, b, _ = pair
    start(a)
    bound(a)
    first = ok(a.call("claim", {"queue": "Q"}))
    assert first["input"]["messages"][-1]["content"] == "prior-message-marker"
    follow = [{"queue": "Q", "goal": "second task", "acceptance": acc(), "instructions": "next-marker"}]
    receipt = ok(a.call("commit", commit_body(first, followups=follow)))["receipt"]
    assert q.get(first["goal"]["ref"]).state == "testing"  # submitted, never self-verified
    second = ok(b.call("claim", {"queue": "Q"}))
    assert second["goal"]["ref"] == receipt["followups"][0]["ref"]
    assert second["goal"]["worker"] == OTHER and second["goal"]["origin"] == first["goal"]["ref"]
    assert second["input"]["instructions"] == "next-marker"
    assert second["input"]["messages"][-1]["content"] == "result-marker"  # A's response, on B
    ok(b.call("commit", commit_body(second, commit_id="commit-2", response="final-marker")))
    # A restart: a fresh store and fresh adapters on the same file read the same lineage.
    q.store.close()
    again = tools_for(db, clock, tmp_path, WORKER)
    history = ok(again.call("conversation", {"queue": "Q", "id": "c"}))["conversation"]
    assert history["revision"] == 2 and len(history["commits"]) == 2
    assert history["revisions"][0]["messages"][0]["content"] == "prior-message-marker"
    assert ok(again.call("receipt", {"ref": first["goal"]["ref"], "commit_id": "commit-1"}))["receipt"] == receipt


@pytest.mark.parametrize("bypass", [False, True], ids=["dedup", "control-dedup-removed"])
def test_ambiguous_commit_replay_publishes_once(q, pair, monkeypatch, bypass):
    a, _, _ = pair
    start(a)
    bound(a)
    claimed = ok(a.call("claim", {"queue": "Q"}))
    body = commit_body(claimed, followups=[{"queue": "Q", "goal": "child", "acceptance": acc()}])
    receipt = ok(a.call("commit", body))["receipt"]
    if bypass:
        # Known-negative control: hide durable receipts, so a replay is no longer recognized.
        from apuq.store import SQLiteStore
        real = SQLiteStore.get_record
        monkeypatch.setattr(SQLiteStore, "get_record",
                            lambda self, kind, key: None if kind == "commit" else real(self, kind, key))
    replay = a.call("commit", body)  # the ack was lost; the worker retries the identical body
    if bypass:
        assert replay.isError, "the replay check must fail when dedup is removed"
        return
    assert ok(replay)["receipt"] == receipt
    assert q.count("Q") == 2 and len(q.get_conversation(OWNER, "Q:c")["commits"]) == 1
    changed = refused(a.call("commit", {**body, "response": "different"}), 409)
    assert changed["error"] == "Conflict"
    assert q.count("Q") == 2 and len(q.get_conversation(OWNER, "Q:c")["commits"]) == 1


def test_stale_revision_is_a_typed_conflict_and_publishes_nothing(q, pair):
    a, b, _ = pair
    start(a)
    bound(a, "one")
    bound(a, "two")
    first, second = ok(a.call("claim", {"queue": "Q"})), ok(b.call("claim", {"queue": "Q"}))
    assert first["input"]["revision"] == second["input"]["revision"] == 0
    ok(a.call("commit", commit_body(first)))
    lost = refused(b.call("commit", commit_body(second, commit_id="commit-b")), 409)
    assert lost["error"] == "RevisionConflict" and lost["current_revision"] == 1
    assert q.get(second["goal"]["ref"]).state == "in_progress"
    assert len(q.get_conversation(OWNER, "Q:c")["commits"]) == 1
    fresh = ok(b.call("input", {"ref": second["goal"]["ref"],
                                "claim_generation": second["goal"]["claim_generation"]}))["input"]
    assert fresh["revision"] == 1
    ok(b.call("commit", commit_body(second, commit_id="commit-b", expected_revision=1)))


def test_expired_lease_cannot_publish(q, clock, pair):
    a, _, _ = pair
    start(a)
    bound(a)
    claimed = ok(a.call("claim", {"queue": "Q"}))
    clock.advance(q.lease_seconds + 1)
    refused(a.call("commit", commit_body(claimed)), 409)
    assert q.get_conversation(OWNER, "Q:c")["commits"] == []


def test_cross_queue_followup_without_grant_rolls_back_everything(q, pair):
    a, _, _ = pair
    q.create_queue("R", "owner-r")
    start(a)
    bound(a)
    claimed = ok(a.call("claim", {"queue": "Q"}))
    before = q.count("Q")
    denied = refused(a.call("commit", commit_body(claimed, followups=[
        {"queue": "Q", "goal": "allowed child", "acceptance": acc()},
        {"queue": "R", "goal": "escaping child", "acceptance": acc()}])), 403)
    assert denied["missing_grant"] == {"right": "write", "queue": "R", "principal": WORKER}
    assert q.count("Q") == before and q.count("R") == 0
    assert q.get_conversation(OWNER, "Q:c")["revision"] == 0
    assert q.get(claimed["goal"]["ref"]).state == "in_progress"
    rows = q.store.refusals("Q")
    assert any(r["op"] == "mcp.commit" and r["code"] == 403 for r in rows), rows


def test_unauthorized_and_revoked_conversation_access_is_refused_without_content(q, pair):
    a, _, outsider = pair
    start(a)
    denied = refused(outsider.call("conversation", {"queue": "Q", "id": "c"}), 403)
    assert denied["missing_grant"]["right"] == "write or verify"
    assert "context-marker" not in json.dumps(denied)
    q.grant(OWNER, "Q", OUTSIDER, "verify")
    assert ok(outsider.call("conversation", {"queue": "Q", "id": "c"}))["conversation"]["context"]["doc"] == "context-marker"
    q.revoke(OWNER, "Q", OUTSIDER, "verify")
    refused(outsider.call("conversation", {"queue": "Q", "id": "c"}), 403)
    refused(outsider.call("create_conversation", {"queue": "Q", "id": "d", "objective": "x"}), 403)


def test_claim_keeps_its_lease_when_input_is_refused(q, pair):
    a, _, _ = pair
    start(a, budget=400)
    ok(a.call("enqueue", {"queue": "Q", "goal": "oversized " * 60, "acceptance": acc(),
                          "conversation": "Q:c", "context_refs": ["doc"]}))
    claimed = ok(a.call("claim", {"queue": "Q"}))
    assert claimed["input"] is None and claimed["input_error"]["status"] == 422
    assert "context-marker" not in json.dumps(claimed["input_error"])
    goal = q.get(claimed["goal"]["ref"])
    assert goal.state == "in_progress" and goal.worker == WORKER  # HTTP's two-call behaviour
    ok(a.call("release", {"ref": goal.ref, "claim_generation": goal.claim_generation}))
    assert q.get(goal.ref).state == "todo"


@pytest.mark.parametrize("generation", [True, "1", -1, 1.0, None])
def test_strict_generation_and_unknown_fields_are_refused(q, pair, generation):
    a, _, _ = pair
    q.create_queue("plain", OWNER, apu_type="w")
    g = q.add_goal(OWNER, "plain", "task", acceptance=acc())
    claimed = q.claim(WORKER, g.ref)
    before = q.get(g.ref)
    refused(a.call("input", {"ref": g.ref, "claim_generation": generation}), 422)
    refused(a.call("release", {"ref": g.ref, "claim_generation": claimed.claim_generation, "actor": OWNER}), 422)
    assert q.get(g.ref) == before
@pytest.mark.parametrize("generation", [True, "1", -1, 1.0, None])
def test_release_invalid_generation_preserves_live_claim(q, adapter, generation):
    q.create_queue("plain", OWNER, apu_type="w")
    g = q.add_goal(OWNER, "plain", "task", acceptance=acc())
    claimed = q.claim(WORKER, g.ref)
    before = q.get(g.ref)
    response = adapter.call("release", {"ref": g.ref, "claim_generation": generation})
    assert q.get(g.ref) == before
    assert response.isError, response.structuredContent
    assert response.structuredContent["status"] == 422, response.structuredContent
    # Positive control: a real generation must reach core and release this lease.
    valid = adapter.call("release", {"ref": g.ref, "claim_generation": claimed.claim_generation})
    assert not valid.isError, valid.structuredContent
    assert q.get(g.ref).state == "todo"


def test_release_missing_generation_preserves_reacquired_claim(q, adapter):
    q.create_queue("plain", OWNER, apu_type="w")
    g = q.add_goal(OWNER, "plain", "task", acceptance=acc())
    first = q.claim(WORKER, g.ref)
    q.release(WORKER, g.ref, claim_generation=first.claim_generation)
    second = q.claim(WORKER, g.ref)
    before = q.get(g.ref)
    refused(adapter.call("release", {"ref": g.ref}), 422)
    assert q.get(g.ref) == before
    ok(adapter.call("release", {"ref": g.ref, "claim_generation": second.claim_generation}))
    assert q.get(g.ref).state == "todo"


@pytest.mark.parametrize("name,marker", [("history-a", "private-alpha"), ("history-b", "private-beta")])
def test_conversation_read_matches_core_then_revocation_refuses(q, adapter, name, marker):
    from apuq.errors import MissingGrant

    q.create_queue("R", OWNER)
    q.create_conversation(OWNER, "R", id=name, objective="read history",
                          instructions=marker, context={"doc": marker})
    q.grant(OWNER, "R", WORKER, "verify")
    expected = q.get_conversation(WORKER, f"R:{name}")
    allowed = adapter.call("conversation", {"queue": "R", "id": name})
    assert not allowed.isError, allowed.structuredContent
    assert allowed.structuredContent["conversation"] == expected
    q.revoke(OWNER, "R", WORKER, "verify")
    with pytest.raises(MissingGrant):
        q.get_conversation(WORKER, f"R:{name}")
    denied = adapter.call("conversation", {"queue": "R", "id": name})
    assert denied.isError and denied.structuredContent["status"] == 403, denied.structuredContent
    assert marker not in json.dumps(denied.structuredContent)
    assert q.get_conversation(OWNER, f"R:{name}") == expected


def test_conversation_verify_revocation_core_control(q):
    from apuq.errors import MissingGrant

    q.create_queue("R", OWNER)
    q.create_conversation(OWNER, "R", id="control", objective="read",
                          instructions="protected control")
    q.grant(OWNER, "R", WORKER, "verify")
    before = q.get_conversation(WORKER, "R:control")
    q.revoke(OWNER, "R", WORKER, "verify")
    with pytest.raises(MissingGrant):
        q.get_conversation(WORKER, "R:control")
    assert q.get_conversation(OWNER, "R:control") == before


@pytest.mark.parametrize("marker", ["decision-alpha", "decision-beta"])
def test_invalid_compaction_rolls_back_then_valid_commit_persists(q, adapter, marker):
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_conversation(OWNER, "Q", id="compact", objective="finish",
                          instructions="retain", required_markers=[marker])
    g = q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:compact")
    claimed = q.claim(WORKER, g.ref)
    before = q.get_conversation(OWNER, "Q:compact")
    body = {"ref": g.ref, "commit_id": "compact-1",
            "claim_generation": claimed.claim_generation, "expected_revision": 0,
            "response": "long response " * 100,
            "followups": [{"queue": "Q", "goal": "continue", "acceptance": acc()}],
            "compaction": {"requested_by_model": True, "summary": "missing marker"}}
    refused = adapter.call("commit", body)
    assert q.get_conversation(OWNER, "Q:compact") == before
    assert q.get(g.ref) == claimed and q.count("Q") == 1
    assert refused.isError and refused.structuredContent["status"] == 422, refused.structuredContent
    accepted = adapter.call("commit", {**body, "compaction": {
        "requested_by_model": True, "summary": marker + " continue"}})
    assert not accepted.isError, accepted.structuredContent
    history = q.get_conversation(OWNER, "Q:compact")
    assert history["revision"] == 1 and len(history["commits"]) == 1
    assert history["revisions"][1]["summary"] == marker + " continue"
    assert q.count("Q") == 2


@pytest.mark.parametrize("target", ["target-alpha", "target-beta"])
@pytest.mark.parametrize("transport", ["mcp", "core"])
def test_cross_queue_followup_refusal_is_atomic_then_granted_retry(q, adapter, target, transport):
    from apuq.errors import MissingGrant

    q.grant(OWNER, "Q", WORKER, "write")
    q.create_queue(target, OWNER, apu_type="unrelated", protocol="conversation")
    q.create_conversation(OWNER, "Q", id="cross", objective="finish", instructions="retain")
    g = q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:cross")
    claimed = q.claim(WORKER, g.ref)
    body = {"commit_id": "cross-1", "claim_generation": claimed.claim_generation,
            "expected_revision": 0, "response": "cross queue response",
            "followups": [{"queue": target, "goal": "continue", "acceptance": acc()}]}
    before = q.get_conversation(OWNER, "Q:cross")
    if transport == "core":
        with pytest.raises(MissingGrant):
            q.commit_execution(WORKER, g.ref, **body)
    else:
        denied = adapter.call("commit", {"ref": g.ref, **body})
        assert denied.isError and denied.structuredContent["status"] == 403, denied.structuredContent
    assert q.get_conversation(OWNER, "Q:cross") == before
    assert q.get(g.ref) == claimed
    assert q.count("Q") == 1 and q.count(target) == 0
    q.grant(OWNER, target, WORKER, "write")
    if transport == "core":
        committed = q.commit_execution(WORKER, g.ref, **body)
    else:
        accepted = adapter.call("commit", {"ref": g.ref, **body})
        assert not accepted.isError, accepted.structuredContent
        committed = accepted.structuredContent["receipt"]
    assert committed["revision"] == 1
    assert q.count(target) == 1
    assert len(q.get_conversation(OWNER, "Q:cross")["commits"]) == 1


# G088 CSO NIT tests.

def test_oversized_commit_body_is_refused_and_stores_nothing(q, adapter):
    # NIT 2: the transport bound is removed only if core still refuses the body; pin that.
    q.grant(OWNER, "Q", WORKER, "write")
    q.create_conversation(OWNER, "Q", id="big", objective="finish", instructions="retain context")
    g = q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:big")
    claimed = q.claim(WORKER, g.ref)
    before = q.get_conversation(WORKER, "Q:big")
    body = {"ref": g.ref, "commit_id": "commit-big", "claim_generation": claimed.claim_generation,
            "expected_revision": 0, "response": "x" * 1_000_001}
    refused = adapter.call("commit", body)
    assert refused.isError, "an oversized commit body must be refused"
    assert refused.structuredContent["status"] in (400, 422)
    assert q.get_conversation(WORKER, "Q:big") == before
    from apuq.errors import NotFound
    with pytest.raises(NotFound):
        q.get_commit(WORKER, g.ref, "commit-big")


@pytest.mark.parametrize("field", ["claim_generation", "expected_revision"])
def test_commit_args_reject_negative_fences(field):
    # NIT 5: CommitArgs must bound both fences at ge=0, as ReleaseArgs and InputArgs do.
    from pydantic import ValidationError
    from apuq.mcp_server import CommitArgs
    valid = dict(ref="Q:c", commit_id="c1", claim_generation=0, expected_revision=0, response="r")
    CommitArgs(**valid)
    with pytest.raises(ValidationError):
        CommitArgs(**{**valid, field: -1})


def test_revoked_run_still_blocks_evidence_submission(q, adapter):
    # Guard for the narrowed run gate: complete has no core write check, so the MCP gate must still
    # refuse a claim holder whose run right was revoked after the claim.
    # Queue P has no APU type, so WORKER's only right there is the grant that is revoked.
    q.create_queue("P", OWNER, domain="test")
    q.grant(OWNER, "P", WORKER, "write")
    g = q.add_goal(OWNER, "P", "task", acceptance=acc())
    claimed = q.claim(WORKER, g.ref)
    q.revoke(OWNER, "P", WORKER, "write")
    refused = adapter.call("complete", {"ref": g.ref, "evidence": "sha 1",
                                         "claim_generation": claimed.claim_generation})
    assert refused.isError and refused.structuredContent["status"] == 403
    assert q.get(g.ref).state == "in_progress"


def test_mcp_commit_without_grant_answers_existing_and_missing_alike(q, pair):
    # Same probe on the MCP transport: a no-grant caller gets one 403 whether or not the goal exists.
    a, _, outsider = pair
    start(a)
    bound(a)
    claimed = ok(a.call("claim", {"queue": "Q"}))
    existing = refused(outsider.call("commit", commit_body(claimed, response="probe")), 403)
    missing = refused(outsider.call("commit", commit_body(claimed, ref="Q:999999", response="probe")), 403)
    assert existing == missing
    assert q.get_conversation(OWNER, "Q:c")["commits"] == []
