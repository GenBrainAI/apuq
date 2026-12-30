"""apuq #117 CSO re-read of a2d606bd (ceo 00:0xZ, task-543e75b6): D1 (C8), D2 (C7) and D3 (C5).

D1: ``server stop`` must end the server inside its wait even while a request is blocked on a SQLite write lock.
D2: a short write of the token file's home binding (the sidecar) must never leave a partial binding.
D3: a failed digest write whose rollback also fails must not claim the previous token was kept, and the next
start must leave the owner token paired with its digest. Failures are injected at each step.
A token a test plants is held in a Hidden object, so a capture_locals rendering of the test frame cannot show it."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
import urllib.request

import pytest

from cli_harness import free_port, local_dir, run, stop_server, user_env

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX lock, socket and token-file rules')

AUTH = 4


class Hidden:
    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return '<hidden>'


def _user(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'apuq'))
    monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner.tok'))


def _private_home(tmp_path) -> Path:
    home = tmp_path / 'apuq'
    home.mkdir(mode=0o700)
    local = home / 'local'
    local.mkdir(mode=0o700)
    return local


def _token_file(tmp_path, value: str) -> Path:
    path = tmp_path / 'owner.tok'
    path.write_text(value + '\n')
    path.chmod(0o600)
    return path


def _paired(tmp_path, local: Path) -> bool:
    stored = (tmp_path / 'owner.tok').read_text().strip()
    digest = json.loads((local / 'tokens.json').read_text())['identities']['owner']
    return len(stored) == 64 and hashlib.sha256(stored.encode()).hexdigest() == digest


# D1 (C8): a write in flight inside the server cannot keep it alive past the stop wait. A sitecustomize on the
# child's PYTHONPATH makes SQLiteStore.create_queue hold its write transaction for 60 s (longer than STOP_WAIT).
SLOW_WRITE = (
    'import os, time\n'
    'if os.environ.get("APUQ_TEST_SLOW_WRITE"):\n'
    '    from apuq import store\n'
    '    _real = store.SQLiteStore.create_queue\n'
    '    def _slow(self, *a, **k):\n'
    '        with self._lock, self._tx():\n'
    '            time.sleep(60)\n'
    '        return _real(self, *a, **k)\n'
    '    store.SQLiteStore.create_queue = _slow\n')


def test_d1_stop_ends_the_server_while_a_write_is_in_flight(tmp_path):
    from apuq.cli import server
    site = tmp_path / 'site'
    site.mkdir()
    (site / 'sitecustomize.py').write_text(SLOW_WRITE)
    tree = Path(__file__).resolve().parents[1]  # the tree under test first, not the venv's apuq (CSO r4 NIT 3)
    env = user_env(tmp_path, PYTHONPATH=os.pathsep.join((str(site), str(tree))), APUQ_TEST_SLOW_WRITE='1')
    port = free_port()
    try:  # the start is inside the try: a start that times out still reaches stop_server (task-1406d24e)
        started = run(env, 'server', 'start', '--detach', '--port', str(port))
        assert started.returncode == 0, 'server start --detach did not exit 0'
        owner = Hidden((tmp_path / 'owner.tok').read_text().strip())
        outcome = []

        def write():
            request = urllib.request.Request(f'http://127.0.0.1:{port}/queues', method='POST',
                                             data=json.dumps({'name': 'd1-held'}).encode(),
                                             headers={'Content-Type': 'application/json',
                                                      'Authorization': 'Bearer ' + owner.value})
            try:
                urllib.request.urlopen(request, timeout=90).close()
                outcome.append('answered')
            except Exception:  # noqa: BLE001 - the connection drops when the server ends
                outcome.append('dropped')
        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        time.sleep(1.5)
        waiting = writer.is_alive()
        began = time.monotonic()
        stopped = run(env, 'server', 'stop', timeout=90)
        took = time.monotonic() - began
    finally:
        stop_server(env, timeout=90)
    assert waiting, 'instrument: the write was not in flight when stop ran'
    assert stopped.returncode == 0, 'server stop did not end the server while a write was in flight'
    assert took < server.STOP_WAIT, 'server stop needed more than its own wait'
    assert not (local_dir(tmp_path) / 'server.json').exists(), 'the stopped server left its record'


# D2 (C7): the sidecar binding is written whole or not at all.
def _short_pwrites(monkeypatch, module):
    real = os.pwrite

    def short(fd, data, offset):
        return real(fd, bytes(data[:3]), offset)
    monkeypatch.setattr(module.os, 'pwrite', short)


def test_d2_a_short_binding_write_leaves_no_partial_binding(monkeypatch, tmp_path):
    from apuq.cli import secrets, server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    _short_pwrites(monkeypatch, secrets)
    try:
        server._store_owner(local, False)
    except CliError:
        pass
    monkeypatch.undo()
    _user(monkeypatch, tmp_path)
    side = tmp_path / ('owner.tok' + secrets.SIDECAR_SUFFIX)
    bound = side.read_text() if side.exists() else ''
    assert bound in ('', secrets.scope(local) + '\n'), 'a short write left a partial home binding'
    server._store_owner(local, False)  # the same home must still be accepted afterwards
    assert _paired(tmp_path, local), 'the owner token and digest are not paired after a retry'


def test_d2_known_negative_another_home_is_still_refused(monkeypatch, tmp_path):
    from apuq.cli import secrets, server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    side = tmp_path / ('owner.tok' + secrets.SIDECAR_SUFFIX)
    side.write_text('0' * 16 + '\n')
    side.chmod(0o600)
    with pytest.raises(CliError) as refused:
        server._store_owner(local, False)
    assert refused.value.code == AUTH, 'a token file bound to another home was accepted'


# D3 (C5): a failure at each step of an owner rotation leaves, or repairs to, a consistent pair.
def _rotate(monkeypatch, tmp_path, fail_token=False, fail_digest=False, fail_restore=False):
    from apuq import tokens as tokens_mod
    from apuq.cli import secrets, server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'O' * 64)
    server._store_owner(local, False)  # the old pair
    real_replace = secrets.replace_file
    calls = []

    def replace(path, token):
        calls.append(1)
        if (fail_token and len(calls) == 1) or (fail_restore and len(calls) == 2):
            raise OSError('injected token-write failure')
        return real_replace(path, token)
    monkeypatch.setattr(secrets, 'replace_file', replace)
    if fail_digest:
        def fail(*a, **k):
            raise OSError('injected digest-write failure')
        monkeypatch.setattr(tokens_mod, 'write_identities', fail)
    error = None
    try:
        server._store_owner(local, True)
    except CliError as e:
        error = e
    monkeypatch.undo()
    _user(monkeypatch, tmp_path)
    return local, error


def test_d3_a_failed_token_write_keeps_the_old_pair(monkeypatch, tmp_path):
    local, error = _rotate(monkeypatch, tmp_path, fail_token=True)
    assert error is not None, 'a failed token write was not reported'
    assert (tmp_path / 'owner.tok').read_text().strip() == 'O' * 64, 'a failed token write changed the token'
    assert _paired(tmp_path, local), 'a failed token write broke the pair'


def test_d3_a_failed_digest_write_with_rollback_keeps_the_old_pair(monkeypatch, tmp_path):
    local, error = _rotate(monkeypatch, tmp_path, fail_digest=True)
    assert error is not None, 'a failed digest write was not reported'
    assert (tmp_path / 'owner.tok').read_text().strip() == 'O' * 64, 'the rollback did not restore the token'
    assert _paired(tmp_path, local), 'a rolled-back rotation broke the pair'


def test_d3_a_failed_rollback_is_reported_and_the_next_start_repairs_the_pair(monkeypatch, tmp_path):
    from apuq.cli import server
    local, error = _rotate(monkeypatch, tmp_path, fail_digest=True, fail_restore=True)
    assert error is not None, 'a failed digest write was not reported'
    assert 'previous owner token is kept' not in '\n'.join(error.lines('apuq')), 'a failed rollback was reported as kept'
    assert 'apuq server start' in '\n'.join(error.lines('apuq')), 'the error does not name the repair'
    server._store_owner(local, False)  # what the next `apuq server start` runs first
    assert _paired(tmp_path, local), 'the next start left the new token paired with the old digest'


def test_d3_an_interruption_between_token_and_digest_is_repaired_by_the_next_start(monkeypatch, tmp_path):
    from apuq import tokens as tokens_mod
    from apuq.cli import server
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'O' * 64)
    server._store_owner(local, False)

    def interrupted(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(tokens_mod, 'write_identities', interrupted)
    with pytest.raises(BaseException):
        server._store_owner(local, True)
    monkeypatch.undo()
    _user(monkeypatch, tmp_path)
    server._store_owner(local, False)
    assert _paired(tmp_path, local), 'the next start did not repair an interrupted rotation'
