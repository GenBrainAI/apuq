"""Metadata snapshots must not reserve SQLite's writer lock."""
import hashlib
import sqlite3
import traceback

import httpx
from quiet_credentials import Credentials, Secret, response_json

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
import apuq.http as http


@pytest.mark.parametrize('route', ['/queues', '/queues/q'])
def test_metadata_reads_while_another_connection_writes(tmp_path, monkeypatch, route):
    path = str(tmp_path / 'queue.db')
    service = APUQ(SQLiteStore(path))
    service.create_queue('q', 'owner')
    service.store._conn.execute('PRAGMA busy_timeout=0')
    # Use the app's shared-service path with a real file-backed WAL store.
    monkeypatch.setattr(http, 'APUQ', lambda *args, **kwargs: service)
    token = Secret('read-snapshot-test-' + 'x' * 64)
    app = http.create_app(':memory:', {hashlib.sha256(token.encode()).hexdigest(): 'owner'})
    headers = Credentials(Authorization='Bearer ' + token)
    try:
        with TestClient(app) as client, sqlite3.connect(path, isolation_level=None) as writer:
            writer.execute('BEGIN IMMEDIATE')
            writer.execute("UPDATE queues SET domain='pending' WHERE name='q'")
            try:
                response = client.get(route, headers=headers)
                assert response.status_code == 200
                row = response_json(response)['queues'][0] if route == '/queues' else response_json(response)
                domain_matches = row['domain'] == ''
                assert domain_matches, 'metadata read saw uncommitted state'
            finally:
                writer.execute('COMMIT')
            response = client.get(route, headers=headers)
            assert response.status_code == 200
            row = response_json(response)['queues'][0] if route == '/queues' else response_json(response)
            domain_matches = row['domain'] == 'pending'
            assert domain_matches, 'metadata read missed committed state'
    finally:
        service.store.close()


@pytest.mark.parametrize('route', ['/queues', '/queues/q'])
@pytest.mark.parametrize('identity', ['cold-bootstrap', 'warm-scoped'])
def test_file_app_metadata_does_not_wait_for_wal_writer(tmp_path, route, identity):
    """Exercise real app initialization and per-request scoped authentication."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from apuq.credentials import Credentials as Issuer

    path = str(tmp_path / 'file-app.db')
    store = SQLiteStore(path)
    APUQ(store).create_queue('q', 'owner')
    store.close()
    token = Secret('snapshot-bootstrap-' + 'x' * 64)
    bootstrap = {hashlib.sha256(token.encode()).hexdigest(): 'owner'}
    if identity == 'warm-scoped':
        issued = Credentials(Issuer(path, bootstrap).issue('owner', 'q', 'reader', ['view']))
        token = Secret(issued['token'])
    headers = Credentials(Authorization='Bearer ' + token)
    app = http.create_app(path, bootstrap)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        if identity == 'warm-scoped':
            response = pool.submit(client.get, route, headers=headers).result(timeout=5)
            assert bool(response.status_code == 200), 'warm-up metadata read failed'
        with sqlite3.connect(path, isolation_level=None) as writer:
            writer.execute('BEGIN IMMEDIATE')
            writer.execute("UPDATE queues SET domain='pending' WHERE name='q'")
            pending = pool.submit(client.get, route, headers=headers)
            completed_under_lock = False
            try:
                response = pending.result(timeout=2)
                completed_under_lock = True
            except TimeoutError:
                pass
            finally:
                writer.execute('COMMIT')
            # Always drain the worker after releasing the lock, including the
            # failing control, so the test never leaves a locked connection.
            response = pending.result(timeout=5)
            assert completed_under_lock, 'metadata read waited for the WAL writer'
            assert bool(response.status_code == 200), 'metadata read failed'
            row = response_json(response)['queues'][0] if route == '/queues' else response_json(response)
            domain_matches = row['domain'] == ''
            assert domain_matches, 'metadata read saw uncommitted state'
            response = client.get(route, headers=headers)
            assert bool(response.status_code == 200), 'post-commit metadata read failed'
            row = response_json(response)['queues'][0] if route == '/queues' else response_json(response)
            domain_matches = row['domain'] == 'pending'
            assert domain_matches, 'metadata read missed committed state'


@pytest.mark.parametrize('route', ['/queues', '/queues/q'])
@pytest.mark.parametrize('identity', ['cold-bootstrap', 'warm-scoped'])
@pytest.mark.parametrize('body_kind', ['malformed', 'later-assertion'])
def test_file_app_snapshot_failures_hide_response_locals(tmp_path, monkeypatch, route, identity, body_kind):
    marker = 'synthetic-snapshot-response-' + 'Z' * 64
    if body_kind == 'malformed':
        response = httpx.Response(200, text=marker)
    else:
        row = {'domain': marker}
        response = httpx.Response(200, json={'queues': [row]} if route == '/queues' else row)
    monkeypatch.setattr(TestClient, 'get', lambda *a, **k: response)
    try:
        test_file_app_metadata_does_not_wait_for_wal_writer(tmp_path, route, identity)
    except AssertionError as error:
        report = ''.join(traceback.TracebackException(type(error), error,
            error.__traceback__.tb_next, capture_locals=True).format())
    else:
        raise AssertionError('forced snapshot failure did not run')
    assert marker not in report, 'snapshot failure exposed response content'
    expected = 'response JSON decode failed' if body_kind == 'malformed' else 'metadata read saw uncommitted state'
    assert expected in report, 'snapshot failure did not reach the intended assertion'


@pytest.mark.parametrize('route', ['/queues', '/queues/q'])
@pytest.mark.parametrize('body_kind', ['malformed', 'later-assertion'])
def test_shared_snapshot_failures_hide_response_locals(tmp_path, monkeypatch, route, body_kind):
    marker = 'synthetic-shared-response-' + 'Z' * 64
    if body_kind == 'malformed':
        response = httpx.Response(200, text=marker)
    else:
        row = {'domain': marker}
        response = httpx.Response(200, json={'queues': [row]} if route == '/queues' else row)
    monkeypatch.setattr(TestClient, 'get', lambda *a, **k: response)
    try:
        test_metadata_reads_while_another_connection_writes(tmp_path, monkeypatch, route)
    except AssertionError as error:
        report = ''.join(traceback.TracebackException(type(error), error,
            error.__traceback__.tb_next, capture_locals=True).format())
    else:
        raise AssertionError('forced shared snapshot failure did not run')
    assert marker not in report, 'shared snapshot failure exposed response content'
    expected = 'response JSON decode failed' if body_kind == 'malformed' else 'metadata read saw uncommitted state'
    assert expected in report, 'shared snapshot failure did not reach the intended assertion'
