"""Unauthorized execution probes cannot distinguish absent and present goals."""
import pytest

from apuq.errors import APUQError, NotFound
from conftest import OWNER, WORKER, acc
from protocol_fixtures import conversation_q


CALLS = [
    lambda q, actor, ref: q.heartbeat(actor, ref, claim_generation=1),
    lambda q, actor, ref: q.release(actor, ref, claim_generation=1),
    lambda q, actor, ref: q.block(actor, ref, "credential", claim_generation=1),
    lambda q, actor, ref: q.report_usage(actor, ref, 1, claim_generation=1),
    lambda q, actor, ref: q.execution_input(actor, ref, 1),
]


@pytest.mark.parametrize("call", CALLS, ids=["heartbeat", "release", "block", "usage", "input"])
@pytest.mark.parametrize("bound", [False, True], ids=["ordinary", "conversation"])
def test_unauthorized_existing_and_missing_are_identical(request, call, bound):
    q = request.getfixturevalue("conversation_q" if bound else "q")
    fields = {}
    if bound:
        q.create_conversation(OWNER, "Q", id="c", objective="objective", instructions="instructions")
        fields["conversation"] = "Q:c"
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "task", acceptance=acc(), **fields).ref)
    before = q.get(g.ref)
    observed = []
    for ref in [g.ref, "Q:999999"]:
        with pytest.raises(APUQError) as caught:
            call(q, "outsider", ref)
        observed.append((caught.value.status, str(caught.value)))
    assert observed[0] == observed[1]
    assert observed[0][0] == 403
    assert q.get(g.ref) == before
    # A caller with write rights still gets an honest missing-goal response.
    with pytest.raises(NotFound):
        call(q, WORKER, "Q:999999")


def test_authorized_execution_and_heartbeat_still_work(conversation_q):
    q = conversation_q
    q.create_conversation(OWNER, "Q", id="c", objective="objective", instructions="instructions")
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:c").ref)
    assert q.execution_input(WORKER, g.ref, g.claim_generation)["goal"] == "task"
    assert q.heartbeat(WORKER, g.ref, claim_generation=g.claim_generation).worker == WORKER


@pytest.mark.parametrize("call", CALLS[:4], ids=["heartbeat", "release", "block", "usage"])
def test_run_only_worker_keeps_ordinary_execution_rights(q, call):
    q.grant(OWNER, "Q", "runner", "run")
    g = q.claim("runner", q.add_goal(OWNER, "Q", "ordinary task", acceptance=acc()).ref)
    result = call(q, "runner", g.ref)
    assert result.ref == g.ref


def test_run_only_does_not_gain_conversation_write(conversation_q):
    q = conversation_q
    from apuq.errors import MissingGrant
    q.grant(OWNER, "Q", "runner", "run")
    q.create_conversation(OWNER, "Q", id="c", objective="objective", instructions="instructions")
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:c").ref)
    for call in CALLS:
        with pytest.raises(MissingGrant):
            call(q, "runner", g.ref)


@pytest.mark.parametrize("bound", [False, True], ids=["ordinary", "conversation"])
def test_commit_without_write_refuses_existing_and_missing_identically(request, bound):
    q = request.getfixturevalue("conversation_q" if bound else "q")
    # A caller with no grant must not learn which goal ids exist: commit checks write before any goal lookup.
    fields = {}
    if bound:
        q.create_conversation(OWNER, "Q", id="c", objective="objective", instructions="instructions")
        fields["conversation"] = "Q:c"
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "task", acceptance=acc(), **fields).ref)
    before = q.get(g.ref)
    observed = []
    for ref in [g.ref, "Q:999999"]:
        with pytest.raises(APUQError) as caught:
            q.commit_execution("outsider", ref, commit_id="commit-x", claim_generation=g.claim_generation,
                               expected_revision=0, response="probe")
        observed.append((caught.value.status, str(caught.value)))
    assert observed[0] == observed[1]
    assert observed[0][0] == 403
    assert q.get(g.ref) == before


def test_commit_without_write_missing_queue_answers_like_existing_queue(q):
    # A missing queue and an existing queue with no grant must give the same refusal: 403 MissingGrant("write").
    # Before the fix, rights() raised NotFound for the missing queue, so the commit path leaked queue existence.
    from apuq.errors import MissingGrant
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "task", acceptance=acc()).ref)
    answers = []
    for ref in [g.ref, "NOPE:1"]:
        with pytest.raises(MissingGrant) as caught:
            q.commit_execution("outsider", ref, commit_id="commit-y", claim_generation=g.claim_generation,
                               expected_revision=0, response="probe")
        answers.append((caught.value.status, caught.value.__class__.__name__))
    assert answers[0] == answers[1] == (403, "MissingGrant")
    # The message names the queue the caller asked about, and nothing else differs.
    with pytest.raises(MissingGrant) as existing:
        q.commit_execution("outsider", g.ref, commit_id="commit-z", claim_generation=g.claim_generation,
                           expected_revision=0, response="probe")
    with pytest.raises(MissingGrant) as missing:
        q.commit_execution("outsider", "NOPE:1", commit_id="commit-z", claim_generation=g.claim_generation,
                           expected_revision=0, response="probe")
    assert str(existing.value) == "missing grant: write on Q for outsider"
    assert str(missing.value) == "missing grant: write on NOPE for outsider"
