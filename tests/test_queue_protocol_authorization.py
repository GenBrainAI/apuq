"""Authorize all referenced identities before disclosing protocol details."""
import hashlib
from quiet_credentials import Credentials, Secret, response_json
import secrets
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ
from apuq.model import ScopedIdentity
from apuq.http import create_app
from conftest import acc


@pytest.fixture
def api(tmp_path):
    path = str(tmp_path / 'protocol.db')
    tokens = Credentials({name: Secret(secrets.token_urlsafe(48)) for name in ('owner', 'writer')})
    registry = {hashlib.sha256(value.encode()).hexdigest(): name for name, value in tokens.items()}
    headers = Credentials({name: Credentials({'Authorization': 'Bearer ' + value}) for name, value in tokens.items()})
    with TestClient(create_app(path, registry)) as client:
        for name, protocol in [('g', 'goals'), ('c', 'conversation'), ('remote', 'conversation')]:
            queue_check_ok = (client.post('/queues', json={'name': name, 'protocol': protocol}, headers=headers['owner']).status_code == 201)
            assert queue_check_ok, 'queue contract failed'
        queue_check_ok = (client.post('/queues/remote/conversations', json={'id': 'history', 'objective': 'outcome', 'instructions': 'context'}, headers=headers['owner']).status_code == 201)
        assert queue_check_ok, 'queue contract failed'
        for name in ('g', 'c'):
            queue_check_ok = (client.post(f'/queues/{name}/grants', json={'principal': 'writer', 'right': 'write'}, headers=headers['owner']).status_code == 201)
            assert queue_check_ok, 'queue contract failed'
        yield client, headers, path


def test_named_owner_write_check_precedes_protocol(api):
    client, headers, path = api
    for queue in ('g', 'c'):
        for conversation in (None, 'remote:history'):
            result = client.post(f'/queues/{queue}/goals', headers=headers['owner'],
                                 json={'goal': 'outcome', 'acceptance': acc(), 'owner': 'non-writer', 'conversation': conversation})
            queue_check_ok = (result.status_code == 403)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (response_json(result)['missing_grant'] == {'right': 'write', 'queue': queue, 'principal': 'non-writer'})
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = ('protocol' not in result.text)
            assert queue_check_ok, 'queue contract failed'
    with sqlite3.connect(path) as db:
        queue_check_ok = (db.execute('SELECT count(*) FROM goals').fetchone()[0] == 0)
        assert queue_check_ok, 'queue contract failed'


def test_conversation_write_check_precedes_protocol_and_lookup(api, monkeypatch):
    client, headers, path = api
    def forbidden_lookup(*args):
        raise AssertionError('conversation lookup before authorization')
    with monkeypatch.context() as patch:
        patch.setattr(APUQ, '_conversation', forbidden_lookup)
        for queue in ('g', 'c'):
            for conversation in ('remote:history', 'remote:missing', 'absent:history'):
                result = client.post(f'/queues/{queue}/goals', headers=headers['writer'],
                                     json={'goal': 'outcome', 'acceptance': acc(), 'conversation': conversation})
                queue_check_ok = (result.status_code == 403)
                assert queue_check_ok, 'queue contract failed'
                queue_check_ok = (response_json(result)['missing_grant']['right'] == 'write')
                assert queue_check_ok, 'queue contract failed'
                queue_check_ok = (response_json(result)['missing_grant']['queue'] == conversation.split(':')[0])
                assert queue_check_ok, 'queue contract failed'
                queue_check_ok = ('protocol' not in result.text)
                assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.post('/queues/remote/grants', json={'principal': 'writer', 'right': 'write'}, headers=headers['owner']).status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    for queue, status in [('g', 422), ('c', 201)]:
        result = client.post(f'/queues/{queue}/goals', headers=headers['writer'],
                             json={'goal': 'outcome', 'acceptance': acc(), 'conversation': 'remote:history'})
        queue_check_ok = (result.status_code == status)
        assert queue_check_ok, 'queue contract failed'
    with sqlite3.connect(path) as db:
        queue_check_ok = (db.execute('SELECT count(*) FROM goals').fetchone()[0] == 1)
        assert queue_check_ok, 'queue contract failed'


def test_empty_and_null_binding_are_ordinary_and_persist_as_null(api):
    client, headers, path = api
    for binding in (None, ''):
        body = {'goal': 'ordinary outcome', 'acceptance': acc(), 'conversation': binding}
        result = client.post('/queues/g/goals', json=body, headers=headers['owner'])
        queue_check_ok = (result.status_code == 201)
        assert queue_check_ok, 'queue contract failed'
        queue_check_ok = (response_json(result)['conversation'] is None)
        assert queue_check_ok, 'queue contract failed'
        refused = client.post('/queues/c/goals', json=body, headers=headers['owner'])
        queue_check_ok = (refused.status_code == 422)
        assert queue_check_ok, 'queue contract failed'
        queue_check_ok = ("queue protocol 'conversation'" in response_json(refused)['detail'])
        assert queue_check_ok, 'queue contract failed'
    with sqlite3.connect(path) as db:
        queue_check_ok = (db.execute('SELECT conversation FROM goals').fetchall() == [(None,), (None,)])
        assert queue_check_ok, 'queue contract failed'


def test_scoped_metadata_authorization_and_response_share_snapshot(api, monkeypatch):
    client, headers, path = api
    issued = client.post('/queues/g/credentials', json={'identity': 'reader/1', 'rights': ['view']}, headers=headers['owner'])
    queue_check_ok = (issued.status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    scoped = Credentials({'Authorization': 'Bearer ' + response_json(issued)['token']})
    checked, attempting, revoked = threading.Event(), threading.Event(), threading.Event()
    errors = []
    def revoke():
        try:
            queue_check_ok = (checked.wait(5))
            assert queue_check_ok, 'queue contract failed'
            with sqlite3.connect(path, timeout=5) as db:
                attempting.set()
                db.execute("DELETE FROM grants WHERE queue='g' AND principal='reader/1'")
            revoked.set()
        except Exception as error:
            errors.append(type(error).__name__)
    original = APUQ.rights
    def rights(self, queue, actor):
        result = original(self, queue, actor)
        if isinstance(actor, ScopedIdentity) and queue == 'g' and not checked.is_set():
            checked.set()
            queue_check_ok = (attempting.wait(5))
            assert queue_check_ok, 'queue contract failed'
            # Without a transaction the second read sees this concurrent revoke.
            # A read snapshot keeps the authorization and response consistent
            # even when the WAL writer commits before response construction.
            revoked.wait(0.3)
        return result
    monkeypatch.setattr(APUQ, 'rights', rights)
    worker = threading.Thread(target=revoke)
    worker.start()
    try:
        response = client.get('/queues/g', headers=scoped)
    finally:
        checked.set()
        worker.join(6)
    queue_check_ok = (not worker.is_alive() and not errors)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (revoked.is_set())
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (response.status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (response_json(response)['my_rights'] == ['view'])
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (response_json(response)['protocol'] == 'goals')
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.get('/queues/g', headers=scoped).status_code == 403)
    assert queue_check_ok, 'queue contract failed'


def test_bootstrap_detail_is_byte_equal_before_and_after_queue_creation(api):
    client, headers, _ = api
    url = '/queues/hidden'
    missing = client.get(url, headers=headers['writer'])
    queue_check_ok = (client.post('/queues', json={'name': 'hidden'}, headers=headers['owner']).status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    existing = client.get(url, headers=headers['writer'])
    queue_check_ok = ((missing.status_code, existing.status_code) == (403, 403))
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (missing.content == existing.content)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = ('owner' not in existing.text and 'protocol' not in existing.text)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.post(url + '/grants', json={'principal': 'writer', 'right': 'view'}, headers=headers['owner']).status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    allowed = client.get(url, headers=headers['writer'])
    queue_check_ok = (allowed.status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (response_json(allowed)['owner'] == 'owner')
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (response_json(allowed)['protocol'] == 'goals')
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.delete(url + '/grants/writer/view', headers=headers['owner']).status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.get(url, headers=headers['writer']).content == missing.content)
    assert queue_check_ok, 'queue contract failed'
