"""Independent controlled absence at a real barrier; no wall-time race."""
import threading
from types import SimpleNamespace
import pytest
import test_8_2_one_claim as subject


def test_missing_participant_is_reported_as_rendezvous_failure(monkeypatch):
    release, arrived = threading.Event(), threading.Event()
    completions, barriers, threads, closed = [], [], [], []

    class Store:
        def __init__(self, db):
            pass
        def close(self):
            closed.append(threading.get_ident())

    class Completion:
        def __init__(self):
            self.index = len(completions)
            self.event = threading.Event()
            completions.append(self)
        def set(self):
            self.event.set()
        def wait(self, timeout=None):
            if self.index == 0:
                assert arrived.wait(10), 'other worker never reached barrier'
                # Deliver the bounded barrier's expiry without sleeping for 120s.
                barriers[0].abort()
                assert completions[1].event.wait(10), 'barrier refusal never completed'
                return False  # missing participant cannot publish completion
            return self.event.wait(timeout)

    class Barrier:
        def __init__(self, parties, timeout=None):
            assert timeout is not None, 'rendezvous must be bounded'
            self.real = threading.Barrier(parties, timeout=timeout)
            barriers.append(self.real)
        def wait(self):
            arrived.set()
            return self.real.wait()
        def abort(self):
            self.real.abort()

    class HeldParticipant(threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            threads.append(self)
        def run(self):
            if self._args[0] == 0:
                assert release.wait(10), 'peer cleanup did not release worker'
            super().run()

    monkeypatch.setattr(subject, 'SQLiteStore', Store)
    monkeypatch.setattr(subject, 'APUQ', lambda store, **kw: SimpleNamespace(store=store))
    monkeypatch.setattr(subject, 'threading', SimpleNamespace(
        Thread=HeldParticipant, Barrier=Barrier, Event=Completion))
    try:
        with pytest.raises(AssertionError, match='race rendezvous failed'):
            subject._race('unused', None, lambda service, index: index)
    finally:
        release.set()
        for thread in threads:
            threading.Thread.join(thread, 10)
            assert not thread.is_alive(), 'peer model worker survived cleanup'
        assert len(closed) == 2, 'peer model did not close both stores'
