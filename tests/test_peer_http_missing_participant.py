"""Deterministic absent participant, without a real HTTP server or timed sleep."""
import threading
from types import SimpleNamespace
import pytest
import test_http_9_claim_race as subject


def test_absent_participant_has_participant_diagnosis(monkeypatch):
    release, arrived = threading.Event(), threading.Event()
    completions, barriers, workers, closed = [], [], [], []

    class Client:
        def __init__(self, identity): self.identity = identity
        def __enter__(self): return self
        def __exit__(self, *args): closed.append(self.identity)
        def post(self, path): raise AssertionError('absent participant cannot complete rendezvous')

    class Completion:
        def __init__(self):
            self.index = len(completions)
            self.event = threading.Event()
            completions.append(self)
        def set(self): self.event.set()
        def wait(self, timeout=None):
            if self.index == 0:
                assert arrived.wait(120), 'present worker never reached rendezvous'
                barriers[0].abort()  # deliver bounded rendezvous expiry without sleeping
                assert completions[1].event.wait(120), 'participant failure was not published'
                return False
            return self.event.wait(timeout)

    class Barrier:
        def __init__(self, parties, timeout=None):
            assert timeout is not None
            self.real = threading.Barrier(parties, timeout=timeout)
            barriers.append(self.real)
        def wait(self):
            arrived.set()
            return self.real.wait()
        def abort(self): self.real.abort()

    class HeldWorker(threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            workers.append(self)
        def run(self):
            if self._args[0] == 0:
                assert release.wait(120), 'peer cleanup did not release held worker'
            super().run()

    monkeypatch.setattr(subject, 'threading', SimpleNamespace(
        Thread=HeldWorker, Barrier=Barrier, Event=Completion))
    try:
        with pytest.raises(AssertionError, match='HTTP race participant failed'):
            subject._claim_pair(SimpleNamespace(client=Client), 'unused')
    finally:
        release.set()
        for worker in workers:
            threading.Thread.join(worker, 120)
            assert not worker.is_alive(), 'peer worker survived cleanup'
        assert sorted(closed) == ['w/1', 'w/2'], 'both owned clients must close'


def test_entered_request_stall_keeps_completion_diagnosis(monkeypatch):
    release = threading.Event()
    entered = [threading.Event(), threading.Event()]
    completions, workers, closed = [], [], []

    class Client:
        def __init__(self, identity): self.index = int(identity[-1]) - 1
        def __enter__(self): return self
        def __exit__(self, *args): closed.append(self.index)
        def post(self, path):
            entered[self.index].set()
            if self.index == 0:
                assert release.wait(120), 'control cleanup did not release request'
            return self.index

    class Completion:
        def __init__(self):
            self.index = len(completions)
            self.event = threading.Event()
            completions.append(self)
        def set(self): self.event.set()
        def wait(self, timeout=None):
            if self.index == 0:
                assert all(event.wait(120) for event in entered), 'requests never entered'
                assert completions[1].event.wait(120), 'second request did not complete'
                return False
            return self.event.wait(timeout)

    class Worker(threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            workers.append(self)

    monkeypatch.setattr(subject, 'threading', SimpleNamespace(
        Thread=Worker, Barrier=threading.Barrier, Event=Completion))
    try:
        with pytest.raises(AssertionError, match='HTTP race completion watchdog expired'):
            subject._claim_pair(SimpleNamespace(client=Client), 'unused')
    finally:
        release.set()
        for worker in workers:
            threading.Thread.join(worker, 120)
            assert not worker.is_alive(), 'control worker survived cleanup'
        assert sorted(closed) == [0, 1], 'both owned clients must close'
