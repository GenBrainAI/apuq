"""Design §4 guards (goal G004 acceptance 5): declared predicates only."""

from __future__ import annotations

import pytest

from apuq import APUQ, InvalidGuard, SQLiteStore, StaticResolver

from conftest import OWNER, acc


def test_unknown_guard_predicate_refused_at_write(q):
    before = q.count("Q")
    with pytest.raises(InvalidGuard, match="^unknown guard predicate: run_shell$"):
        q.add_goal(OWNER, "Q", "guarded", acceptance=acc(), guard=["run_shell(rm -rf /)"])
    with pytest.raises(InvalidGuard, match="^unknown guard predicate: sleep$"):
        q.add_goal(OWNER, "Q", "guarded", acceptance=acc(),
                   guard=["after(2026-01-01T00:00Z)", "sleep(5)"])
    assert q.count("Q") == before


@pytest.mark.parametrize("bad", [
    "goal_done",  # not a call
    "goal_done()",  # arity
    "goal_done(Q)",  # not queue:id
    "pr_merged(GenBrainAI/apuq)",
    "pr_merged(GenBrainAI/apuq, one)",
    "file_exists(repo, main)",
    "after(tomorrow)",
    "after(2026-10-21T00:00)",  # no UTC offset
    "$(curl evil)",
])
def test_malformed_guard_refused_at_write(q, bad):
    with pytest.raises(InvalidGuard):
        q.add_goal(OWNER, "Q", "guarded", acceptance=acc(), guard=[bad])
    assert q.count("Q") == 0


def test_declared_predicates_accepted_and_stored_canonically(q):
    g = q.add_goal(OWNER, "Q", "guarded", acceptance=acc(), guard=[
        "goal_done(Q:9)", "pr_merged('GenBrainAI/apuq', 3)", "sha_served(web, abc123)",
        "file_exists(GenBrainAI/apuq, main, README.md)", "after(2026-10-20T00:00Z)"])
    assert g.guard == ["goal_done(Q:9)", "pr_merged(GenBrainAI/apuq, 3)", "sha_served(web, abc123)",
                       "file_exists(GenBrainAI/apuq, main, README.md)",
                       "after(2026-10-20T00:00Z)"]


def test_guard_not_holding_cannot_be_claimed_and_takes_no_slot(q, clock):
    g = q.add_goal(OWNER, "Q", "later", acceptance=acc(), priority=1,
                   guard=["after(2026-10-20T13:00Z)"])
    free = q.add_goal(OWNER, "Q", "now", acceptance=acc(), priority=5)
    assert q.claim_next("w/1", "Q").ref == free.ref
    assert q.claim_next("w/2", "Q") is None
    assert q.get(g.ref).state == "todo" and q.count("Q", "in_progress") == 1
    clock.advance(3600)
    assert q.claim_next("w/2", "Q").ref == g.ref


def test_external_predicates_go_through_injected_resolver(db, clock):
    asked = []

    class Recording(StaticResolver):
        def resolve(self, p):
            asked.append(str(p))
            return super().resolve(p)

    s = APUQ(SQLiteStore(db), clock=clock, resolver=Recording(["pr_merged(GenBrainAI/apuq, 1)"]))
    s.create_queue("Q", OWNER, apu_type="w")
    blocked = s.add_goal(OWNER, "Q", "needs PR 2", acceptance=acc(),
                         guard=["pr_merged(GenBrainAI/apuq, 2)"])
    ready = s.add_goal(OWNER, "Q", "needs PR 1", acceptance=acc(),
                       guard=["pr_merged(GenBrainAI/apuq, 1)"])
    assert s.claim_next("w/1", "Q").ref == ready.ref
    assert s.claim_next("w/2", "Q") is None
    assert s.get(blocked.ref).state == "todo"
    assert "pr_merged(GenBrainAI/apuq, 2)" in asked


def test_default_resolver_fails_closed(q):
    q.add_goal(OWNER, "Q", "needs a served sha", acceptance=acc(), guard=["sha_served(web, abc)"])
    assert q.claim_next("w/1", "Q") is None
