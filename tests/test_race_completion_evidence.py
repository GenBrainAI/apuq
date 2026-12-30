"""Deterministic expired-join and broken-rendezvous controls for the race helper."""
import threading
from types import SimpleNamespace

import pytest

import test_8_2_one_claim as subject


def test_expired_join_cannot_publish_unfinished_results(monkeypatch):
    release = threading.Event()
    finished = [threading.Event(), threading.Event()]
    threads = []
    premature_close = []

    class Store:
        def __init__(self, db):
            self.index = len(stores)
            stores.append(self)

        def close(self):
            premature_close.append(not finished[self.index].is_set())

    stores = []

    class Completion:
        def __init__(self):
            self.event = threading.Event()

        def set(self):
            self.event.set()

        def wait(self, timeout=None):
            # Advance a deliberately stalled producer only when the observer
            # asks for completion evidence, never on an elapsed join budget.
            release.set()
            return self.event.wait(timeout)

    class ExpiringJoin(threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            threads.append(self)

        def join(self, timeout=None):
            if not release.is_set():
                return  # deterministically model a timed join returning early
            return super().join(timeout)

    monkeypatch.setattr(subject, 'threading', SimpleNamespace(
        Thread=ExpiringJoin, Barrier=threading.Barrier, Event=Completion))
    monkeypatch.setattr(subject, 'SQLiteStore', Store)
    monkeypatch.setattr(subject, 'APUQ', lambda store, **kw: SimpleNamespace(store=store))

    def work(service, index):
        assert release.wait(120), 'model release watchdog expired'
        finished[index].set()
        return index

    try:
        result = subject._race('unused', None, work)
        assert result == [0, 1], 'race published results before producer completion'
        assert premature_close == [False, False], 'store closed before producer completion'
    finally:
        release.set()
        for thread in threads:
            threading.Thread.join(thread, 120)
            assert not thread.is_alive(), 'model cleanup watchdog expired'


def test_broken_rendezvous_is_a_helper_failure(monkeypatch):
    class BrokenBarrier:
        def __init__(self, *args, **kwargs):
            pass

        def wait(self):
            raise threading.BrokenBarrierError

        def abort(self):
            pass

    monkeypatch.setattr(subject, 'threading', SimpleNamespace(
        Thread=threading.Thread, Barrier=BrokenBarrier, Event=threading.Event))
    monkeypatch.setattr(subject, 'SQLiteStore', lambda db: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(subject, 'APUQ', lambda store, **kw: SimpleNamespace(store=store))
    with pytest.raises(AssertionError, match='race rendezvous failed'):
        subject._race('unused', None, lambda service, index: index)


def test_stall_after_rendezvous_keeps_completion_diagnosis(monkeypatch):
    release = threading.Event()
    entered = [threading.Event(), threading.Event()]
    threads = []
    closed = []

    class Completion:
        def set(self):
            pass

        def wait(self, timeout=None):
            for event in entered:
                assert event.wait(120), 'model participant never entered work'
            return False  # expire observation only after both passed the barrier

    def thread(**kwargs):
        worker = threading.Thread(**kwargs)
        threads.append(worker)
        return worker

    def work(service, index):
        entered[index].set()
        assert release.wait(120), 'model release watchdog expired'
        return index

    monkeypatch.setattr(subject, 'threading', SimpleNamespace(
        Thread=thread, Barrier=threading.Barrier, Event=Completion))
    monkeypatch.setattr(subject, 'SQLiteStore', lambda db: SimpleNamespace(close=lambda: closed.append(True)))
    monkeypatch.setattr(subject, 'APUQ', lambda store, **kw: SimpleNamespace(store=store))
    try:
        with pytest.raises(AssertionError, match='race completion watchdog expired'):
            subject._race('unused', None, work)
    finally:
        release.set()
        for worker in threads:
            worker.join(120)
            assert not worker.is_alive(), 'model cleanup watchdog expired'
        assert len(closed) == 2, 'model did not close both stores'
