"""Design §8.3, separate close (goal G004 acceptance 4)."""

from __future__ import annotations

import pytest

from apuq import InvalidGoal, MissingGrant, RoleRefused, StateRefused

from conftest import OWNER, VERIFIER, WORKER, acc, in_testing


def test_8_3_known_negative_worker_own_pass_refused(q):
    ref = in_testing(q)
    with pytest.raises(RoleRefused) as e:
        q.pass_(WORKER, ref)
    assert str(e.value).startswith(f"refused: pass on {ref} needs verifier; {WORKER} is not verifier")
    assert q.get(ref).state == "testing"


def test_8_3_known_negative_another_instance_of_worker_apu_pass_refused(q):
    ref = in_testing(q)
    q.grant(OWNER, "Q", "w/2", "verify")
    with pytest.raises(RoleRefused, match="needs verifier"):
        q.pass_("w/2", ref)
    assert q.get(ref).state == "testing"


def test_8_3_verifier_pass_closes(q):
    ref = in_testing(q)
    done = q.pass_(VERIFIER, ref, "ran the acceptance")
    assert done.state == "done"
    last = q.log(ref)[-1]
    assert (last.event, last.actor) == ("pass", VERIFIER)


def test_8_3_named_verifier_only(q):
    ref = in_testing(q, verifier="named-v")
    with pytest.raises(RoleRefused, match="the verifier is named-v"):
        q.pass_(VERIFIER, ref)
    assert q.pass_("named-v", ref).state == "done"


def test_8_3_unnamed_verifier_needs_verify_grant(q):
    ref = in_testing(q)
    with pytest.raises(MissingGrant, match="^missing grant: verify on Q for passer-by$"):
        q.pass_("passer-by", ref)


def test_8_3_verifier_fail_returns_to_worker(q):
    ref = in_testing(q)
    with pytest.raises(RoleRefused, match="needs verifier"):
        q.fail(WORKER, ref)
    g = q.fail(VERIFIER, ref, "known-negative not refused")
    assert g.state == "in_progress" and g.worker == WORKER
    q.evidence(WORKER, ref, {"sha": "fixed"})
    assert q.pass_(VERIFIER, ref).state == "done"


def test_8_3_owner_override_logged_with_reason(q):
    ref = in_testing(q)
    with pytest.raises(RoleRefused, match="needs owner"):
        q.override(WORKER, ref, "I am sure")
    with pytest.raises(RoleRefused, match="needs owner"):
        q.override(VERIFIER, ref, "I am sure")
    with pytest.raises(InvalidGoal, match="reason"):
        q.override(OWNER, ref, "  ")
    assert q.get(ref).state == "testing"
    done = q.override(OWNER, ref, "verifier unreachable; maintainer ran the checks")
    assert done.state == "done"
    last = q.log(ref)[-1]
    assert (last.event, last.actor) == ("override", OWNER)
    assert last.detail == {"reason": "verifier unreachable; maintainer ran the checks",
                           "from_state": "testing",
                           "result_sha256": None}  # result-field.md §5 R1: which result was accepted


def test_8_3_owner_override_from_in_progress(q):
    g = q.add_goal(OWNER, "Q", "overridden early", acceptance=acc())
    q.claim(WORKER, g.ref)
    assert q.override(OWNER, g.ref, "superseded by a manual fix").state == "done"
    with pytest.raises(StateRefused):
        q.override(OWNER, g.ref, "again")


def test_8_3_pass_only_from_testing(q):
    g = q.add_goal(OWNER, "Q", "not yet tested", acceptance=acc())
    q.claim(WORKER, g.ref)
    with pytest.raises(StateRefused, match="in state in_progress"):
        q.pass_(VERIFIER, g.ref)
