"""Design §8.1, writer grant (goal G004 acceptance 2), and the rest of §6 grants."""

from __future__ import annotations

import pytest

from apuq import MissingGrant, RoleRefused

from conftest import OWNER, acc

P = "principal-p"


def test_8_1_known_negative_write_without_grant_refused_and_queue_unchanged(q):
    before = q.count("Q")
    log_before = len(q.log(queue="Q"))
    with pytest.raises(MissingGrant) as e:
        q.add_goal(P, "Q", "P's outcome", acceptance=acc())
    assert str(e.value) == f"missing grant: write on Q for {P}"
    assert e.value.status == 403
    assert q.count("Q") == before
    assert len(q.log(queue="Q")) == log_before


def test_8_1_positive_after_owner_grants_write_send_lands_todo(q):
    with pytest.raises(MissingGrant, match=f"^missing grant: write on Q for {P}$"):
        q.add_goal(P, "Q", "P's outcome", acceptance=acc())
    q.grant(OWNER, "Q", P, "write")
    g = q.add_goal(P, "Q", "P's outcome", acceptance=acc())
    assert g.state == "todo"
    assert q.count("Q") == 1
    assert [e.event for e in q.log(g.ref)] == ["created"]
    assert q.log(g.ref)[0].actor == P


def test_8_1_propose_grant_lands_proposed_and_waits_for_owner(q):
    q.grant(OWNER, "Q", P, "propose")
    g = q.add_goal(P, "Q", "P's proposal", acceptance=acc())
    assert g.state == "proposed"
    with pytest.raises(RoleRefused, match="needs owner"):
        q.accept(P, g.ref)
    assert q.accept(OWNER, g.ref).state == "todo"
    d = q.add_goal(P, "Q", "another proposal", acceptance=acc())
    assert q.decline(OWNER, d.ref, "out of scope").state == "declined"


def test_8_1_only_owner_grants_and_revokes_each_logged(q):
    q.grant(OWNER, "Q", P, "write")
    with pytest.raises(RoleRefused, match="^refused: grant on Q needs owner; principal-p is not owner$"):
        q.grant(P, "Q", "someone-else", "write")
    with pytest.raises(RoleRefused, match="needs owner"):
        q.revoke(P, "Q", P, "write")
    q.revoke(OWNER, "Q", P, "write")
    with pytest.raises(MissingGrant, match=f"^missing grant: write on Q for {P}$"):
        q.add_goal(P, "Q", "after revoke", acceptance=acc())
    events = [(e.event, e.actor, e.detail.get("principal")) for e in q.log(queue="Q")
              if e.event in ("grant", "revoke") and e.detail.get("principal") == P]
    assert events == [("grant", OWNER, P), ("revoke", OWNER, P)]


def test_8_1_apu_type_instances_hold_write_on_own_queue(q):
    assert "write" in q.rights("Q", "w/7")
    assert q.add_goal("w/7", "Q", "an instance adds a goal", acceptance=acc()).state == "todo"
    with pytest.raises(MissingGrant, match="^missing grant: write on Q for x/1$"):
        q.add_goal("x/1", "Q", "another APU's instance", acceptance=acc())


def test_8_1_a_grant_names_an_identity_not_a_prefix(q):
    q.grant(OWNER, "Q", "p", "write")
    with pytest.raises(MissingGrant, match="^missing grant: write on Q for p/2$"):
        q.add_goal("p/2", "Q", "not the granted identity", acceptance=acc())
