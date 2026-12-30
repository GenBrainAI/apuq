"""G101 T1 G01, G02, G06: `apuq server start --detach | status | stop` (HLD §4, §6, §8).

On e3720eeb each fails: `server` is not a command (`apuq: invalid arguments; use --help`, exit 2)."""

from __future__ import annotations

import json
import stat

import pytest

from cli_harness import free_port, local_dir, lock_is_free, run, stop_server, user_env

pytestmark = pytest.mark.skipif(__import__('sys').platform == 'win32', reason='POSIX lock and token-file rules')


@pytest.fixture
def server(tmp_path):
    env, port = user_env(tmp_path), free_port()
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(port))
        yield env, port, started
    finally:
        stop_server(env)


def test_start_detach_status_names_url_and_owner(tmp_path, server):
    env, port, started = server
    assert started.returncode == 0, 'server start --detach did not exit 0'
    status = run(env, 'server', 'status')
    assert status.returncode == 0, 'server status did not exit 0 on a running server'
    out = status.stdout
    assert f'http://127.0.0.1:{port}' in out, 'server status does not name the URL'
    assert 'owner' in out, 'server status does not name the owner identity (from GET /whoami)'
    record = json.loads((local_dir(tmp_path) / 'server.json').read_text())
    assert f'pid: {record["pid"]}' in out, 'server status does not name the pid'
    assert 'version: ' in out, 'server status does not name the version'
    tokens = local_dir(tmp_path) / 'tokens.json'
    assert stat.S_IMODE(tokens.stat().st_mode) == 0o600, 'tokens.json is not mode 0600'
    token = (tmp_path / 'owner.tok').read_text().strip()
    text = tokens.read_text()
    assert token not in text, 'tokens.json holds the owner token itself'
    assert set(json.loads(text)['identities']) == {'owner'}, 'tokens.json does not hold one owner digest'
    assert token not in started.stdout + started.stderr + out, 'a command printed the owner token'


def test_status_no_record_exit_7(tmp_path):
    status = run(user_env(tmp_path), 'server', 'status')
    assert status.returncode == 7, 'server status with no record did not exit 7'
    lines = status.stderr.splitlines()
    assert any(line.startswith('error:') for line in lines), 'no error: line'
    assert 'because: no APUQ server is running' in lines, 'no because: line naming no server'
    assert 'try: apuq server start' in lines, 'no try: line naming server start'


def test_stop_releases_lock_then_status_7(tmp_path, server):
    env, _, started = server
    assert started.returncode == 0, 'server start --detach did not exit 0'
    lock = local_dir(tmp_path) / 'server.lock'
    assert not lock_is_free(lock), 'server.lock is not held while the server runs'
    stopped = run(env, 'server', 'stop')
    assert stopped.returncode == 0, 'server stop did not exit 0'
    assert lock_is_free(lock), 'server.lock is still held after server stop'
    assert not (local_dir(tmp_path) / 'server.json').exists(), 'server.json was not removed'
    status = run(env, 'server', 'status')
    assert status.returncode == 7, 'server status after stop did not exit 7'
    assert 'try: apuq server start' in status.stderr.splitlines(), 'no try: line naming server start'
    again = run(env, 'server', 'stop')
    assert again.returncode == 0, 'server stop with nothing running did not exit 0'
    assert 'no APUQ server is running' in again.stderr, 'server stop with nothing running gave no note'
