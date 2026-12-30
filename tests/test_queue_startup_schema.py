"""Round-5 controls for legacy journal transitions and queue metadata schema."""
import concurrent.futures
import hashlib
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from apuq import SQLiteStore
from apuq.http import create_app
import apuq.store as store_module
from test_queue_protocol import LEGACY_SQL


def injected_connection(monkeypatch, failures):
    original = sqlite3.connect
    calls = []

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == 'PRAGMA journal_mode = WAL':
                calls.append(sql)
                if failures:
                    raise failures.pop(0)
            return super().execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        return original(*args, **kwargs, factory=Connection)

    monkeypatch.setattr(store_module.sqlite3, 'connect', connect)
    return calls


def busy():
    error = sqlite3.OperationalError('database is locked')
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


def test_wal_transition_retries_busy_and_preserves_success(tmp_path, monkeypatch):
    calls = injected_connection(monkeypatch, [busy()])
    store = SQLiteStore(str(tmp_path / 'retry.db'))
    try:
        assert len(calls) == 2
        assert store._conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    finally:
        store.close()


def test_wal_transition_does_not_retry_other_operational_errors(tmp_path, monkeypatch):
    error = sqlite3.OperationalError('not a database')
    error.sqlite_errorcode = sqlite3.SQLITE_NOTADB
    calls = injected_connection(monkeypatch, [error])
    with pytest.raises(sqlite3.OperationalError) as caught:
        SQLiteStore(str(tmp_path / 'invalid.db'))
    assert caught.value is error
    assert len(calls) == 1


def test_wal_retry_stays_within_existing_timeout(tmp_path, monkeypatch):
    elapsed = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds

    monkeypatch.setattr(store_module, 'time', SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep), raising=False)
    calls = injected_connection(monkeypatch, [busy() for _ in range(10000)])
    with pytest.raises(sqlite3.OperationalError):
        SQLiteStore(str(tmp_path / 'busy.db'))
    assert len(calls) > 1, 'busy transition was never retried'
    assert sleeps and 29.9 <= elapsed[0] <= 30.0, 'retry exceeded or bypassed the existing timeout'


@pytest.mark.parametrize('mode', ['DELETE', 'WAL'])
def test_legacy_openers_agree_from_both_journal_modes(tmp_path, mode):
    path = str(tmp_path / 'legacy.db')
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA journal_mode=' + mode).fetchone()[0] == mode.lower()
        db.executescript(LEGACY_SQL)

    def read(_):
        store = SQLiteStore(path)
        try:
            return {name: store.get_queue(name).protocol for name in ('g', 'c', 'm', 'e')}
        finally:
            store.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(read, range(16)))
    assert all(row == {'g': 'goals', 'c': 'conversation', 'm': 'mixed', 'e': 'goals'} for row in rows)


@pytest.mark.parametrize(('path', 'codes'), [('/queues', {'200', '401'}),
                                             ('/queues/{queue}', {'200', '401', '403', '422'})])
def test_queue_schema_lists_only_served_refusals(path, codes):
    app = create_app(':memory:', {hashlib.sha256(b'S' * 64).hexdigest(): 'reader'})
    responses = app.openapi()['paths'][path]['get']['responses']
    assert set(responses) == codes


def test_queue_schema_controls_match_real_metadata_responses():
    app = create_app(':memory:', {hashlib.sha256(b'S' * 64).hexdigest(): 'reader'})
    with TestClient(app) as client:
        assert client.get('/queues').status_code == 401
        client.headers['Authorization'] = 'Bearer ' + 'S' * 64
        assert client.get('/queues').json() == {'queues': []}
        response = client.get('/queues/absent')
        assert response.status_code == 403
        assert response.json()['error'] == 'MissingGrant'
        assert client.post('/queues', json={'name': 'owned'}).status_code == 201
        assert client.get('/queues/owned').status_code == 200
