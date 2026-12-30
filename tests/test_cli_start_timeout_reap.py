"""task-0826e6e4 (CSO N4 on apu A-T1): `apuq server start --detach` stops and reaps its child on a startup timeout.

The child here is a stand-in serverproc that takes server.lock (as the real one does) and never answers /healthz,
so start times out. Before the fix, a detached start returned non-zero and left that child running with the lock
held: nobody owned it, and the next `apuq server start` said "already running" and exited 0. At the fix, start
sends SIGTERM to the one Popen it spawned, then SIGKILL after START_REAP_WAIT, and waits for it, so the child is
reaped and the lock is free. Every signal goes to that child's pid: never a group, 0 or -1. A control process the
test owns (standing in for an unrelated serverproc) stays alive."""

from __future__ import annotations

import argparse
import os
import selectors
import subprocess
import sys

import pytest

from cli_harness import free_port, local_dir, lock_is_free

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX lock and signal rules')

# Takes server.lock as serverproc does, then never answers; with "ignore" it also ignores SIGTERM.
FAKE = ('import fcntl, os, signal, sys, time\n'
        'time.sleep(float(sys.argv[3]))\n'
        'if sys.argv[2] == "ignore":\n    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
        'fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n'
        'fcntl.lockf(fd, fcntl.LOCK_EX)\n'
        'os.write(int(sys.argv[4]), b"L")\n'
        'os.close(int(sys.argv[4]))\n'
        'time.sleep(120)\n')


def _user(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'apuq'))
    monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner.tok'))
    token = tmp_path / 'owner.tok'
    token.write_text('T' * 64 + '\n')
    token.chmod(0o600)


@pytest.mark.parametrize('term', ['obey', 'ignore'])
@pytest.mark.parametrize('delay', [0.0, 3.0], ids=['immediate', 'delayed'])
def test_detached_start_timeout_reaps_its_child(monkeypatch, tmp_path, term, delay):
    from apuq.cli import server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    real_popen = subprocess.Popen
    held = []
    control = real_popen([sys.executable, '-c', 'import time; time.sleep(120)'], stdin=subprocess.DEVNULL)
    sent = []
    real_kill, real_killpg = os.kill, os.killpg

    def spawn_fake(*args, **kwargs):
        lock = local_dir(tmp_path) / 'server.lock'
        ready_read, ready_write = os.pipe()
        try:
            proc = real_popen([sys.executable, '-c', FAKE, str(lock), term, str(delay), str(ready_write)],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              start_new_session=True, pass_fds=(ready_write,))
            held.append(proc)
            os.close(ready_write)
            ready_write = None
            # A slow interpreter must establish the fixture's real precondition before
            # the product's startup timeout begins. EOF or a missed deadline is a failure.
            with selectors.DefaultSelector() as ready:
                ready.register(ready_read, selectors.EVENT_READ)
                assert ready.select(timeout=30.0), 'fake child did not acknowledge its lock within 30 seconds'
            assert os.read(ready_read, 1) == b'L', 'fake child exited before acknowledging its lock'
            assert not lock_is_free(lock), 'fake child acknowledged without holding server.lock'
            return proc
        finally:
            os.close(ready_read)
            if ready_write is not None:
                os.close(ready_write)

    def record_kill(pid, sig):
        sent.append(('kill', pid))
        return real_kill(pid, sig)

    def record_killpg(pgid, sig):
        sent.append(('killpg', pgid))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(server.subprocess, 'Popen', spawn_fake)
    # Force the timeout path only after spawn_fake has observed the lock-held event.
    monkeypatch.setattr(server, 'START_WAIT', 0.0)
    monkeypatch.setattr(server, 'START_REAP_WAIT', 1.0, raising=False)
    try:
        with monkeypatch.context() as signals:
            signals.setattr(os, 'kill', record_kill)
            signals.setattr(os, 'killpg', record_killpg)
            with pytest.raises(CliError) as refused:
                server.start(argparse.Namespace(port=free_port(), detach=True, reset_owner=False, _prog='apuq'))
        timed_out = refused.value.code == 7
        assert timed_out, 'a startup timeout did not exit 7'
        assert len(held) == 1, 'start did not spawn exactly one child'
        reaped = held[0].returncode is not None  # set only by a wait/poll; start returned without the test polling
        assert reaped, 'after a startup timeout the detached child is still running (not stopped and reaped)'
        freed = lock_is_free(local_dir(tmp_path) / 'server.lock')
        assert freed, 'server.lock is still held after the startup timeout'
        recorded = not (local_dir(tmp_path) / 'server.json').exists()
        assert recorded, 'a running-state record was left after the startup timeout'
        own = all(kind == 'kill' and pid == held[0].pid for kind, pid in sent)
        assert own, 'start signalled something other than the one child it spawned'
        assert sent, 'start sent no signal to its timed-out child'
        alive = control.poll() is None
        assert alive, 'an unrelated process was touched'
    finally:
        for proc in [*held, control]:
            if proc.poll() is None:
                proc.kill()  # each is a Popen this test holds
            proc.wait()
