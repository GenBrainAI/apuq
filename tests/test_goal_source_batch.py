"""Q-T3 D3/D6: real HTTP, durable source and transactional refusal controls."""
import hashlib
import json
import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient
from apuq import APUQ, SQLiteStore
from apuq.http import create_app
from conftest import acc
from quiet_credentials import Credentials, Secret, response_json
from test_queue_protocol import LEGACY_SQL


def ok(value):
    diagnostic_ok = bool(value)
    assert diagnostic_ok, 'Q-T3 contract failed'


@pytest.fixture
def api(tmp_path):
    path = str(tmp_path / 'batch.db')
    token = Secret(secrets.token_urlsafe(48))
    other = Secret(secrets.token_urlsafe(48))
    hashes = Credentials({hashlib.sha256(token.encode()).hexdigest(): 'owner',
                          hashlib.sha256(other.encode()).hexdigest(): 'other'})
    app = create_app(path, hashes)
    with TestClient(app, raise_server_exceptions=False, headers=Credentials({'Authorization': 'Bearer ' + token})) as client:
        ok(client.post('/queues', json={'name': 'stocks'}).status_code == 201)
        yield client, path, other


def body(**extra):
    return {'goal': 'visible outcome', 'acceptance': acc(), **extra}


def test_source_equals_row_in_column_order(api):
    client, path, _ = api
    source = {'ticker': 'ABC', 'name': 'Example', 'alpha': 'last'}
    response = client.post('/queues/stocks/goals', json=body(source=source))
    ok(response.status_code == 201)
    ref = response_json(response)['ref']
    fetched = response_json(client.get('/goals/' + ref))
    ok(fetched['source'] == source and list(fetched['source']) == list(source))
    with sqlite3.connect(path) as db:
        raw = db.execute('SELECT source FROM goals').fetchone()[0]
    ok(list(json.loads(raw)) == list(source))
    refused = client.post('/queues/stocks/goals', json=body(source={'x': 1}))
    ok(refused.status_code == 422)
    ok(len(response_json(client.get('/queues/stocks/goals'))['goals']) == 1)


@pytest.mark.parametrize('source', [{str(i): '' for i in range(65)}, {'x': 'a' * 16384}, {'x': '\ud800'}])
def test_source_bounds(api, source):
    client, _, _ = api
    ok(client.post('/queues/stocks/goals', json=body(source={'x': 'ok'})).status_code == 201)
    raw = json.dumps(body(source=source)).encode()
    ok(client.post('/queues/stocks/goals', content=raw, headers={'Content-Type': 'application/json'}).status_code == 422)
    ok(len(response_json(client.get('/queues/stocks/goals'))['goals']) == 1)


def test_migrate_source(tmp_path):
    path = str(tmp_path / 'legacy.db')
    with sqlite3.connect(path) as db:
        db.executescript(LEGACY_SQL)
        ok('source' not in [r[1] for r in db.execute('PRAGMA table_info(goals)')])
    store = SQLiteStore(path)
    try:
        old = store.get_goal('g', 1)
        ok(hasattr(old, 'source') and old.source is None)
        service = APUQ(store)
        new = service.add_goal('owner', 'g', 'new', acceptance=acc(), source={'z': '1', 'a': '2'})
        ok(list(store.get_goal('g', new.id).source) == ['z', 'a'])
    finally:
        store.close()


def test_batch_all_or_none(api):
    client, _, _ = api
    good = {'goals': [body(), body()]}
    ok(client.post('/queues/stocks/goals/batch', json=good).status_code == 201)
    bad = {'goals': [body(), body(), body(size='invalid')]}
    ok(client.post('/queues/stocks/goals/batch', json=bad).status_code == 422)
    ok(len(response_json(client.get('/queues/stocks/goals'))['goals']) == 2)


def test_batch_refusal_row_survives_rollback(api):
    client, _, other = api
    response = client.post('/queues/stocks/goals/batch', json={'goals': [body()]},
                           headers=Credentials({'Authorization': 'Bearer ' + other}))
    ok(response.status_code == 403)
    rows = response_json(client.get('/queues/stocks/refusals'))['refusals']
    ok(len(rows) == 1 and rows[0]['op'] == 'enqueue')
    ok(response_json(client.get('/queues/stocks/goals'))['goals'] == [])
    ok(client.post('/queues/stocks/goals/batch', json={'goals': [body()]}).status_code == 201)


def test_raw_body_over_cap_413_unchanged(api):
    client, _, _ = api
    raw = json.dumps({'goals': [body(goal='x' * 9000) for _ in range(950)]}).encode()
    ok(len(raw) > 8 * 1024 * 1024)
    ok(client.post('/queues/stocks/goals/batch', content=raw, headers={'Content-Type': 'application/json'}).status_code == 413)
    ok(response_json(client.get('/queues/stocks/goals'))['goals'] == [])
    ok(client.post('/queues/stocks/goals/batch', json={'goals': [body()]}).status_code == 201)
