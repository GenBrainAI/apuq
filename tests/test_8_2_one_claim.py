"""Design §8.2, one claim (goal G004 acceptance 3): compare-and-set, WIP, leases.

Concurrency tests use real threads, each with its own SQLiteStore (its own connection) on one file.
"""

from __future__ import annotations

import threading
from collections import Counter
from threading import BrokenBarrierError

import pytest

from apuq import APUQ, Conflict, FakeClock, SQLiteStore, StateRefused, WipFull

from conftest import OWNER, VERIFIER, acc

ROUNDS = 100


def _race(db, clock, fn, n=2):
    """Run fn(service, i) in n threads released together; return their results."""
    services = [APUQ(SQLiteStore(db), clock=clock) for _ in range(n)]
    watchdog = 120  # Bounds a hung participant, never a speed assertion.
    barrier = threading.Barrier(n, timeout=watchdog)
    completed = [threading.Event() for _ in range(n)]
    out: list = [None] * n
    rendezvous_errors = []
    entered_work = [False] * n
    cleanup_errors = []

    def run(i):
        try:
            try:
                barrier.wait()
                entered_work[i] = True
            except BrokenBarrierError:
                rendezvous_errors.append(i)
                return
            try:
                out[i] = fn(services[i], i)
            except Exception as e:  # noqa: BLE001 - the loser's refusal is the result
                out[i] = e
        finally:
            try:
                services[i].store.close()
            except Exception:
                cleanup_errors.append(i)
            finally:
                completed[i].set()

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    try:
        for done in completed:
            finished = done.wait(watchdog)
            assert not rendezvous_errors and (finished or all(entered_work)), "race rendezvous failed"
            assert finished, "race completion watchdog expired"
        for t in threads:
            t.join(watchdog)
            assert not t.is_alive(), "race shutdown watchdog expired"
        assert not rendezvous_errors, "race rendezvous failed"
        assert not cleanup_errors, "race store cleanup failed"
        return out
    finally:
        barrier.abort()


def test_8_2_two_concurrent_claim_next_exactly_one_winner_100_rounds(q, db, clock):
    for r in range(ROUNDS):
        queue = f"R{r}"
        q.create_queue(queue, OWNER, apu_type="w")
        g = q.add_goal(OWNER, queue, f"round {r}", acceptance=acc())
        results = _race(db, clock, lambda s, i: s.claim_next(f"w/{i}", queue))
        winners = [x for x in results if x is not None and not isinstance(x, Exception)]
        assert len(winners) == 1, results
        assert all(x is None for x in results if x is not winners[0]), results
        after = q.get(g.ref)
        assert after.state == "in_progress" and after.worker == winners[0].worker
        assert [e.event for e in q.log(g.ref)].count("claim") == 1


def test_8_2_two_concurrent_claims_of_same_goal_cas_one_winner_100_rounds(q, db, clock):
    for r in range(ROUNDS):
        g = q.add_goal(OWNER, "Q", f"round {r}", acceptance=acc())
        results = _race(db, clock, lambda s, i: s.claim(f"w/{i}", g.ref))
        winners = [x for x in results if not isinstance(x, Exception)]
        losers = [x for x in results if isinstance(x, Exception)]
        assert len(winners) == 1 and len(losers) == 1, results
        assert isinstance(losers[0], (Conflict, StateRefused)), losers
        assert [e.event for e in q.log(g.ref)].count("claim") == 1
        q.release(winners[0].worker, g.ref)  # keep the WIP slot free for the next round
        q.cancel(OWNER, g.ref, "round over")


def test_8_2_ten_goals_three_workers_each_done_exactly_once(q, db, clock):
    refs = [q.add_goal(OWNER, "Q", f"goal {i}", acceptance=acc()).ref for i in range(10)]
    # Wall time bounds a hung fixture, never proves a product transition.
    watchdog = 120
    progress = threading.Condition()
    revision, finished, stopping = 0, False, False
    errors: list[BaseException] = []

    def notify(*, done=False, error=None):
        nonlocal revision, finished, stopping
        with progress:
            revision += 1
            finished = finished or done
            stopping = stopping or done or error is not None
            if error is not None:
                errors.append(error)
            progress.notify_all()

    def changed(previous):
        with progress:
            observed = progress.wait_for(lambda: stopping or revision != previous, watchdog)
        assert observed, 'queue progress watchdog expired'

    def worker(name):
        s = None
        try:
            s = APUQ(SQLiteStore(db), clock=clock)
            while True:
                with progress:
                    previous = revision
                    if stopping:
                        return
                g = s.claim_next(name, "Q")
                if g is None:
                    changed(previous)
                    continue
                s.heartbeat(name, g.ref)
                s.evidence(name, g.ref, {"sha": f"{name}-{g.id}"})
                notify()
        except BaseException as e:  # a failed worker wakes the controller and its peers
            notify(error=e)
        finally:
            if s is not None:
                s.store.close()

    def verifier():
        s = None
        try:
            s = APUQ(SQLiteStore(db), clock=clock)
            while True:
                with progress:
                    previous = revision
                    if stopping:
                        return
                for g in s.goals("Q", "testing"):
                    s.pass_(VERIFIER, g.ref, "acceptance re-run")
                    notify()
                if s.count("Q", "done") == len(refs):
                    notify(done=True)
                    return
                changed(previous)
        except BaseException as e:
            notify(error=e)
        finally:
            if s is not None:
                s.store.close()

    threads = [threading.Thread(target=worker, args=(f"w/{i}",), daemon=True) for i in range(3)]
    threads.append(threading.Thread(target=verifier, daemon=True))
    try:
        for t in threads:
            t.start()
        with progress:
            settled = progress.wait_for(lambda: finished or bool(errors), watchdog)
        assert settled, 'queue completion watchdog expired'
    finally:
        with progress:
            stopping = True
            revision += 1
            progress.notify_all()
        for t in threads:
            if t.ident is not None:
                t.join(watchdog)
        joined = bool(all(not t.is_alive() for t in threads))
        assert joined, 'queue worker shutdown watchdog expired'
    error_free = bool(not errors)
    assert error_free, 'queue worker or verifier failed'
    assert finished, 'verifier did not observe all goals done'
    for ref in refs:
        events = [e.event for e in q.log(ref)]
        assert q.get(ref).state == "done"
        assert events.count("claim") == 1 and events.count("pass") == 1, (ref, events)


def test_8_2_known_negative_killed_worker_lease_expires_goal_returns_todo_done_once(q, clock):
    g = q.add_goal(OWNER, "Q", "survives a crash", acceptance=acc())
    assert q.claim_next("w/1", "Q").ref == g.ref
    # w/1 is killed: no heartbeat. Just before the lease ends the goal is still held.
    clock.advance(599)
    assert q.claim_next("w/2", "Q") is None
    clock.advance(2)
    expired = q.sweep("Q")
    assert expired == [g.ref]
    back = q.get(g.ref)
    assert back.state == "todo" and back.worker is None and back.assignee is None
    ev = q.log(g.ref)[-1]
    assert (ev.event, ev.actor, ev.detail["worker"]) == ("lease_expired", "apuq", "w/1")
    # the killed worker's late moves are refused
    with pytest.raises(Exception, match="needs worker"):
        q.evidence("w/1", g.ref, {"sha": "late"})
    assert q.claim_next("w/2", "Q").ref == g.ref
    q.evidence("w/2", g.ref, {"sha": "def456"})
    q.pass_(VERIFIER, g.ref)
    events = [e.event for e in q.log(g.ref)]
    assert q.get(g.ref).state == "done"
    assert events.count("pass") == 1 and events.count("lease_expired") == 1
    assert events == ["created", "claim", "lease_expired", "claim", "evidence", "pass"]


def test_8_2_heartbeat_renews_the_lease(q, clock):
    g = q.add_goal(OWNER, "Q", "kept alive", acceptance=acc())
    q.claim("w/1", g.ref)
    for _ in range(10):  # 20 minutes of heartbeats every 2 minutes
        clock.advance(120)
        q.heartbeat("w/1", g.ref)
    assert q.sweep("Q") == []
    assert q.get(g.ref).state == "in_progress"
    with pytest.raises(Exception, match="needs worker"):
        q.heartbeat("w/2", g.ref)
    clock.advance(601)
    with pytest.raises(Exception, match="needs worker"):
        q.heartbeat("w/1", g.ref)  # expired before the heartbeat arrived
    assert q.get(g.ref).state == "todo"


def test_8_2_wip_limit_is_three_per_queue(q):
    refs = [q.add_goal(OWNER, "Q", f"goal {i}", acceptance=acc()).ref for i in range(5)]
    got = [q.claim_next(f"w/{i}", "Q") for i in range(3)]
    assert [g.ref for g in got] == refs[:3]
    assert q.claim_next("w/4", "Q") is None
    with pytest.raises(WipFull):
        q.claim("w/4", refs[3])
    assert q.count("Q", "in_progress") == 3
    # another queue has its own limit
    q.create_queue("Q2", OWNER, apu_type="w")
    other = q.add_goal(OWNER, "Q2", "elsewhere", acceptance=acc())
    assert q.claim_next("w/4", "Q2").ref == other.ref
    q.release("w/0", refs[0])
    assert q.claim_next("w/4", "Q").ref == refs[0]


def test_8_2_highest_priority_then_oldest_first(q):
    low = q.add_goal(OWNER, "Q", "low", acceptance=acc(), priority=5)
    old = q.add_goal(OWNER, "Q", "old p2", acceptance=acc(), priority=2)
    new = q.add_goal(OWNER, "Q", "new p2", acceptance=acc(), priority=2)
    top = q.add_goal(OWNER, "Q", "p1", acceptance=acc(), priority=1)
    order = [q.claim_next("w/1", "Q").ref for _ in range(3)]
    assert order == [top.ref, old.ref, new.ref]
    assert q.get(low.ref).state == "todo"


def test_8_2_claim_needs_run_or_write_and_respects_assignee_and_verifier(q):
    g = q.add_goal(OWNER, "Q", "for w/2", acceptance=acc(), assignee="w/2")
    with pytest.raises(Exception, match="^missing grant: run on Q for stranger$"):
        q.claim_next("stranger", "Q")
    assert q.claim_next("w/1", "Q") is None
    assert q.claim_next("w/2", "Q").ref == g.ref
    q.grant(OWNER, "Q", "v/1", "write")
    h = q.add_goal(OWNER, "Q", "verified by v", acceptance=acc(), verifier="v/9")
    assert q.claim_next("v/1", "Q") is None  # an instance of the verifier's APU never works it
    assert q.claim_next("w/3", "Q").ref == h.ref
