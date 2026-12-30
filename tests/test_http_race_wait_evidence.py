"""Run the live HTTP race test against deterministic delayed client responses."""
import threading
from types import SimpleNamespace

import pytest

import test_http_9_claim_race as subject


def response(status, body):
    return SimpleNamespace(status_code=status, json=lambda: body, text='model response')


@pytest.mark.parametrize('broken', [False, True], ids=['expired-join', 'broken-rendezvous'])
def test_http_race_requires_completed_responses(monkeypatch, broken):
    release = threading.Event()
    threads = []
    active = set()
    closed_active = []

    class Client:
        def __init__(self, identity):
            self.identity = identity

        def post(self, path):
            active.add(self)
            try:
                assert release.wait(120), 'response model watchdog expired'
                if self.identity == 'w/1':
                    return response(200, {'worker': 'w/1'})
                return response(409, {'error': 'Conflict'})
            finally:
                active.remove(self)

        def get(self, path):
            return response(200, {'log': [{'event': 'claim'}]} if path.endswith('/log')
                            else {'state': 'in_progress', 'worker': 'w/1'})

        def close(self):
            closed_active.append(self in active)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    class Completion:
        def __init__(self):
            self.event = threading.Event()

        def set(self):
            self.event.set()

        def wait(self, timeout=None):
            release.set()
            return self.event.wait(timeout)

    class ExpiringJoin(threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            threads.append(self)

        def join(self, timeout=None):
            if not release.is_set():
                return
            return super().join(timeout)

    class BrokenBarrier:
        def __init__(self, *args, **kwargs):
            pass

        def wait(self):
            raise threading.BrokenBarrierError

        def abort(self):
            pass

    monkeypatch.setattr(subject, 'threading', SimpleNamespace(
        Thread=ExpiringJoin, Event=Completion,
        Barrier=BrokenBarrier if broken else threading.Barrier))
    monkeypatch.setattr(subject, 'ROUNDS', 1)
    monkeypatch.setattr(subject, 'http_queue', lambda *args: None)
    monkeypatch.setattr(subject, 'http_goal', lambda *args, **kw: response(200, {'ref': 'RACE0:1'}))
    server = SimpleNamespace(client=Client)
    try:
        if broken:
            with pytest.raises(AssertionError, match='HTTP race participant failed'):
                subject.test_http_two_clients_claim_same_goal_one_200_one_409_25_rounds(server)
        else:
            subject.test_http_two_clients_claim_same_goal_one_200_one_409_25_rounds(server)
        assert not any(closed_active), 'HTTP client closed during an active request'
    finally:
        release.set()
        for thread in threads:
            threading.Thread.join(thread, 120)
            assert not thread.is_alive(), 'response model cleanup watchdog expired'
