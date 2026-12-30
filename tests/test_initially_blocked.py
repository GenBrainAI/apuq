"""An imported hold must exist before a worker can observe the new goal."""
import pytest
from apuq.errors import InvalidGoal, MissingGrant, RoleRefused, StateRefused
from conftest import OWNER, WORKER, acc


def test_hold_is_atomic_and_only_owner_can_release(q):
    q.grant(OWNER, "Q", WORKER, "write")
    held = q.add_goal(WORKER, "Q", "held", acceptance=acc(), initially_blocked=True)
    assert held.state == "blocked" and held.worker is None
    assert q.store.log("Q", held.id)[0].detail["state"] == "blocked"
    with pytest.raises(StateRefused):
        q.claim(WORKER, held.ref)
    with pytest.raises(RoleRefused):
        q.unblock(WORKER, held.ref)
    assert q.unblock(OWNER, held.ref).state == "todo"
    assert q.claim(WORKER, held.ref).state == "in_progress"


def test_proposer_cannot_bypass_acceptance_using_hold(q):
    q.grant(OWNER, "Q", "proposer", "propose")
    before = q.count("Q")
    with pytest.raises(MissingGrant):
        q.add_goal("proposer", "Q", "held", acceptance=acc(), initially_blocked=True)
    assert q.count("Q") == before
    assert q.add_goal("proposer", "Q", "ordinary", acceptance=acc()).state == "proposed"


@pytest.mark.parametrize("value", ["false", 1, None])
def test_initial_hold_requires_boolean(q, value):
    with pytest.raises(InvalidGoal):
        q.add_goal(OWNER, "Q", "bad", acceptance=acc(), initially_blocked=value)
