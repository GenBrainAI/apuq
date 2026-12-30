"""G032 publication, grant, fencing and compaction controls; no model claims."""
import concurrent.futures
import json

import pytest

from apuq import APUQ, SQLiteStore
from apuq.errors import Conflict, InvalidGoal, MissingGrant
from conftest import OWNER, WORKER, VERIFIER, acc
from protocol_fixtures import conversation_q as q


def conversation(q, **kw):
    return q.create_conversation(OWNER, "Q", id="c", objective="finish objective", instructions="retain instructions",
                                 context={"doc": "additional-context-marker"},
                                 messages=[{"role": "user", "content": "prior-message-marker"}], **kw)


def goal(q, **kw):
    return q.add_goal(OWNER, "Q", "first task", acceptance=acc(), conversation="Q:c",
                      instructions="task-instruction-marker", context_refs=["doc"], **kw)


def publish(q, g, **kw):
    fields = dict(commit_id="commit-1", claim_generation=g.claim_generation,
                  expected_revision=0, response="result-marker")
    fields.update(kw)
    return q.commit_execution(g.worker, g.ref, **fields)


def test_atomic_chain_restart_receipt_and_no_duplicate_publication(q, db, clock):
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    inp = q.execution_input(WORKER, g.ref, g.claim_generation)
    assert inp["context"] == {"doc": "additional-context-marker"}
    assert inp["instructions"] == "task-instruction-marker"
    assert inp["messages"][0]["content"] == "prior-message-marker"
    followups = [{"queue": "Q", "goal": "second task", "acceptance": acc(), "instructions": "next instruction"}]
    r = publish(q, g, followups=followups)
    assert q.get(g.ref).state == "testing"
    with pytest.raises(Exception, match="verifier"):
        q.pass_(WORKER, g.ref)
    q.pass_(VERIFIER, g.ref)
    q.store.close()
    q = APUQ(SQLiteStore(db), clock=clock)
    assert q.get_commit(WORKER, g.ref, "commit-1") == r
    assert publish(q, g, followups=followups) == r
    assert q.count("Q") == 2
    assert len(q.get_conversation(VERIFIER, "Q:c")["commits"]) == 1
    with pytest.raises(Conflict):
        publish(q, g, response="different")
    with pytest.raises(Conflict):
        publish(q, g, commit_id="different")
    b = q.claim("w/2", r["followups"][0]["ref"])
    assert b.origin == g.ref and b.context_revision == 1
    assert q.execution_input("w/2", b.ref, b.claim_generation)["messages"][-1]["content"] == "result-marker"
    r2 = publish(q, b, expected_revision=1, response="final response")
    assert r2["followups"] == [] and r2["revision"] == 2


def test_denied_followup_rolls_back_response_revision_and_all_children(q):
    conversation(q)
    q.create_queue("B", "other-owner", protocol="conversation")
    g = q.claim(WORKER, goal(q).ref)
    children = [{"queue": "Q", "goal": "allowed child", "acceptance": acc()},
                {"queue": "B", "goal": "forbidden child", "acceptance": acc()}]
    with pytest.raises(MissingGrant):
        publish(q, g, followups=children)
    assert q.count("Q") == 1 and q.count("B") == 0
    assert q.get_conversation(OWNER, "Q:c")["revision"] == 0
    assert q.get(g.ref).state == "in_progress"
    q.grant("other-owner", "B", WORKER, "write")
    r = publish(q, g, followups=children)
    assert len(r["followups"]) == 2
    q.revoke("other-owner", "B", WORKER, "write")
    with pytest.raises(MissingGrant):
        q.get_commit(WORKER, g.ref, "commit-1")


def test_transaction_failure_after_child_creation_is_not_partial(q, monkeypatch):
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    original = q.store.put_record
    def fail(kind, key, data, **kw):
        if kind == "execution":
            raise RuntimeError("injected storage failure")
        return original(kind, key, data, **kw)
    with monkeypatch.context() as m:
        m.setattr(q.store, "put_record", fail)
        with pytest.raises(RuntimeError, match="injected"):
            publish(q, g, followups=[{"queue": "Q", "goal": "child", "acceptance": acc()}])
    assert q.count("Q") == 1
    assert q.get_conversation(OWNER, "Q:c")["revision"] == 0
    assert q.get(g.ref).state == "in_progress"
    assert publish(q, g)["revision"] == 1


def test_generation_fences_reused_identity_and_heartbeat(q, clock):
    conversation(q)
    old = q.claim(WORKER, goal(q).ref)
    clock.advance(601)
    new = q.claim(WORKER, old.ref)
    assert new.claim_generation == old.claim_generation + 1
    with pytest.raises(Conflict, match="generation"):
        publish(q, old)
    for method in (q.heartbeat, q.release):
        with pytest.raises(Conflict, match="generation"):
            method(WORKER, old.ref, claim_generation=old.claim_generation)
    q.heartbeat(WORKER, new.ref, claim_generation=new.claim_generation)
    assert publish(q, new)["revision"] == 1


def test_expired_and_cancelled_execution_cannot_publish(q, clock):
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    clock.advance(601)
    with pytest.raises(Conflict, match="lease"):
        publish(q, g)
    new = q.claim(WORKER, g.ref)
    q.cancel(OWNER, new.ref, "cancel")
    with pytest.raises(Conflict, match="lease"):
        publish(q, new)


def test_conflicting_conversation_commits_explicit_retry(q, db, clock):
    conversation(q)
    a = q.claim(WORKER, goal(q).ref)
    b = q.claim("w/2", goal(q).ref)
    def run(g):
        service = APUQ(SQLiteStore(db), clock=clock)
        try:
            return publish(service, g)
        except Conflict:
            return "conflict"
        finally:
            service.store.close()
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run, [a, b]))
    assert sum(r == "conflict" for r in results) == 1
    loser = [a, b][results.index("conflict")]
    inp = q.execution_input(loser.worker, loser.ref, loser.claim_generation)
    assert inp["revision"] == 1
    publish(q, loser, expected_revision=1, response="re-executed result")
    c = q.get_conversation(OWNER, "Q:c")
    assert c["revision"] == 2 and len(c["commits"]) == 2


def test_missing_context_budget_and_grants_are_refused(q):
    conversation(q, context_budget_chars=10)
    with pytest.raises(InvalidGoal, match="reference"):
        q.add_goal(OWNER, "Q", "missing", acceptance=acc(), conversation="Q:c", context_refs=["absent"])
    assert q.count("Q") == 0
    with pytest.raises(MissingGrant):
        q.get_conversation("outsider", "Q:c")
    with pytest.raises(MissingGrant):
        q.create_conversation("outsider", "Q", id="denied", objective="x", instructions="")
    g = q.claim(WORKER, goal(q).ref)
    with pytest.raises(InvalidGoal, match="budget"):
        q.execution_input(WORKER, g.ref, g.claim_generation)
    with pytest.raises(InvalidGoal, match="atomic"):
        q.evidence(WORKER, g.ref, {"text": "bypass"})


def test_compaction_preserves_history_and_required_pending_instructions(q):
    conversation(q, required_markers=["decision-marker"])
    a = q.claim(WORKER, goal(q).ref)
    pending = goal(q)
    summary = f"decision-marker {pending.goal} {pending.instructions}"
    with pytest.raises(InvalidGoal, match="omits"):
        publish(q, a, response="long response " * 100,
                compaction={"requested_by_model": True, "summary": "missing markers"})
    assert q.get_conversation(OWNER, "Q:c")["revision"] == 0
    r = publish(q, a, response="long response " * 100,
                compaction={"requested_by_model": True, "summary": summary})
    c = q.get_conversation(OWNER, "Q:c")
    assert c["revisions"][0]["messages"][0]["content"] == "prior-message-marker"
    assert c["revisions"][1]["response"] == "long response " * 100
    assert c["revisions"][1]["summary"] == summary
    b = q.claim("w/2", pending.ref)
    i = q.execution_input("w/2", b.ref, b.claim_generation)
    assert i["summary"] == summary and i["messages"] == []
    assert i["conversation_instructions"] == "retain instructions"
    assert i["context"]["doc"] == "additional-context-marker"
    publish(q, b, expected_revision=r["revision"], response="after compact")
    assert q.get_conversation(OWNER, "Q:c")["revisions"][2]["messages"][-1]["content"] == "after compact"


def test_limits_refuse_continuation_but_allow_response_only(q):
    conversation(q, max_followups=0, max_depth=0)
    g = q.claim(WORKER, goal(q).ref)
    with pytest.raises(InvalidGoal, match="limit"):
        publish(q, g, followups=[{"queue": "Q", "goal": "child", "acceptance": acc()}])
    assert publish(q, g)["followups"] == []


def test_http_conversation_commit_readback_and_protected_reads(server):
    from conftest import http_queue, OUTSIDER
    http_queue(server, "rolling", protocol="conversation")
    with server.client(OWNER) as o, server.client(WORKER) as w, server.client(VERIFIER) as v, server.client(OUTSIDER) as no:
        r = o.post("/queues/rolling/conversations", json={"id": "c", "objective": "http objective", "context": {"doc": "context-marker"}})
        assert r.status_code == 201, r.text
        r = o.post("/queues/rolling/goals", json={"goal": "http task", "acceptance": acc(), "conversation": "rolling:c", "context_refs": ["doc"]})
        assert r.status_code == 201, r.text
        ref = r.json()["ref"]
        g = w.post(f"/goals/{ref}/claim").json()
        generation = g["claim_generation"]
        inp = w.get(f"/goals/{ref}/input", params={"claim_generation": generation})
        assert inp.status_code == 200 and inp.json()["context"]["doc"] == "context-marker"
        assert w.post(f"/goals/{ref}/transition", json={"action": "heartbeat"}).status_code == 409
        assert w.post(f"/goals/{ref}/transition", json={"action": "heartbeat", "claim_generation": generation}).status_code == 200
        body = {"commit_id": "http-commit", "claim_generation": generation, "expected_revision": 0, "response": "http result"}
        result = w.post(f"/goals/{ref}/commit", json=body)
        assert result.status_code == 200, result.text
        assert w.post(f"/goals/{ref}/commit", json=body).json() == result.json()
        for path in [f"/goals/{ref}", f"/goals/{ref}/log", "/queues/rolling/conversations/c", f"/goals/{ref}/commits/http-commit"]:
            denied = no.get(path)
            assert denied.status_code == 403, (path, denied.text)
            assert "http result" not in denied.text and "context-marker" not in denied.text
        assert v.get(f"/goals/{ref}/commits/http-commit").json() == result.json()
        hidden = no.get("/queues/rolling/goals")
        # No grant at all: main's view check (#15/#16) refuses the list, with nothing leaked. Merged on #33
        # (B-0471); at 47ebbb8 this listed 200 []. The view-only filter is test_reconcile_12_33.
        assert hidden.status_code == 403 and "http task" not in hidden.text
        assert w.post(f"/goals/{ref}/transition", json={"action": "pass"}).status_code == 403
        assert v.post(f"/goals/{ref}/transition", json={"action": "pass"}).json()["state"] == "done"


def test_receipt_fingerprint_and_same_commit_race(q, db, clock):
    import hashlib
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    body = dict(commit_id="unicode", claim_generation=g.claim_generation, expected_revision=0,
                response="résultat ✓", followups=[], compaction=None)
    expected = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
    def run():
        other = APUQ(SQLiteStore(db), clock=clock)
        try:
            return other.commit_execution(WORKER, g.ref, **body)
        finally:
            other.store.close()
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda _: run(), range(2)))
    assert a == b and a['request_sha256'] == expected and a['actor'] == WORKER
    assert len(q.get_conversation(OWNER, "Q:c")['commits']) == 1


def test_hard_budget_rejection_preserves_usable_input_and_valid_compaction(q):
    conversation(q, context_budget_chars=1200)
    g = q.claim(WORKER, goal(q).ref)
    assert q.execution_input(WORKER, g.ref, g.claim_generation)['input_chars'] < 1200
    with pytest.raises(InvalidGoal, match="budget"):
        publish(q, g, response="large answer " * 150)
    assert q.get_conversation(OWNER, 'Q:c')['revision'] == 0
    assert q.execution_input(WORKER, g.ref, g.claim_generation)['revision'] == 0
    r = publish(q, g, response="large answer " * 150,
                compaction={'requested_by_model': True, 'summary': 'short summary'})
    assert r['revision'] == 1
    assert q.get_conversation(OWNER, 'Q:c')['revisions'][1]['response'] == "large answer " * 150


def test_revision_conflict_http_is_machine_readable(server):
    from conftest import http_queue
    http_queue(server, "conflicts", protocol="conversation")
    with server.client(OWNER) as o, server.client(WORKER) as w, server.client('w/2') as w2:
        o.post('/queues/conflicts/conversations', json={'id': 'c', 'objective': 'objective'}).raise_for_status()
        refs = [o.post('/queues/conflicts/goals', json={'goal': 'task', 'acceptance': acc(), 'conversation': 'conflicts:c'}).json()['ref'] for _ in range(2)]
        goals = [client.post(f'/goals/{ref}/claim').json() for client, ref in zip([w, w2], refs)]
        for index, (client, ref, g) in enumerate(zip([w, w2], refs, goals)):
            r = client.post(f'/goals/{ref}/commit', json={'commit_id': 'r', 'claim_generation': g['claim_generation'], 'expected_revision': 0, 'response': 'result'})
            if index == 0:
                assert r.status_code == 200
            else:
                assert r.status_code == 409 and r.json()['error'] == 'RevisionConflict'
                assert r.json()['current_revision'] == 1


def test_migration_preserves_legacy_goal(tmp_path, q):
    import sqlite3
    from dataclasses import asdict
    from apuq.store import SCHEMA
    q.create_queue('legacyQ', OWNER, apu_type='w')
    old = q.add_goal(OWNER, 'legacyQ', 'legacy', acceptance=acc())
    db = str(tmp_path / 'legacy.db')
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)  # Original goals schema, before additive migration.
    c.execute('INSERT INTO queues VALUES (?,?,?,?,?)', ('legacyQ', OWNER, 'test', 'w', 3))
    fields = SQLiteStore._encode(asdict(old))
    actual = {r[1] for r in c.execute('PRAGMA table_info(goals)')}
    fields = {k: v for k, v in fields.items() if k in actual}
    c.execute(f"INSERT INTO goals ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})", tuple(fields.values()))
    c.commit(); c.close()
    service = APUQ(SQLiteStore(db))
    loaded = service.get(old.ref)
    assert loaded.goal == 'legacy' and loaded.conversation is None and loaded.claim_generation == 0
    assert service.claim(WORKER, old.ref).claim_generation == 1
    service.store.close()


def test_verifier_rejection_requires_fresh_execution_preserves_original_receipt(q):
    conversation(q)
    old = q.claim(WORKER, goal(q).ref)
    first = publish(q, old)
    rejected = q.fail(VERIFIER, old.ref, 'correct the answer')
    assert rejected.state == 'todo'
    new = q.claim('w/2', old.ref)
    assert new.claim_generation > old.claim_generation
    with pytest.raises(Conflict, match='generation'):
        publish(q, old, commit_id='stale-correction', expected_revision=1)
    corrected = publish(q, new, commit_id='correction', expected_revision=1, response='corrected answer')
    assert corrected['state'] == 'testing' and corrected['revision'] == 2
    assert q.get_commit(WORKER, old.ref, 'commit-1') == first
    assert q.get(old.ref).evidence['commit_id'] == 'correction'
    assert q.pass_(VERIFIER, old.ref).state == 'done'
    assert len(q.get_conversation(OWNER, 'Q:c')['commits']) == 2


def test_http_target_revocation_blocks_every_history_route(server):
    from conftest import http_queue, OUTSIDER
    http_queue(server, 'revocationA', protocol="conversation")
    http_queue(server, 'revocationB', apu_type='other', protocol="conversation")
    with server.client(OWNER) as o, server.client(OUTSIDER) as w:
        o.post('/queues/revocationA/grants', json={'principal': OUTSIDER, 'right': 'write'}).raise_for_status()
        o.post('/queues/revocationA/conversations', json={'id': 'c', 'objective': 'objective'}).raise_for_status()
        r = o.post('/queues/revocationA/goals', json={'goal': 'first', 'acceptance': acc(), 'conversation': 'revocationA:c'})
        ref = r.json()['ref']
        generation = w.post(f'/goals/{ref}/claim').json()['claim_generation']
        o.post('/queues/revocationB/grants', json={'principal': OUTSIDER, 'right': 'write'}).raise_for_status()
        body = {'commit_id': 'one', 'claim_generation': generation, 'expected_revision': 0,
                'response': 'protected-result-marker', 'followups': [{'queue': 'revocationB', 'goal': 'child', 'acceptance': acc()}]}
        result = w.post(f'/goals/{ref}/commit', json=body)
        assert result.status_code == 200, result.text
        paths = [f'/goals/{ref}/commits/one', '/queues/revocationA/conversations/c',
                 f'/goals/{ref}', f'/goals/{ref}/log']
        for path in paths:
            assert w.get(path).status_code == 200, path
        o.delete(f'/queues/revocationB/grants/{OUTSIDER}/write').raise_for_status()
        for path in paths:
            denied = w.get(path)
            assert denied.status_code == 403, (path, denied.text)
            assert 'protected-result-marker' not in denied.text and 'revocationB:1' not in denied.text
        hidden = w.get('/queues/revocationA/goals')
        assert hidden.status_code == 200 and hidden.json()['goals'] == []
        assert 'protected-result-marker' not in hidden.text and ref not in hidden.text
        # A separate readable conversation and a legacy task remain discoverable.
        o.post('/queues/revocationA/conversations', json={'id': 'visible', 'objective': 'visible'}).raise_for_status()
        visible = o.post('/queues/revocationA/goals', json={'goal': 'visible task', 'acceptance': acc(),
            'conversation': 'revocationA:visible'}).json()['ref']
        from protocol_fixtures import legacy_ordinary
        legacy_store = APUQ(SQLiteStore(server.db))
        legacy = legacy_ordinary(legacy_store, 'revocationA', 'legacy task', acceptance=acc()).ref
        legacy_store.store.close()
        mixed = w.get('/queues/revocationA/goals')
        assert mixed.status_code == 200
        assert {g['ref'] for g in mixed.json()['goals']} == {visible, legacy}
        assert w.get('/queues/revocationA/goals?state=testing').json()['goals'] == []
        assert w.get('/queues/does-not-exist/goals').status_code == 403  # existence-blind (audit F2)
        assert w.post(f'/goals/{ref}/commit', json=body).status_code == 403
        o.post('/queues/revocationB/grants', json={'principal': OUTSIDER, 'right': 'write'}).raise_for_status()
        assert w.get('/queues/revocationA/conversations/c').status_code == 200
        assert {g['ref'] for g in w.get('/queues/revocationA/goals').json()['goals']} == {ref, visible, legacy}
        o.delete(f'/queues/revocationA/grants/{OUTSIDER}/write').raise_for_status()
        # With no grant left on the queue, the list is refused (main's view check, B-0471). At 47ebbb8 it
        # still listed the ordinary goal `legacy` to a principal without view: the trap the merge closes.
        assert w.get('/queues/revocationA/goals').status_code == 403
        assert w.get(f'/goals/{visible}').status_code == 403


def test_http_revokes_worker_instance_principal(server):
    with server.client(OWNER) as o, server.client(WORKER) as w:
        o.post('/queues', json={'name': 'slash-revoke'}).raise_for_status()
        o.post('/queues/slash-revoke/grants', json={'principal': WORKER, 'right': 'write'}).raise_for_status()
        body = {'goal': 'allowed before revocation', 'acceptance': acc()}
        assert w.post('/queues/slash-revoke/goals', json=body).status_code == 201
        # A non-owner cannot revoke even when the path now parses an instance name.
        assert w.delete(f'/queues/slash-revoke/grants/{WORKER}/write').status_code == 403
        assert o.delete(f'/queues/slash-revoke/grants/{WORKER}/write').status_code == 200
        denied = w.post('/queues/slash-revoke/goals', json=body)
        assert denied.status_code == 403
        assert denied.json()['missing_grant'] == {'right': 'write', 'queue': 'slash-revoke', 'principal': WORKER}
        assert len(o.get('/queues/slash-revoke/goals').json()['goals']) == 1


def test_repeated_compaction_counts_previous_active_summary(q):
    conversation(q)
    a = q.claim(WORKER, goal(q).ref)
    pending = goal(q)
    markers = f'{pending.goal} {pending.instructions}'
    publish(q, a, response='large result ' * 500,
            compaction={'requested_by_model': True, 'summary': markers + ' condensed detail' * 70})
    b = q.claim('w/2', pending.ref)
    result = publish(q, b, expected_revision=1, response='x',
                     compaction={'requested_by_model': True, 'summary': markers + ' retained decision' * 5})
    assert result['revision'] == 2
    c = q.get_conversation(OWNER, 'Q:c')
    assert c['revisions'][2]['summary'] == markers + ' retained decision' * 5
    assert c['revisions'][1]['response'] == 'large result ' * 500


@pytest.mark.parametrize('invalid', [{'priority': float('nan')}, {'assignee': 1}, {'constraints': {'not': 'text'}}])
def test_invalid_followup_fields_leave_commit_unpublished(q, invalid):
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    with pytest.raises(InvalidGoal):
        publish(q, g, followups=[{'queue': 'Q', 'goal': 'child', 'acceptance': acc(), **invalid}])
    assert q.get_conversation(OWNER, 'Q:c')['revision'] == 0 and q.count('Q') == 1


@pytest.mark.parametrize("budget", [10, 20])
def test_input_budget_refusal_retains_claim_until_explicit_release(q, db, clock, budget):
    """Pin the existing two-call semantics for the G088 design decision."""
    conversation(q, context_budget_chars=budget)
    original = goal(q)
    claimed = q.claim_next(WORKER, "Q")
    assert claimed.ref == original.ref
    before = q.get_conversation(OWNER, "Q:c")
    with pytest.raises(InvalidGoal, match="budget"):
        q.execution_input(WORKER, claimed.ref, claimed.claim_generation)
    # A new service instance sees the live lease: refusal did not undo claim.
    restarted = APUQ(SQLiteStore(db), clock=clock)
    assert restarted.get(claimed.ref) == claimed
    assert restarted.get_conversation(OWNER, "Q:c") == before
    assert restarted.claim_next("w/2", "Q") is None
    with pytest.raises(Conflict):
        restarted.release(WORKER, claimed.ref, claim_generation=claimed.claim_generation + 1)
    assert restarted.get(claimed.ref) == claimed
    restarted.release(WORKER, claimed.ref, claim_generation=claimed.claim_generation)
    next_claim = restarted.claim_next("w/2", "Q")
    assert next_claim.ref == claimed.ref
    assert next_claim.claim_generation > claimed.claim_generation
