"""apuq #117 CSO NITs on 79ce9aa2 (board seeds/cso/2026-12-03-apuq117-nits-79ce9aa2-cso.md).

NIT 1: the main thread's final cleanup waits for a cleanup the deadline timer is already running, so main never
       returns with server.json or server.sock left behind mid-cleanup (the mirror of N1).
NIT 2: a cleanup that raises on the deadline path writes one stderr line before the forced end, instead of an
       exit 0 with nothing logged."""

from __future__ import annotations

import io
import sys
import threading
import time

import pytest

from test_cli_cso117_r2 import _private_home, _run_child_in_process, _user

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX modes, locks and owner socket')


def test_nit1_main_waits_for_a_cleanup_the_deadline_is_already_running(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod, serverproc
    _user(monkeypatch, tmp_path)
    _private_home(tmp_path)
    started, finished, made = threading.Event(), threading.Event(), []
    real_remove = local_mod.remove_owner_socket

    def slow_remove(*args, **kwargs):
        started.set()
        time.sleep(0.6)
        real_remove(*args, **kwargs)
        finished.set()
    monkeypatch.setattr(local_mod, 'remove_owner_socket', slow_remove)

    class Recorded(serverproc._Once):
        def __init__(self, fn):
            super().__init__(fn)
            made.append(self)
    monkeypatch.setattr(serverproc, '_Once', Recorded)

    seen: dict = {}

    def timer_cleanup_then_return(sockets):
        threading.Thread(target=made[0], kwargs={'wait': serverproc.CLEANUP_WAIT}, daemon=True).start()
        assert started.wait(5), 'the deadline cleanup did not start'
    seen['hook'] = timer_cleanup_then_return
    _install_hook(monkeypatch, seen)
    rc, err = _run_child_in_process(monkeypatch, tmp_path, seen)
    assert err is None and rc == 0, f'serverproc.main failed: {err!r}'
    assert finished.is_set(), 'main returned while the deadline cleanup was still removing the owner socket'


def test_nit1_control_main_alone_cleans_up_once(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod
    _user(monkeypatch, tmp_path)
    directory = _private_home(tmp_path)
    calls = []
    real_remove = local_mod.remove_owner_socket
    monkeypatch.setattr(local_mod, 'remove_owner_socket', lambda *a, **k: (calls.append(1), real_remove(*a, **k)))
    rc, err = _run_child_in_process(monkeypatch, tmp_path, {})
    assert err is None and rc == 0, f'serverproc.main failed: {err!r}'
    assert calls == [1], 'the owner socket cleanup did not run exactly once'
    assert not (directory / 'server.json').exists(), 'server.json was left behind'


def test_nit2_a_failing_deadline_cleanup_is_logged_before_the_forced_end(monkeypatch):
    from apuq.cli import serverproc
    err, at_exit = io.StringIO(), []
    monkeypatch.setattr(sys, 'stderr', err)
    monkeypatch.setattr(serverproc, '_hard_exit', lambda code: at_exit.append((code, err.getvalue())))
    monkeypatch.setattr(threading, 'excepthook', lambda args: None)  # the test sees only what precedes the end

    def broken():
        raise OSError('injected cleanup failure')
    serverproc._end_after(0, serverproc._Once(broken))
    deadline = time.monotonic() + 5
    while not at_exit and time.monotonic() < deadline:
        time.sleep(0.02)
    assert at_exit, 'the forced end never ran'
    code, logged = at_exit[0]
    assert code == 0, 'the forced end changed its exit code'
    assert 'cleanup' in logged and 'OSError' in logged, 'a failed deadline cleanup left no stderr line'


def test_nit2_control_a_clean_deadline_cleanup_logs_nothing(monkeypatch):
    from apuq.cli import serverproc
    err, at_exit = io.StringIO(), []
    monkeypatch.setattr(sys, 'stderr', err)
    monkeypatch.setattr(serverproc, '_hard_exit', lambda code: at_exit.append(err.getvalue()))
    serverproc._end_after(0, serverproc._Once(lambda: None))
    deadline = time.monotonic() + 5
    while not at_exit and time.monotonic() < deadline:
        time.sleep(0.02)
    assert at_exit == [''], 'a clean forced end wrote to stderr'


def _install_hook(monkeypatch, seen: dict):
    """Make the fake uvicorn's Server.run call seen['hook'] after closing the sockets (run by _fake_uvicorn)."""
    import test_cli_cso117_r2 as r2
    real_fake = r2._fake_uvicorn

    def fake_with_hook(mp, seen_dict):
        real_fake(mp, seen_dict)
        server_cls = sys.modules['uvicorn'].Server
        plain_run = server_cls.run

        def run(self, sockets=None):
            plain_run(self, sockets)
            seen_dict['hook'](sockets)
        mp.setattr(server_cls, 'run', run)
    monkeypatch.setattr(r2, '_fake_uvicorn', fake_with_hook)
