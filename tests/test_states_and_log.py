"""Design §2, §3 and §5: the record, the state machine with role checks, the log, the budget."""

from __future__ import annotations

import sqlite3

import pytest

from apuq import InvalidGoal, RoleRefused, StateRefused

from conftest import OWNER, VERIFIER, WORKER, acc


def test_refused_move_names_the_role(q):
    g = q.add_goal(OWNER, "Q", "x", acceptance=acc())
    q.claim(WORKER, g.ref)
    with pytest.raises(RoleRefused, match=f"^refused: evidence on {g.ref} needs worker; w/2 is not"):
        q.evidence("w/2", g.ref, {"sha": "x"})
    with pytest.raises(RoleRefused, match=f"^refused: cancel on {g.ref} needs owner; {WORKER} is not"):
        q.cancel(WORKER, g.ref)


def test_block_and_unblock_back_to_in_progress_while_lease_live(q, clock):
    g = q.add_goal(OWNER, "Q", "needs a key", acceptance=acc())
    q.claim(WORKER, g.ref)
    with pytest.raises(InvalidGoal):
        q.block(WORKER, g.ref, "boredom")
    assert q.block(WORKER, g.ref, "credential", "vendor key").state == "blocked"
    with pytest.raises(RoleRefused, match="needs owner"):
        q.unblock(WORKER, g.ref)
    clock.advance(60)
    u = q.unblock(OWNER, g.ref, "key landed")
    assert u.state == "in_progress" and u.worker == WORKER


def test_unblock_after_lease_lapsed_goes_to_todo(q, clock):
    g = q.add_goal(OWNER, "Q", "needs money", acceptance=acc())
    q.claim(WORKER, g.ref)
    q.block(WORKER, g.ref, "money")
    clock.advance(3600)
    assert q.sweep("Q") == []  # a blocked goal is not swept; it waits for the owner
    u = q.unblock(OWNER, g.ref, "budget approved")
    assert u.state == "todo" and u.worker is None


def test_release_returns_to_todo_and_clears_auto_assignee(q):
    g = q.add_goal(OWNER, "Q", "x", acceptance=acc())
    assert q.claim(WORKER, g.ref).assignee == WORKER
    r = q.release(WORKER, g.ref)
    assert r.state == "todo" and r.assignee is None and r.worker is None
    fixed = q.add_goal(OWNER, "Q", "y", acceptance=acc(), assignee="w/5")
    q.claim("w/5", fixed.ref)
    assert q.release("w/5", fixed.ref).assignee == "w/5"


def test_cancel_from_any_live_state_and_not_after_done(q):
    g = q.add_goal(OWNER, "Q", "x", acceptance=acc())
    assert q.cancel(OWNER, g.ref, "dropped").state == "cancelled"
    with pytest.raises(StateRefused):
        q.cancel(OWNER, g.ref)


def test_record_validation(q):
    with pytest.raises(InvalidGoal, match="known_negative"):
        q.add_goal(OWNER, "Q", "x", acceptance=[{"check": "only positive"}])
    with pytest.raises(InvalidGoal, match="size"):
        q.add_goal(OWNER, "Q", "x", acceptance=acc(), size="XL")
    with pytest.raises(InvalidGoal, match="priority"):
        q.add_goal(OWNER, "Q", "x", acceptance=acc(), priority=6)
    with pytest.raises(InvalidGoal, match="goal"):
        q.add_goal(OWNER, "Q", " ", acceptance=acc())
    with pytest.raises(InvalidGoal, match="verifier"):
        q.add_goal(OWNER, "Q", "x", acceptance=acc(), assignee="w/1", verifier="w/2")
    assert q.count("Q") == 0


def test_goal_owner_is_queue_owner_or_a_writer_it_named(q):
    q.grant(OWNER, "Q", "lead", "write")
    g = q.add_goal(OWNER, "Q", "x", acceptance=acc(), owner="lead")
    assert g.owner == "lead"
    q.claim(WORKER, g.ref)
    assert q.override("lead", g.ref, "lead closes it").state == "done"
    with pytest.raises(RoleRefused):
        q.add_goal("lead", "Q", "y", acceptance=acc(), owner="lead")


def test_ids_unique_per_queue_and_refs_unique_across_queues(q):
    q.create_queue("Q2", OWNER)
    a = q.add_goal(OWNER, "Q", "a", acceptance=acc())
    b = q.add_goal(OWNER, "Q2", "b", acceptance=acc())
    c = q.add_goal(OWNER, "Q", "c", acceptance=acc())
    assert (a.ref, b.ref, c.ref) == ("Q:1", "Q2:1", "Q:2")


def test_log_is_append_only_with_actor_on_every_event(q):
    g = q.add_goal(OWNER, "Q", "x", acceptance=acc())
    q.claim(WORKER, g.ref)
    q.evidence(WORKER, g.ref, {"sha": "abc", "url": "https://example.invalid/pr/1"})
    q.pass_(VERIFIER, g.ref)
    events = q.log(g.ref)
    assert [(e.event, e.actor) for e in events] == [
        ("created", OWNER), ("claim", WORKER), ("evidence", WORKER), ("pass", VERIFIER)]
    assert all(e.at for e in events)
    conn = sqlite3.connect(q.store.path)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE log SET actor = 'someone-else'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM log")
    conn.close()


def test_budget_half_progress_event_once_and_over_budget_recorded(q):
    g = q.add_goal(OWNER, "Q", "small", acceptance=acc(), size="S")
    q.claim(WORKER, g.ref)
    q.report_usage(WORKER, g.ref, 40_000)
    q.report_usage(WORKER, g.ref, 20_000)
    q.report_usage(WORKER, g.ref, 30_000)
    after = q.report_usage(WORKER, g.ref, 20_000)
    assert after.tokens_used == 110_000 and after.over_budget
    names = [e.event for e in q.log(g.ref)]
    assert names.count("progress") == 1 and names.count("over_budget") == 1
