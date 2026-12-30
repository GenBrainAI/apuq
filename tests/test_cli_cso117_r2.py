"""apuq #117 CSO round 2 (board seeds/cso/2026-12-02-apuq117-r2-cso.md): C1-C8 and NITs 1, 2 and 4.

Each test fails at 4fec1d13. Child starts go through cli_harness.run (QuietEnv, quiet_start, quiet). A token a test
plants is held in a Hidden object, so a capture_locals rendering of the test's own frame cannot show it."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import types

import pytest

from cli_harness import free_port, local_dir, run, stop_server, user_env

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX lock, socket and token-file rules')

NO, AUTH, CONFLICT, UNREACHABLE = 1, 4, 5, 7


class Hidden:
    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return '<hidden>'


def _rendered(exc) -> str:
    return ''.join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())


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


def _user(monkeypatch, tmp_path, token_file: bool = True):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'apuq'))
    if token_file:
        monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner.tok'))
    else:
        monkeypatch.delenv('APU_TOKEN_FILE', raising=False)


def _hold_lock(local: Path, pid: int):
    from apuq.cli.local import process_start
    fd = os.open(local / 'server.lock', os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.pwrite(fd, f'{pid} {process_start(pid)}\n'.encode(), 0)
    return fd


HOLDER = ('import fcntl, os, sys, time\n'
          'fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n'
          'fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
          'os.pwrite(fd, (str(os.getpid()) + " " + sys.argv[2] + "\\n").encode(), 0)\n'
          'print("held", flush=True)\n'
          'time.sleep(120)\n')


def _lock_holder(local: Path):
    """Another process holding server.lock with its own pid and start time, as a live server would."""
    proc = subprocess.Popen([sys.executable, '-c', HOLDER, str(local / 'server.lock'), 'START'],
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == 'held', 'the lock holder did not take the lock'
    from apuq.cli.local import process_start
    with open(local / 'server.lock', 'r+') as f:
        f.write(f'{proc.pid} {process_start(proc.pid)}\n')
    return proc


def _record(local: Path, url: str, pid: int, control: str = 'c' * 48, instance: str = 'a' * 32) -> None:
    (local / 'server.json').write_text(json.dumps({
        'url': url, 'pid': pid, 'version': '1.1.0', 'instance': instance, 'control': control,
        'db': str(local / 'apuq.db'), 'tokens': str(local / 'tokens.json')}))
    (local / 'server.json').chmod(0o600)


class _Fake(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def address_string(self):
        return 'fake'

    def do_GET(self):  # noqa: N802
        self.server.seen.append((self.path, self.headers.get('Authorization') is not None,
                                 self.headers.get('X-APUQ-Control') is not None))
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


class _UnixHTTP(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _serve(server, mode, identity, location):
    server.mode, server.identity, server.location, server.seen = mode, identity, location, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _fake_tcp(mode: str = 'identity', identity: str = 'owner', location: str = ''):
    return _serve(ThreadingHTTPServer(('127.0.0.1', 0), _Fake), mode, identity, location)


def _fake_unix(path: Path, mode: str = 'identity', identity: str = 'owner', location: str = ''):
    """Binds by the short name inside the dir, as the product does (local.in_dir): a full path over the AF_UNIX
    limit (108 bytes Linux, 104 macOS) fails to bind for a long temp root (ceo 22932, the #117 sweep)."""
    from apuq.cli import local
    with local.in_dir(path.parent):
        server = _UnixHTTP(path.name, _Fake)
    return _serve(server, mode, identity, location)


def _fake_uvicorn(monkeypatch, seen: dict):
    """A uvicorn stand-in: Config keeps its kwargs, Server.run returns at once and keeps the sockets."""
    module = types.ModuleType('uvicorn')

    class Config:
        def __init__(self, app, **kwargs):
            self.app, self.kwargs = app, kwargs
            seen['config'] = kwargs

    class Server:
        def __init__(self, config):
            self.config, self.should_exit = config, False

        def run(self, sockets=None):
            seen['sockets'] = sockets
            for sock in sockets or ():
                sock.close()

    import uvicorn.config as real_config  # the log config is copied from the real one
    module.Config, module.Server, module.config = Config, Server, real_config
    monkeypatch.setitem(sys.modules, 'uvicorn', module)
    monkeypatch.setitem(sys.modules, 'uvicorn.config', real_config)


def _port_bound(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(('127.0.0.1', port))
        except OSError:
            return True
    return False


def _run_child_in_process(monkeypatch, tmp_path, seen: dict):
    """serverproc.main in this process with a fake uvicorn; returns (rc or None, exception or None)."""
    from apuq.cli import local as local_mod, serverproc
    directory = local_mod.home() / 'local'
    tokens = directory / 'tokens.json'
    if not tokens.exists():
        tokens.write_text(json.dumps({'version': 1, 'identities': {
            'owner': hashlib.sha256(b'S' * 64).hexdigest()}}))
        tokens.chmod(0o600)
    _fake_uvicorn(monkeypatch, seen)
    port = free_port()
    seen['port'] = port
    try:
        return serverproc.main(['--port', str(port)]), None
    except BaseException as e:  # noqa: BLE001 - the test renders it
        return None, e


# C1: the child binds its listener before it publishes the record, and credentials never travel over TCP.
def test_c1_the_record_is_published_only_after_the_port_is_bound(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod
    _user(monkeypatch, tmp_path)
    _private_home(tmp_path)
    seen = {}
    real_replace = os.replace

    def replace_and_probe(src, dst, *a, **k):
        if str(dst).endswith('server.json'):
            seen.setdefault('bound_at_publish', _port_bound(seen['port']))
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(local_mod.os, 'replace', replace_and_probe)
    _run_child_in_process(monkeypatch, tmp_path, seen)
    assert seen.get('bound_at_publish') is True, 'server.json was published while the port was still free'


def test_c1_status_sends_no_bearer_over_tcp(tmp_path):
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'S' * 64)
    fake = _fake_tcp()
    fd = _hold_lock(local, os.getpid())
    try:
        _record(local, f'http://127.0.0.1:{fake.server_address[1]}', os.getpid())
        run(user_env(tmp_path), 'server', 'status')
    finally:
        os.close(fd)
        fake.shutdown()
    assert not any(bearer for _, bearer, _ in fake.seen), 'status sent the owner bearer over TCP'


def test_c1_stop_sends_no_control_key_over_tcp(tmp_path):
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'S' * 64)
    fake = _fake_tcp()
    holder = _lock_holder(local)
    try:
        _record(local, f'http://127.0.0.1:{fake.server_address[1]}', holder.pid)
        run(user_env(tmp_path), 'server', 'stop', timeout=60)
    finally:
        holder.kill()
        holder.wait()
        fake.shutdown()
    assert not any(control for _, _, control in fake.seen), 'stop sent the control key over TCP'


# C2: the whole directory chain is owner-controlled, and server.json is opened without following a link.
def test_c2_a_private_home_under_a_writable_ancestor_is_refused(tmp_path):
    shared = tmp_path / 'shared'
    shared.mkdir()
    shared.chmod(0o777)
    home = shared / 'apuq'
    (home / 'local').mkdir(parents=True)
    home.chmod(0o700)
    (home / 'local').chmod(0o700)
    status = run(user_env(tmp_path, APUQ_HOME=str(home)), 'server', 'status')
    shared.chmod(0o700)
    assert status.returncode == AUTH, 'a private APUQ_HOME under a 0777 ancestor was accepted'


def test_c2_known_negative_a_sticky_ancestor_with_an_owned_child_is_accepted(tmp_path):
    shared = tmp_path / 'sticky'
    shared.mkdir()
    shared.chmod(0o1777)
    home = shared / 'apuq'
    (home / 'local').mkdir(parents=True)
    home.chmod(0o700)
    (home / 'local').chmod(0o700)
    status = run(user_env(tmp_path, APUQ_HOME=str(home)), 'server', 'status')
    shared.chmod(0o700)
    assert status.returncode == UNREACHABLE, 'a sticky ancestor with an owned child was refused'


def _c2_symlinked_record_status(tmp_path):
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'S' * 64)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir(mode=0o700)
    _record(elsewhere, f'http://127.0.0.1:{free_port()}', os.getpid())
    (local / 'server.json').symlink_to(elsewhere / 'server.json')
    fd = _hold_lock(local, os.getpid())
    try:
        status = run(user_env(tmp_path), 'server', 'status')
    finally:
        os.close(fd)
    return status


def _c2_refused(status) -> bool:
    # The refusal's own words, not the path: shown() may cut the path before "server.json" (ceo 22949 N1).
    lines = status.stderr.splitlines()
    return ('the server record is refused' in status.stderr
            and any(line.startswith('because:') and line.endswith('cannot be opened (or is a symlink)') for line in lines))


def test_c2_a_symlinked_server_record_is_refused(tmp_path):
    status = _c2_symlinked_record_status(tmp_path)
    assert status.returncode == NO and _c2_refused(status), 'a symlinked server.json was followed'


# ceo 22949 N1: shown() cuts a path at 128 characters, so a long tmp_path (macOS /private/var/folders/...) must not
# make the check miss a refusal the product still gives.
def test_c2_symlinked_record_refusal_is_seen_under_a_long_home(tmp_path):
    deep = tmp_path / ('p' * 120)
    deep.mkdir(mode=0o700)
    assert len(str(deep / 'apuq' / 'local' / 'server.json')) > 128, 'the long home is not long enough to test the cut'
    status = _c2_symlinked_record_status(deep)
    assert status.returncode == NO and _c2_refused(status), 'a symlinked server.json was followed'


# C3: the control key is never a plain local of a frame a traceback renders.
def test_c3_a_record_write_failure_traceback_hides_the_control_key(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod, serverproc
    _user(monkeypatch, tmp_path)
    _private_home(tmp_path)
    canary = Hidden('Q' * 48)
    monkeypatch.setattr(serverproc._random, 'token_urlsafe', lambda n=None: canary.value)

    def fail_replace(src, dst, *a, **k):
        raise OSError('injected record-write failure')
    monkeypatch.setattr(local_mod.os, 'replace', fail_replace)
    seen = {}
    rc, error = _run_child_in_process(monkeypatch, tmp_path, seen)
    text = _rendered(error) if error is not None else ''
    assert rc != 0, 'serverproc reported success after the record write failed'
    assert canary.value not in text, 'the record-write failure traceback shows the control key'


def test_c3_a_stop_http_failure_traceback_hides_the_control_key(monkeypatch, tmp_path):
    from apuq.cli import server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'S' * 64)
    canary = Hidden('P' * 48)
    holder = _lock_holder(local)
    try:
        _record(local, f'http://127.0.0.1:{free_port()}', holder.pid, control=canary.value)
        with pytest.raises(CliError) as failed:
            server.stop(argparse.Namespace(_prog='apuq'))
        text = _rendered(failed.value)
    finally:
        holder.kill()
        holder.wait()
    assert canary.value not in text, 'the stop failure traceback shows the control key'


# C4: the control key is at least 48 URL-safe characters, and a shorter one in a record is refused.
def test_c4_a_43_character_control_key_is_refused():
    from apuq.cli import local as local_mod
    record = {'url': 'http://127.0.0.1:8787', 'pid': 2, 'instance': 'a' * 32, 'control': 'c' * 43}
    assert local_mod.record_problem(record) is not None, 'a 43-character control key passed the record check'


def test_c4_the_generated_control_key_has_48_characters(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    keys = []
    real_replace = os.replace

    def keep_control(src, dst, *a, **k):
        if str(dst).endswith('server.json'):
            keys.append(len(json.loads(Path(src).read_text())['control']))
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(local_mod.os, 'replace', keep_control)
    _run_child_in_process(monkeypatch, tmp_path, {})
    assert keys and keys[0] >= 48, 'the generated control key is shorter than 48 characters'
    assert not (local / 'server.json').exists(), 'the record outlived the server'


# C5: no rotation while the port is busy, and a failed digest write leaves the previous credential in place.
def test_c5_a_busy_port_rotates_nothing(monkeypatch, tmp_path):
    from apuq.cli import server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    old = Hidden('O' * 64)
    path = _token_file(tmp_path, old.value)
    with socket.socket() as busy:
        busy.bind(('127.0.0.1', 0))
        busy.listen()
        with pytest.raises(CliError) as refused:
            server.start(argparse.Namespace(port=busy.getsockname()[1], detach=True, reset_owner=True,
                                            _prog='apuq'))
    kept = path.read_text().strip() == old.value
    assert refused.value.code == CONFLICT, 'a busy port did not exit 5'
    assert kept, 'the owner token was rotated although the port was busy'


def test_c5_a_failed_digest_write_keeps_the_previous_credential(monkeypatch, tmp_path):
    from apuq import tokens as tokens_mod
    from apuq.cli import server
    _user(monkeypatch, tmp_path)
    old = Hidden('O' * 64)
    path = _token_file(tmp_path, old.value)

    def fail(*a, **k):
        raise OSError('injected digest-write failure')
    monkeypatch.setattr(tokens_mod, 'write_identities', fail)
    with pytest.raises(BaseException):
        server.start(argparse.Namespace(port=free_port(), detach=True, reset_owner=True, _prog='apuq'))
    kept = path.read_text().strip() == old.value
    assert kept, 'a failed digest write left the new credential paired with the old digest'


# C6: credentials are scoped to one state directory.
class _FakeKeychain:
    def __init__(self):
        self.entries = {}

    def get_password(self, service, account):
        return self.entries.get((service, account))

    def set_password(self, service, account, value):
        self.entries[(service, account)] = value


def _owner_digest(local: Path):
    return json.loads((local / 'tokens.json').read_text())['identities']['owner']


def test_c6_a_reset_in_one_home_keeps_the_keychain_owner_of_another(monkeypatch, tmp_path):
    from apuq.cli import secrets, server
    fake = _FakeKeychain()
    monkeypatch.setattr(secrets, 'keychain', lambda: fake)
    homes = []
    for name in ('a', 'b'):
        base = tmp_path / name
        base.mkdir(mode=0o700)
        _user(monkeypatch, base, token_file=False)
        local = _private_home(base)
        server._store_owner(local, name == 'b')
        homes.append((base, local))
    base_a, local_a = homes[0]
    _user(monkeypatch, base_a, token_file=False)
    match = hashlib.sha256(secrets.read_token(secrets.OWNER).reveal().encode()).hexdigest() == _owner_digest(local_a)
    assert match, "a reset in home b replaced home a's keychain owner token"


def test_c6_one_token_file_cannot_serve_two_homes(monkeypatch, tmp_path):
    from apuq.cli import server
    from apuq.cli.out import CliError
    token = tmp_path / 'owner.tok'
    refused = []
    for name in ('a', 'b'):
        base = tmp_path / name
        base.mkdir(mode=0o700)
        monkeypatch.setenv('HOME', str(base))
        monkeypatch.setenv('APUQ_HOME', str(base / 'apuq'))
        monkeypatch.setenv('APU_TOKEN_FILE', str(token))
        local = _private_home(base)
        try:
            server._store_owner(local, False)
        except CliError as e:
            refused.append((name, e.code))
    assert refused == [('b', AUTH)], 'one APU_TOKEN_FILE was accepted by two APUQ homes'


# C7: a credential is published whole: never a partial file at the final path.
def _short_writes(monkeypatch, module, fail_after: int | None = None):
    real = os.write
    calls = []

    def short(fd, data):
        calls.append(1)
        if fail_after is not None and len(calls) > fail_after:
            raise OSError('injected interruption')
        return real(fd, bytes(data[:10]))
    monkeypatch.setattr(module.os, 'write', short)


@pytest.mark.parametrize('existing', [None, ''])
def test_c7_a_short_write_publishes_a_whole_token(monkeypatch, tmp_path, existing):
    from apuq.cli import secrets, server
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    if existing is not None:
        _token_file(tmp_path, existing).write_bytes(b'')
    _short_writes(monkeypatch, secrets)
    server._store_owner(local, False)
    monkeypatch.undo()
    content = (tmp_path / 'owner.tok').read_text().strip()
    whole = len(content) == 64 and hashlib.sha256(content.encode()).hexdigest() == _owner_digest(local)
    assert whole, 'a short write left a partial owner token'


@pytest.mark.parametrize('existing', [None, ''])
def test_c7_an_interrupted_write_leaves_no_partial_token(monkeypatch, tmp_path, existing):
    from apuq.cli import secrets, server
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    if existing is not None:
        _token_file(tmp_path, existing).write_bytes(b'')
    _short_writes(monkeypatch, secrets, fail_after=1)
    try:
        server._store_owner(local, False)
    except BaseException:  # noqa: BLE001 - the interruption may surface as any error; the file decides
        pass
    monkeypatch.undo()
    path = tmp_path / 'owner.tok'
    content = path.read_bytes() if path.exists() else None
    assert content in (None, b''), 'an interrupted write left a partial owner token at the final path'


# C8: an incomplete request cannot keep the server alive after an authorized shutdown.
def test_c8_the_server_has_a_drain_deadline_below_the_stop_wait(monkeypatch, tmp_path):
    from apuq.cli import server
    _user(monkeypatch, tmp_path)
    _private_home(tmp_path)
    seen = {}
    _run_child_in_process(monkeypatch, tmp_path, seen)
    drain = (seen.get('config') or {}).get('timeout_graceful_shutdown')
    assert drain is not None and 0 < drain < server.STOP_WAIT, 'the server has no drain deadline below the stop wait'


def test_c8_an_incomplete_request_does_not_hold_the_lock(tmp_path):
    env = user_env(tmp_path)
    port = free_port()
    started = run(env, 'server', 'start', '--detach', '--port', str(port))
    assert started.returncode == 0, 'server start --detach did not exit 0'
    hanging = socket.create_connection(('127.0.0.1', port))
    try:
        hanging.sendall(b'POST /queues HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n'
                        b'Content-Length: 1000\r\n\r\n{"name"')
        time.sleep(0.5)
        stopped = run(env, 'server', 'stop', timeout=60)
    finally:
        hanging.close()
        stop_server(env, timeout=60)
    assert stopped.returncode == 0, 'an incomplete request kept the server lock after an authorized shutdown'


# NIT 1: the open helpers close their fd when the fd check itself fails.
def _open_fds() -> int:
    return len(os.listdir('/proc/self/fd'))


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='counts /proc/self/fd')
def test_nit1_token_open_closes_its_fd_when_fstat_fails(monkeypatch, tmp_path):
    from apuq.cli import secrets
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    _token_file(tmp_path, 'F' * 64)

    real = os.fstat

    def fail_on_token(fd):
        if isinstance(fd, int) and os.readlink(f'/proc/self/fd/{fd}').endswith('owner.tok'):
            raise OSError('injected fstat failure')
        return real(fd)
    before = _open_fds()
    monkeypatch.setattr(secrets.os, 'fstat', fail_on_token)
    with pytest.raises((CliError, OSError)):
        secrets.read_token(secrets.OWNER)
    monkeypatch.undo()
    assert _open_fds() == before, 'the token open helper leaked its fd'


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='counts /proc/self/fd')
def test_nit1_log_open_closes_its_fd_when_fstat_fails(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod
    from apuq.cli.out import CliError
    local = _private_home(tmp_path)

    def fail(fd):
        raise OSError('injected fstat failure')
    before = _open_fds()
    monkeypatch.setattr(local_mod.os, 'fstat', fail)
    with pytest.raises((CliError, OSError)):
        local_mod.open_private_append(local / 'server.log')
    monkeypatch.undo()
    assert _open_fds() == before, 'the log open helper leaked its fd'


# NIT 2: a locked caller's record check does not drop its own lifecycle lock.
PROBE = ('import fcntl, os, sys\nfd = os.open(sys.argv[1], os.O_RDWR)\n'
         'try:\n    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\nexcept OSError:\n    sys.exit(3)\nsys.exit(0)\n')


def test_nit2_a_nested_record_check_keeps_the_lifecycle_lock(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod, server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)
    (local / 'server.lock').touch(mode=0o600)
    _record(local, f'http://127.0.0.1:{free_port()}', 2)
    with local_mod.lifecycle(local):
        with pytest.raises(CliError):
            server._live_record(local)
        held = subprocess.run([sys.executable, '-c', PROBE, str(local / 'lifecycle.lock')]).returncode
    assert held == 3, 'a nested record check dropped the outer lifecycle lock'


# NIT 4: the credentialed call reaches the server it was meant for, and its redirect is not followed.
def _status_with_unix_fake(tmp_path, **fake_args):
    local = _private_home(tmp_path)
    _token_file(tmp_path, 'S' * 64)
    tcp = _fake_tcp()
    unix = _fake_unix(local / 'server.sock', **fake_args)
    fd = _hold_lock(local, os.getpid())
    try:
        _record(local, f'http://127.0.0.1:{tcp.server_address[1]}', os.getpid())
        status = run(user_env(tmp_path), 'server', 'status')
    finally:
        os.close(fd)
        unix.shutdown()
        tcp.shutdown()
    return status, unix, tcp


# ceo 22932: the #117 sweep failed these two with "AF_UNIX path too long" once the temp root passed ~24 characters
# (and macOS tmp_path, under /private/var/folders, holds only 103 bytes). The product binds and connects by the
# short name inside the dir (local.in_dir); the fake must too. LONG puts server.sock past 108 bytes on any root.
LONG = 'h' * 120


def _home(tmp_path, pad: str) -> Path:
    if not pad:
        return tmp_path
    home = tmp_path / pad
    home.mkdir(mode=0o700)
    assert len(str(home / 'apuq' / 'local' / 'server.sock')) > 108, 'the padded home is not past the AF_UNIX limit'
    return home


@pytest.mark.parametrize('pad', ['', LONG], ids=['short-home', 'long-home'])
def test_nit4_status_follows_no_redirect_from_the_owner_socket(tmp_path, pad):
    other = _fake_tcp()
    try:
        status, unix, tcp = _status_with_unix_fake(
            _home(tmp_path, pad), mode='redirect', location=f'http://127.0.0.1:{other.server_address[1]}')
    finally:
        other.shutdown()
    reached = any(path == '/whoami' and bearer for path, bearer, _ in unix.seen)
    assert reached, 'status did not send its authenticated request to the owner socket'
    assert other.seen == [], 'status followed a redirect from the owner socket'


@pytest.mark.parametrize('pad', ['', LONG], ids=['short-home', 'long-home'])
def test_nit4_status_prints_no_invalid_identity_from_the_owner_socket(tmp_path, pad):
    canary = Hidden('Z' * 60)
    status, unix, tcp = _status_with_unix_fake(_home(tmp_path, pad), identity=canary.value)
    reached = any(path == '/whoami' for path, _, _ in unix.seen)
    shown = canary.value in status.stdout + status.stderr
    assert reached, 'status did not ask the owner socket'
    assert not shown, 'status printed a token-shaped identity verbatim'
