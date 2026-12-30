"""apuq #117 CSO-CHANGES B1-B8 (board seeds/cso/2026-12-02-apuq117-cso.md): each test fails at 6043b627.

Child starts go through cli_harness.run (QuietEnv, quiet_start, quiet). A token a test plants is held in a Hidden
object, so a capture_locals rendering of the test's own frame cannot show it."""

from __future__ import annotations

import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import traceback
import types

import pytest

from apuq.names import shown
from cli_harness import free_port, local_dir, run, stop_server, user_env

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX lock and token-file rules')


class Hidden:
    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return '<hidden>'


def _rendered(exc) -> str:
    return ''.join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())


def _as_token(value):
    from apuq.cli import secrets
    return secrets.Secret(value) if hasattr(secrets, 'Secret') else value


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


def _user(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'apuq'))
    monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner.tok'))


def _hold_lock(local: Path, pid: int):
    from apuq.cli.local import process_start
    fd = os.open(local / 'server.lock', os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.pwrite(fd, f'{pid} {process_start(pid)}\n'.encode(), 0)
    return fd


def _record(local: Path, url: str, pid: int, instance: str = 'a' * 32) -> None:
    (local / 'server.json').write_text(json.dumps({
        'url': url, 'pid': pid, 'version': '1.1.0', 'instance': instance, 'control': 'c' * 43,
        'db': str(local / 'apuq.db'), 'tokens': str(local / 'tokens.json')}))
    (local / 'server.json').chmod(0o600)


class _Fake(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        self.server.saw_bearer.append(self.headers.get('Authorization') is not None)
        if self.path == '/healthz':
            body, code, extra = {'status': 'ok'}, 200, {}
        elif self.server.mode == 'redirect':
            body, code, extra = {}, 302, {'Location': self.server.location + self.path}
        else:
            body, code, extra = {'identity': self.server.identity}, 200, {}
        data = json.dumps(body).encode()
        self.send_response(code)
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_GET


def _fake(host: str, mode: str = 'identity', identity: str = 'owner', location: str = ''):
    server = ThreadingHTTPServer((host, 0), _Fake)
    server.mode, server.identity, server.location, server.saw_bearer = mode, identity, location, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# B1: stop must never signal a process the editable record and lock content nominate.
def test_b1_stop_never_signals_a_nominated_process(tmp_path):
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'T' * 64)
    victim = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    fd = None
    try:
        fd = _hold_lock(local, victim.pid)
        _record(local, f'http://127.0.0.1:{free_port()}', victim.pid)
        stopped = run(user_env(tmp_path), 'server', 'stop')
        time.sleep(0.5)
        alive = victim.poll() is None
    finally:
        victim.kill()
        victim.wait()
        if fd is not None:
            os.close(fd)
    assert alive, 'server stop signalled a process named by the record and lock file'
    assert stopped.returncode != 0, 'server stop reported success without stopping a server'


# B2: the keychain backend is chosen from built-in classes only, never from keyring's env/config selection.
def test_b2_a_fake_backend_with_secret_service_names_is_no_keychain(monkeypatch):
    import keyring
    from keyring.backend import KeyringBackend

    from apuq.cli import secrets

    def refuse(*args):
        raise AssertionError('the fake backend was used')

    fake_class = type('Keyring', (KeyringBackend,), {
        '__module__': 'keyring.backends.SecretService', 'priority': 5,
        'get_password': refuse, 'set_password': refuse, 'delete_password': refuse})
    monkeypatch.setattr(keyring, 'get_keyring', lambda: fake_class())
    assert type(secrets.keychain()) is not fake_class, 'a class named like Secret Service counted as the keychain'


def test_b2_the_env_backend_path_is_never_imported(monkeypatch, tmp_path):
    import keyring.core

    from apuq.cli import secrets
    (tmp_path / 'apuq_b2_probe.py').write_text(
        'from keyring.backend import KeyringBackend\n'
        'class Keyring(KeyringBackend):\n    priority = 5\n'
        '    def get_password(self, s, u): return None\n'
        '    def set_password(self, s, u, p): pass\n'
        '    def delete_password(self, s, u): pass\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv('PYTHON_KEYRING_BACKEND', 'apuq_b2_probe.Keyring')
    monkeypatch.setattr(keyring.core, '_keyring_backend', None)
    monkeypatch.delitem(sys.modules, 'apuq_b2_probe', raising=False)
    assert secrets.keychain() is None, 'an env-selected backend outside the allowlist counted as a keychain'
    assert 'apuq_b2_probe' not in sys.modules, 'the env-selected backend module was imported'


# B3: the opened fd is rechecked (owner, mode, type, inode) before any read or write.
def test_b3_read_refuses_a_file_chmodded_after_lstat(monkeypatch, tmp_path):
    from apuq.cli import secrets
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    path = _token_file(tmp_path, 'R' * 64)
    real = os.lstat

    def lstat_then_chmod(p, *a, **k):
        st = real(p, *a, **k)
        if str(p) == str(path):
            os.chmod(path, 0o644)
        return st
    monkeypatch.setattr(secrets.os, 'lstat', lstat_then_chmod)
    with pytest.raises(CliError) as refused:
        secrets.read_token(secrets.OWNER)
    assert refused.value.code == 4, 'a token file made 0644 after lstat was read'


def test_b3_fill_refuses_a_file_chmodded_after_the_read(monkeypatch, tmp_path):
    from apuq.cli import secrets
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    path = _token_file(tmp_path, '')
    path.write_bytes(b'')
    real = os.read

    def read_then_chmod(fd, n):
        data = real(fd, n)
        os.chmod(path, 0o644)
        return data
    monkeypatch.setattr(secrets.os, 'read', read_then_chmod)
    with pytest.raises(CliError):
        secrets.owner_token(reset=False, digest_exists=False)
    assert path.read_bytes() == b'', 'a bearer was written into a file made 0644'


# B4: a capture_locals traceback of each failure path shows no bearer.
def test_b4_busy_port_traceback_hides_the_owner_token(monkeypatch, tmp_path):
    from apuq.cli import server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    canary = Hidden('K' * 64)
    _token_file(tmp_path, canary.value)
    with socket.socket() as busy:
        busy.bind(('127.0.0.1', 0))
        busy.listen()
        port = busy.getsockname()[1]
        with pytest.raises(CliError) as refused:
            server.start(argparse.Namespace(port=port, detach=True, reset_owner=False, _prog='apuq'))
    assert refused.value.code == 5, 'a busy port did not exit 5'
    text = _rendered(refused.value)  # before the assert: its rewrite binds canary.value in this frame
    assert canary.value not in text, 'the busy-port traceback shows the owner token'


def test_b4_malformed_file_traceback_hides_its_content(monkeypatch, tmp_path):
    from apuq.cli import secrets
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    canary = Hidden('M' * 60)
    _token_file(tmp_path, canary.value + '!')
    with pytest.raises(CliError) as refused:
        secrets.read_token(secrets.OWNER)
    text = _rendered(refused.value)  # before the assert: its rewrite binds canary.value in this frame
    assert canary.value not in text, 'the malformed-file traceback shows the file content'


def test_b4_http_failure_traceback_hides_the_bearer():
    from apuq.cli import client
    from apuq.cli.out import CliError
    canary = Hidden('H' * 64)
    with pytest.raises(CliError) as refused:
        client.call(f'http://127.0.0.1:{free_port()}', '/whoami', token=_as_token(canary.value), timeout=1)
    text = _rendered(refused.value)  # before the assert: its rewrite binds canary.value in this frame
    assert canary.value not in text, 'the HTTP-failure traceback shows the bearer'


# B5: status checks the record and its loopback URL before reading the bearer, follows no redirect, and prints
# only a valid identity.
def _status_against(tmp_path, url: str, record_pid: int | None = None):
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'S' * 64)
    fd = _hold_lock(local, os.getpid())
    try:
        _record(local, url, os.getpid() if record_pid is None else record_pid)
        return run(user_env(tmp_path), 'server', 'status')
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform == 'darwin', reason='macOS answers only on 127.0.0.1')
def test_b5_status_sends_no_bearer_to_an_unchecked_url(tmp_path):
    other = _fake('127.0.0.2')
    try:
        _status_against(tmp_path, f'http://127.0.0.2:{other.server_address[1]}')
    finally:
        other.shutdown()
    assert not any(other.saw_bearer), 'status sent the owner bearer to a URL that is not 127.0.0.1'


# The redirect and invalid-identity probes moved to test_cli_cso117_r2.py (NIT 4): status now asks the owner
# socket, so a TCP fake would pass without being asked.


# B6: the state dir and the log must be owner-controlled.
def test_b6_a_group_writable_state_dir_is_refused(tmp_path):
    local = _private_home(tmp_path)
    local.chmod(0o777)
    env = user_env(tmp_path)
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
    finally:
        stop_server(env)
    assert started.returncode == 4, 'a 0777 state dir was accepted'
    assert not (local / 'tokens.json').exists(), 'a digest was written into a 0777 state dir'


def test_b6_a_0644_log_is_refused(tmp_path):
    local = _private_home(tmp_path)
    log = local / 'server.log'
    log.write_text('')
    log.chmod(0o644)
    env = user_env(tmp_path)
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
    finally:
        stop_server(env)
    assert started.returncode == 4 and _names(started, log), 'a 0644 server.log was accepted'


def _names(started, log) -> bool:
    """A because: line names ``log`` as apuq prints it: names.shown() (128 characters, then "..."), not the raw path
    (apuq #141 sweep census: a 129-character path under the sweep's TMPDIR)."""
    return any(shown(str(log)) in line for line in started.stderr.splitlines() if line.startswith('because:'))


# apuq #141 sweep census (ceo 09:2xZ): the refusal prints the log path through names.shown(), which keeps 128
# characters and adds "...". Under the sweep's TMPDIR <work>/mf/sweep-tmp a 12-character work label made this log
# path 129 characters, and the check above missed it. The same refusal under a home deeper than 128 characters:
DEEP = ('d' * 40, 'e' * 40)  # each part under 48 characters: never a token run, so shown() prints a prefix


def test_b6_a_0644_log_is_refused_under_a_deep_home(tmp_path):
    home = tmp_path
    for part in (*DEEP, 'apuq'):  # each level 0700: parents=True would use the umask's mode for the middle ones
        home = home / part
        home.mkdir(mode=0o700)
    local = home / 'local'
    local.mkdir(mode=0o700)
    log = local / 'server.log'
    log.write_text('')
    log.chmod(0o644)
    assert len(str(log)) > 128, 'the deep home must make the log path longer than names.shown() keeps'
    env = user_env(tmp_path, APUQ_HOME=str(home))
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
    finally:
        stop_server(env)
    assert started.returncode == 4 and _names(started, log), 'a 0644 server.log under a deep home was accepted'
    assert 'the server log is refused' in started.stderr, 'the deep-home refusal is not the server-log refusal'
    # CSO NIT-1 on #154: an oracle that does not use the product's shown(): the first 128 characters, quoted, then
    # "...", and never the whole path (a cap regression in shown() fails here, not only in the cap tests).
    assert "'" + str(log)[:128] + "'..." in started.stderr and str(log) not in started.stderr


def test_b6_a_kn_a_0600_log_starts_and_is_not_named(tmp_path):
    """KN of _names: the same home with a 0600 log starts the server, and no because: line names the log."""
    local = _private_home(tmp_path)
    log = local / 'server.log'
    log.write_text('')
    log.chmod(0o600)
    env = user_env(tmp_path)
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
    finally:
        stop_server(env)
    assert started.returncode == 0 and not _names(started, log), 'a 0600 server.log was refused or named'
    # Not vacuous: the same matcher finds the log in a because: line shaped as the refusal prints it.
    printed = types.SimpleNamespace(stderr=f'error: the server log is refused\nbecause: {shown(str(log))} is group-readable\n')
    assert _names(printed, log), '_names misses a because: line that names the log'


# B7: lifecycle changes are serialized, and stop removes only the record of the instance it stopped.
def test_b7_start_holds_the_lifecycle_lock_across_the_credential_update(monkeypatch, tmp_path):
    from apuq.cli import server
    _user(monkeypatch, tmp_path)
    _token_file(tmp_path, 'L' * 64)
    real_popen = subprocess.Popen
    probe = ('import fcntl, os, sys\n'
             'try:\n    fd = os.open(sys.argv[1], os.O_RDWR)\nexcept FileNotFoundError:\n    sys.exit(4)\n'
             'try:\n    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\nexcept OSError:\n    sys.exit(3)\nsys.exit(0)\n')
    seen = []

    def stop_at_spawn(*args, **kwargs):
        seen.append(real_popen([sys.executable, '-c', probe, str(local_dir(tmp_path) / 'lifecycle.lock')]).wait())
        raise RuntimeError('stopped at spawn by the test')
    monkeypatch.setattr(server.subprocess, 'Popen', stop_at_spawn)
    with pytest.raises(RuntimeError):
        server.start(argparse.Namespace(port=free_port(), detach=True, reset_owner=False, _prog='apuq'))
    assert seen == [3], 'start does not hold the lifecycle lock between the credential update and the spawn'


def test_b7_stop_keeps_a_replacement_servers_record(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod, server
    env = user_env(tmp_path)
    _user(monkeypatch, tmp_path)
    record = local_dir(tmp_path) / 'server.json'
    replacement = {'url': 'http://127.0.0.1:1', 'pid': 1, 'version': 'x', 'instance': 'b' * 32}
    real = local_mod.lock_held
    planted = []

    def held_then_replace(path, **kwargs):
        held = real(path, **kwargs)
        if not held and path.name == 'server.lock' and not planted:
            local_mod.write_private(record, replacement)
            planted.append(True)
        return held
    monkeypatch.setattr(local_mod, 'lock_held', held_then_replace)
    try:
        # the start is inside the try: a start that times out still reaches stop_server (task-1406d24e)
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
        assert started.returncode == 0, 'server start --detach did not exit 0'
        server.stop(argparse.Namespace(_prog='apuq'))
        kept = record.exists() and json.loads(record.read_text()).get('instance') == 'b' * 32
    finally:
        monkeypatch.undo()
        if record.exists() and json.loads(record.read_text()).get('instance') == 'b' * 32:
            record.unlink()
        stop_server(env)
    assert planted, 'the replacement record was never planted'
    assert kept, 'server stop removed the record of a replacement server'


# B8: Windows lifecycle commands are refused before any state change.
def test_b8_windows_refuses_before_any_state_change(monkeypatch, tmp_path):
    from apuq.cli import secrets, server
    from apuq.cli.out import CliError
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'apuq'))
    monkeypatch.delenv('APU_TOKEN_FILE', raising=False)
    calls = []
    monkeypatch.setattr(secrets, 'owner_token', lambda *a, **k: calls.append('owner_token') or 'W' * 64)
    monkeypatch.setattr(secrets, 'keychain', lambda: calls.append('keychain'))
    monkeypatch.setattr(server.sys, 'platform', 'win32')
    for handler, args in ((server.start, argparse.Namespace(port=free_port(), detach=True, reset_owner=False,
                                                              _prog='apuq')),
                          (server.stop, argparse.Namespace(_prog='apuq')),
                          (server.status, argparse.Namespace(_prog='apuq'))):
        with pytest.raises(CliError):
            handler(args)
    assert calls == [], 'a Windows lifecycle command touched the keychain or the owner token'
    assert not (tmp_path / 'apuq').exists(), 'a Windows lifecycle command changed local state'


def test_b1_known_negative_a_wrong_control_key_stops_nothing(monkeypatch, tmp_path):
    from apuq.cli import client, secrets
    from apuq.cli.out import CliError
    from apuq.cli.serverproc import SHUTDOWN_PATH
    env = user_env(tmp_path)
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
        assert started.returncode == 0, 'server start --detach did not exit 0'
        url = json.loads((local_dir(tmp_path) / 'server.json').read_text())['url']
        with pytest.raises(CliError) as refused:
            client.call(url, SHUTDOWN_PATH, method='POST', control=secrets.Secret('x' * 43))
        assert refused.value.code == 4, 'a wrong control key was not refused with 403'
        assert run(env, 'server', 'status').returncode == 0, 'a wrong control key stopped the server'
    finally:
        stop_server(env)


def test_serverproc_argparse_error_echoes_no_argument(capsys):
    """Checklist class "unredacted argparse errors": the server child's own parser must not echo a rejected value."""
    from apuq.cli import serverproc

    marker = "CANARY-ARGV-7f3c"
    with pytest.raises(SystemExit) as raised:
        serverproc.main(["--port", marker])
    assert raised.value.code == 2
    err = capsys.readouterr().err
    assert marker not in err, "the serverproc parser echoed a rejected argument"
    assert "invalid arguments" in err, "the serverproc parser did not use the redacting parser"
