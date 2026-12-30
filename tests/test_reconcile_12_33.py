"""apuq#12 (G032 conversations) merged onto apuq#33 (claim fencing): one claim_generation (B-0471).

Acceptance, from planning seeds/apuq/evidence/apuq12-vs-33-reconcile.md:
1. An ordinary goal read without ``view`` stays 403: require_access(view) AND goal_read both run.
2. An ordinary goal GET stays 200 and carries the conversation keys (S.Goal extended).
3. A conversation claim and an ordinary claim both bump the generation.
4. A stale generation gets 409 (StaleClaim) on both kinds of goal.
"""
from __future__ import annotations

import pytest

from apuq.errors import StaleClaim
from apuq.model import LEASE_SECONDS
from conftest import OUTSIDER, OWNER, VERIFIER, WORKER, acc, http_queue

CONVERSATION_KEYS = ("conversation", "context_revision", "instructions", "context_refs", "continuation_depth")


def conversation_goal(q):
    q.create_queue("C", OWNER, apu_type="w", protocol="conversation")
    q.create_conversation(OWNER, "C", id="c", objective="objective", instructions="keep",
                          context={"doc": "context-marker"})
    return q.add_goal(OWNER, "C", "conversation task", acceptance=acc(), conversation="C:c",
                      context_refs=["doc"]).ref


def ordinary_goal(q):
    return q.add_goal(OWNER, "Q", "ordinary task", acceptance=acc()).ref


# 3. both kinds of claim bump the generation, in the claim itself

def test_conversation_and_ordinary_claims_both_bump_the_generation(q, clock):
    q.grant(OWNER, "Q", WORKER, "write")  # a conversation worker needs write (apuq#12 _execution_lease)
    refs = {"ordinary": ordinary_goal(q), "conversation": conversation_goal(q)}
    for kind, ref in refs.items():
        assert q.get(ref).claim_generation == 0, kind
        assert q.claim(WORKER, ref).claim_generation == 1, kind
    clock.advance(LEASE_SECONDS + 1)
    for kind, ref in refs.items():
        assert q.claim(WORKER, ref).claim_generation == 2, kind   # the re-claim sweeps the expired lease


# 4. a stale generation is a 409 StaleClaim on both, and writes nothing

def test_stale_generation_is_staleclaim_on_both_kinds_of_goal(q, clock):
    q.grant(OWNER, "Q", WORKER, "write")
    for kind, ref in {"ordinary": ordinary_goal(q), "conversation": conversation_goal(q)}.items():
        q.claim(WORKER, ref)
        clock.advance(LEASE_SECONDS + 1)
        g = q.claim(WORKER, ref)                       # generation 2 now; 1 is the stale execution
        before = q.get(ref).version
        with pytest.raises(StaleClaim) as caught:
            q.heartbeat(WORKER, ref, claim_generation=1)
        assert (caught.value.current, caught.value.presented) == (2, 1), kind
        with pytest.raises(StaleClaim):
            q.release(WORKER, ref, claim_generation=1)
        assert q.get(ref).version == before, kind      # nothing written
        assert q.heartbeat(WORKER, ref, claim_generation=g.claim_generation).state == "in_progress", kind


def test_omitted_generation_conversation_refused_ordinary_accepted_in_release_n(q):
    q.grant(OWNER, "Q", WORKER, "write")
    ordinary, conv = ordinary_goal(q), conversation_goal(q)
    q.claim(WORKER, ordinary)
    q.claim(WORKER, conv)
    assert q.heartbeat(WORKER, ordinary).state == "in_progress"   # apuq#33 release N: optional
    with pytest.raises(StaleClaim):
        q.heartbeat(WORKER, conv)                                    # apuq#12: required on a conversation


def test_stale_generation_is_409_over_http_on_both(server):
    http_queue(server, "fence12")
    http_queue(server, "fenceconv12", protocol="conversation")
    with server.client(OWNER) as o, server.client(WORKER) as w:
        assert o.post("/queues/fence12/grants", json={"principal": WORKER, "right": "write"}).status_code == 201
        assert o.post("/queues/fenceconv12/conversations",
                      json={"id": "c", "objective": "o", "context": {"doc": "d"}}).status_code == 201
        refs = [o.post("/queues/fence12/goals", json={"goal": "ordinary", "acceptance": acc()}).json()["ref"],
                o.post("/queues/fenceconv12/goals", json={"goal": "conv", "acceptance": acc(),
                                                      "conversation": "fenceconv12:c", "context_refs": ["doc"]}).json()["ref"]]
        for ref in refs:
            g = w.post(f"/goals/{ref}/claim").json()
            stale = w.post(f"/goals/{ref}/transition",
                           json={"action": "heartbeat", "claim_generation": g["claim_generation"] + 1})
            assert stale.status_code == 409, (ref, stale.text)
            assert stale.json().get("claim_generation") == g["claim_generation"], stale.text
            ok = w.post(f"/goals/{ref}/transition",
                        json={"action": "heartbeat", "claim_generation": g["claim_generation"]})
            assert ok.status_code == 200, ok.text


# 1. an ordinary goal read without view stays 403 (main's view check is kept beside goal_read)

def test_ordinary_goal_reads_without_view_are_403(server):
    http_queue(server, "view12")
    with server.client(OWNER) as o, server.client(OUTSIDER) as no:
        ref = o.post("/queues/view12/goals", json={"goal": "ordinary", "acceptance": acc()}).json()["ref"]
        for path in (f"/goals/{ref}", f"/goals/{ref}/log", "/queues/view12/goals"):
            r = no.get(path)
            assert r.status_code == 403, (path, r.text)
            assert "ordinary" not in r.text
        assert o.post("/queues/view12/grants", json={"principal": OUTSIDER, "right": "view"}).status_code == 201
        for path in (f"/goals/{ref}", f"/goals/{ref}/log", "/queues/view12/goals"):
            assert no.get(path).status_code == 200, path        # the positive control: view is enough


def test_view_without_conversation_access_lists_ordinary_goals_only(server):
    http_queue(server, "filter12", protocol="conversation")
    with server.client(OWNER) as o, server.client(OUTSIDER) as no:
        assert o.post("/queues/filter12/conversations",
                      json={"id": "c", "objective": "o", "context": {"doc": "d"}}).status_code == 201

        conv = o.post("/queues/filter12/goals", json={"goal": "conv", "acceptance": acc(),
                                                      "conversation": "filter12:c", "context_refs": ["doc"]}).json()["ref"]
        from apuq import APUQ, SQLiteStore
        from protocol_fixtures import legacy_ordinary
        legacy_store = APUQ(SQLiteStore(server.db))
        ordinary = legacy_ordinary(legacy_store, "filter12", "ordinary", acceptance=acc()).ref
        legacy_store.store.close()
        assert o.post("/queues/filter12/grants", json={"principal": OUTSIDER, "right": "view"}).status_code == 201
        listed = no.get("/queues/filter12/goals")
        assert listed.status_code == 200
        assert [g["ref"] for g in listed.json()["goals"]] == [ordinary]   # the conversation goal is filtered
        assert no.get(f"/goals/{conv}").status_code == 403


# 2. an ordinary goal GET stays 200 and carries the conversation keys

def test_ordinary_goal_get_is_200_with_the_conversation_keys(server):
    http_queue(server, "keys12")
    with server.client(OWNER) as o:
        ref = o.post("/queues/keys12/goals", json={"goal": "ordinary", "acceptance": acc()}).json()["ref"]
        r = o.get(f"/goals/{ref}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["claim_generation"] == 0
        assert {k: body[k] for k in CONVERSATION_KEYS} == {
            "conversation": None, "context_revision": None, "instructions": "", "context_refs": [],
            "continuation_depth": 0}
