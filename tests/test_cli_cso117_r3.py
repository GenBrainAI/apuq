"""apuq #117 r2 re-read (ceo 23:2xZ, seq 22731): server stop must work with any APUQ_HOME and any uvicorn loop.

Each test but the known-negative fails at a601930: a long APUQ_HOME put server.sock over the AF_UNIX limit (start
exit 7), and under uvloop a Unix connection's ASGI scope has server=None, so the valid control key got 403."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from cli_harness import free_port, local_dir, run, stop_server, user_env

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX lock and socket rules')

KEY = 'k' * 48


def _shutdown(scope_extra: dict, key: str = KEY):
    """POST the shutdown route with a hand-made ASGI scope; returns (status, stopped)."""
    from fastapi import FastAPI

    from apuq.cli import secrets, serverproc
    app = FastAPI()
    stopped = []
    serverproc.add_shutdown_route(app, secrets.Secret(KEY), lambda: stopped.append(True))
    scope = {'type': 'http', 'http_version': '1.1', 'method': 'POST', 'scheme': 'http',
             'path': serverproc.SHUTDOWN_PATH, 'raw_path': serverproc.SHUTDOWN_PATH.encode(), 'query_string': b'',
             'root_path': '', 'headers': [(b'x-apuq-control', key.encode()), (b'content-length', b'0')],
             **scope_extra}
    sent = []

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(message):
        sent.append(message)
    asyncio.run(app(scope, receive, send))
    status = next(m['status'] for m in sent if m['type'] == 'http.response.start')
    return status, bool(stopped)


def test_uvloop_unix_scope_with_no_server_address_accepts_the_valid_key():
    status, stopped = _shutdown({'server': None, 'client': None})
    assert status == 200 and stopped, 'a Unix connection as uvloop reports it refused the valid control key'


def test_known_negative_a_tcp_scope_refuses_the_valid_key():
    status, stopped = _shutdown({'server': ('127.0.0.1', 8787), 'client': ('127.0.0.1', 50000)})
    assert status == 403 and not stopped, 'a TCP connection was accepted by the shutdown route'


def test_known_negative_a_unix_scope_refuses_a_wrong_key():
    status, stopped = _shutdown({'server': None, 'client': None}, key='w' * 48)
    assert status == 403 and not stopped, 'a wrong control key was accepted'


def test_a_long_apuq_home_starts_answers_and_stops(tmp_path):
    home = tmp_path / ('h' * 120) / 'apuq'
    home.parent.mkdir(mode=0o700)
    env = user_env(tmp_path, APUQ_HOME=str(home))
    started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
    try:
        status = run(env, 'server', 'status')
        stopped = run(env, 'server', 'stop')
    finally:
        stop_server(env)
    assert len(str(home / 'local' / 'server.sock')) > 108, 'the test home is not past the AF_UNIX limit'
    assert started.returncode == 0, 'server start failed under a long APUQ_HOME'
    assert status.returncode == 0, 'server status failed under a long APUQ_HOME'
    assert stopped.returncode == 0, 'server stop failed under a long APUQ_HOME'
    assert not (home / 'local' / 'server.json').exists(), 'the record outlived the stopped server'
