"""Design §6 cross-queue send: lands by the sender's grant on B, carries origin, releases goal_done."""

from __future__ import annotations

import pytest

from apuq import MissingGrant

from conftest import OWNER, VERIFIER, WORKER, acc

B_OWNER = "owner-b"


@pytest.fixture
def ab(q):
    q.create_queue("B", B_OWNER, apu_type="b")
    q.grant(B_OWNER, "B", VERIFIER, "verify")
    src = q.add_goal(OWNER, "Q", "needs B's work", acceptance=acc())
    q.claim(WORKER, src.ref)
    return q, src


def test_send_without_grant_on_b_refused_and_b_unchanged(ab):
    q, src = ab
    with pytest.raises(MissingGrant) as e:
        q.send(WORKER, src.ref, "B", "B builds the part", acceptance=acc())
    assert str(e.value) == f"missing grant: write on B for {WORKER}"
    assert q.count("B") == 0


def test_send_with_propose_lands_proposed_with_origin(ab):
    q, src = ab
    q.grant(B_OWNER, "B", WORKER, "propose")
    sent = q.send(WORKER, src.ref, "B", "B builds the part", acceptance=acc())
    assert (sent.state, sent.origin) == ("proposed", src.ref)
    assert q.accept(B_OWNER, sent.ref).state == "todo"


def test_send_with_write_lands_todo_and_done_in_b_releases_goal_done_in_a(ab):
    q, src = ab
    q.grant(B_OWNER, "B", WORKER, "write")
    sent = q.send(WORKER, src.ref, "B", "B builds the part", acceptance=acc())
    assert (sent.state, sent.origin) == ("todo", src.ref)
    follow = q.add_goal(OWNER, "Q", "use B's part", acceptance=acc(),
                        guard=[f"goal_done({sent.ref})"])
    assert q.claim_next("w/2", "Q") is None  # guard does not hold yet
    q.claim("b/1", sent.ref)
    q.evidence("b/1", sent.ref, {"sha": "b1"})
    q.pass_(VERIFIER, sent.ref)
    note = q.log(src.ref)[-1]
    assert (note.event, note.detail) == ("sent_goal_done", {"goal": sent.ref})
    assert q.claim_next("w/2", "Q").ref == follow.ref


def test_only_worker_or_owner_of_a_goal_sends_from_it(ab):
    q, src = ab
    q.grant(B_OWNER, "B", "w/2", "write")
    with pytest.raises(Exception, match="needs worker or owner"):
        q.send("w/2", src.ref, "B", "not mine", acceptance=acc())
