"""G101 T2a G01-G03: migration, protocol creation and enqueue boundaries."""
import concurrent.futures
import hashlib
from quiet_credentials import Credentials, Secret, response_json
import secrets
import sqlite3

import pytest
from fastapi.testclient import TestClient

from apuq import SQLiteStore
from apuq.http import create_app
from conftest import acc

# SQL dump produced by the real APUQ 1.1.0 code at 26f74fec using its public
# create_queue/create_conversation/add_goal APIs and FakeClock. Kept inline so
# migration tests need neither Git history nor an installed old distribution.
LEGACY_SQL = r'''
BEGIN TRANSACTION;
CREATE TABLE credentials (
    id TEXT PRIMARY KEY, queue TEXT NOT NULL, issuer TEXT NOT NULL, identity TEXT NOT NULL,
    rights TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE goals (
    queue TEXT NOT NULL REFERENCES queues(name), id INTEGER NOT NULL,
    goal TEXT NOT NULL, owner TEXT NOT NULL, state TEXT NOT NULL, acceptance TEXT NOT NULL,
    size TEXT NOT NULL, priority INTEGER NOT NULL, guard TEXT NOT NULL,
    brief TEXT NOT NULL, constraints TEXT NOT NULL,
    assignee TEXT, assignee_auto INTEGER NOT NULL, verifier TEXT, origin TEXT,
    worker TEXT, lease_expires REAL, evidence TEXT, result TEXT,
    tokens_used INTEGER NOT NULL, half_budget_logged INTEGER NOT NULL, over_budget INTEGER NOT NULL,
    created_at TEXT NOT NULL, version INTEGER NOT NULL,
    claim_generation INTEGER NOT NULL DEFAULT 0, conversation TEXT, context_revision INTEGER, instructions TEXT NOT NULL DEFAULT '', context_refs TEXT NOT NULL DEFAULT '[]', continuation_depth INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (queue, id)
);
INSERT INTO "goals" VALUES('g',1,'plain goal','owner','todo','[{"check": "positive", "known_negative": false}, {"check": "negative", "known_negative": true}]','M',3,'[]','','',NULL,0,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'2026-10-20T12:00:00.000000+00:00',1,0,NULL,NULL,'','[]',0);
INSERT INTO "goals" VALUES('c',1,'conversation goal','owner','todo','[{"check": "positive", "known_negative": false}, {"check": "negative", "known_negative": true}]','M',3,'[]','','',NULL,0,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'2026-10-20T12:00:00.000000+00:00',1,0,'c:history',0,'','[]',0);
INSERT INTO "goals" VALUES('m',1,'plain goal','owner','todo','[{"check": "positive", "known_negative": false}, {"check": "negative", "known_negative": true}]','M',3,'[]','','',NULL,0,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'2026-10-20T12:00:00.000000+00:00',1,0,NULL,NULL,'','[]',0);
INSERT INTO "goals" VALUES('m',2,'conversation goal','owner','todo','[{"check": "positive", "known_negative": false}, {"check": "negative", "known_negative": true}]','M',3,'[]','','',NULL,0,NULL,NULL,NULL,NULL,NULL,NULL,0,0,0,'2026-10-20T12:00:00.000000+00:00',1,0,'m:history',0,'','[]',0);
CREATE TABLE grants (
    queue TEXT NOT NULL REFERENCES queues(name), principal TEXT NOT NULL, "right" TEXT NOT NULL,
    PRIMARY KEY (queue, principal, "right")
);
CREATE TABLE log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, queue TEXT NOT NULL,
    goal_id INTEGER, actor TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL
);
INSERT INTO "log" VALUES(1,'2026-10-20T12:00:00.000000+00:00','g',NULL,'owner','queue_created','{"apu_type": null, "domain": "", "owner": "owner", "wip": 3}');
INSERT INTO "log" VALUES(2,'2026-10-20T12:00:00.000000+00:00','g',NULL,'owner','conversation_created','{"conversation": "g:history"}');
INSERT INTO "log" VALUES(3,'2026-10-20T12:00:00.000000+00:00','g',1,'owner','created','{"goal": "plain goal", "state": "todo"}');
INSERT INTO "log" VALUES(4,'2026-10-20T12:00:00.000000+00:00','c',NULL,'owner','queue_created','{"apu_type": null, "domain": "", "owner": "owner", "wip": 3}');
INSERT INTO "log" VALUES(5,'2026-10-20T12:00:00.000000+00:00','c',NULL,'owner','conversation_created','{"conversation": "c:history"}');
INSERT INTO "log" VALUES(6,'2026-10-20T12:00:00.000000+00:00','c',1,'owner','created','{"goal": "conversation goal", "state": "todo"}');
INSERT INTO "log" VALUES(7,'2026-10-20T12:00:00.000000+00:00','m',NULL,'owner','queue_created','{"apu_type": null, "domain": "", "owner": "owner", "wip": 3}');
INSERT INTO "log" VALUES(8,'2026-10-20T12:00:00.000000+00:00','m',NULL,'owner','conversation_created','{"conversation": "m:history"}');
INSERT INTO "log" VALUES(9,'2026-10-20T12:00:00.000000+00:00','m',1,'owner','created','{"goal": "plain goal", "state": "todo"}');
INSERT INTO "log" VALUES(10,'2026-10-20T12:00:00.000000+00:00','m',2,'owner','created','{"goal": "conversation goal", "state": "todo"}');
INSERT INTO "log" VALUES(11,'2026-10-20T12:00:00.000000+00:00','e',NULL,'owner','queue_created','{"apu_type": null, "domain": "", "owner": "owner", "wip": 3}');
CREATE TABLE queues (
    name TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
    apu_type TEXT, wip INTEGER NOT NULL
);
INSERT INTO "queues" VALUES('g','owner','',NULL,3);
INSERT INTO "queues" VALUES('c','owner','',NULL,3);
INSERT INTO "queues" VALUES('m','owner','',NULL,3);
INSERT INTO "queues" VALUES('e','owner','',NULL,3);
CREATE TABLE records (
    kind TEXT NOT NULL, key TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (kind, key)
);
INSERT INTO "records" VALUES('conversation','g:history','{"context": {}, "context_budget_chars": 64000, "id": "history", "instructions": "instructions", "max_depth": 32, "max_followups": 16, "objective": "objective", "queue": "g", "ref": "g:history", "required_markers": [], "revision": 0}');
INSERT INTO "records" VALUES('revision','g:history:0','{"commit_id": null, "messages": [], "revision": 0, "summary": null}');
INSERT INTO "records" VALUES('conversation','c:history','{"context": {}, "context_budget_chars": 64000, "id": "history", "instructions": "instructions", "max_depth": 32, "max_followups": 16, "objective": "objective", "queue": "c", "ref": "c:history", "required_markers": [], "revision": 0}');
INSERT INTO "records" VALUES('revision','c:history:0','{"commit_id": null, "messages": [], "revision": 0, "summary": null}');
INSERT INTO "records" VALUES('conversation_goal','c:history:c:1','{"ref": "c:1"}');
INSERT INTO "records" VALUES('conversation','m:history','{"context": {}, "context_budget_chars": 64000, "id": "history", "instructions": "instructions", "max_depth": 32, "max_followups": 16, "objective": "objective", "queue": "m", "ref": "m:history", "required_markers": [], "revision": 0}');
INSERT INTO "records" VALUES('revision','m:history:0','{"commit_id": null, "messages": [], "revision": 0, "summary": null}');
INSERT INTO "records" VALUES('conversation_goal','m:history:m:2','{"ref": "m:2"}');
CREATE TABLE refusals (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, identity TEXT NOT NULL,
    queue TEXT, op TEXT NOT NULL, code INTEGER NOT NULL CHECK(code IN (400,401,403,404,409,422)),
    reason TEXT NOT NULL
);
CREATE TRIGGER refusals_no_update BEFORE UPDATE ON refusals
    BEGIN SELECT RAISE(ABORT, 'refusals are append-only'); END;
CREATE TRIGGER refusals_no_delete BEFORE DELETE ON refusals
    BEGIN SELECT RAISE(ABORT, 'refusals are append-only'); END;
CREATE TRIGGER log_no_update BEFORE UPDATE ON log
    BEGIN SELECT RAISE(ABORT, 'log is append-only'); END;
CREATE TRIGGER log_no_delete BEFORE DELETE ON log
    BEGIN SELECT RAISE(ABORT, 'log is append-only'); END;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('log',11);
COMMIT;'''


@pytest.fixture(params=[None, ""], ids=["null", "empty"])
def old_store(tmp_path, request):
    path = str(tmp_path / 'legacy.db')
    with sqlite3.connect(path) as db:
        # SQLiteStore 1.1.0 uses WAL; SQL dumps omit this persistent PRAGMA.
        # Preserve that legacy mode so concurrent migration tests do not race
        # an unrelated DELETE-to-WAL bootstrap transition.
        queue_check_ok = (db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == 'wal')
        assert queue_check_ok, 'queue contract failed'
        db.executescript(LEGACY_SQL)
        db.execute("UPDATE goals SET conversation=? WHERE conversation IS NULL", (request.param,))
        queue_check_ok = ('protocol' not in {row[1] for row in db.execute('PRAGMA table_info(queues)')})
        assert queue_check_ok, 'queue contract failed'
        queue_check_ok = (db.execute('SELECT count(*) FROM goals').fetchone()[0] == 4)
        assert queue_check_ok, 'queue contract failed'
    return path


def client_for(path):
    tokens = Credentials({name: Secret(secrets.token_urlsafe(48)) for name in ('owner', 'outsider')})
    registry = {hashlib.sha256(token.encode()).hexdigest(): name for name, token in tokens.items()}
    headers = Credentials({name: Credentials({'Authorization': f'Bearer {token}'}) for name, token in tokens.items()})
    return TestClient(create_app(path, registry)), headers


def test_migration_derives_protocol_mixed(old_store):
    expected = {'g': 'goals', 'c': 'conversation', 'm': 'mixed', 'e': 'goals'}
    for _ in range(2):
        client, headers = client_for(old_store)
        with client:
            actual = {}
            for name in expected:
                result = client.get(f'/queues/{name}', headers=headers['owner'])
                queue_check_ok = (result.status_code == 200)
                assert queue_check_ok, 'queue contract failed'
                actual[name] = response_json(result).get('protocol')
            queue_check_ok = (actual == expected)
            assert queue_check_ok, 'queue contract failed'
        with sqlite3.connect(old_store) as db:
            queue_check_ok = (dict(db.execute('SELECT name, protocol FROM queues')) == expected)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (db.execute('SELECT count(*) FROM goals').fetchone()[0] == 4)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (db.execute('SELECT count(*) FROM refusals').fetchone()[0] == 0)
            assert queue_check_ok, 'queue contract failed'


def test_migration_concurrent_openers(old_store):
    def open_store(_):
        store = SQLiteStore(old_store)
        try:
            return {name: getattr(store.get_queue(name), 'protocol', None)
                    for name in ('g', 'c', 'm', 'e')}
        finally:
            store.close()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(open_store, range(8)))
    queue_check_ok = (all(result == {'g': 'goals', 'c': 'conversation', 'm': 'mixed', 'e': 'goals'}
               for result in results))
    assert queue_check_ok, 'queue contract failed'


def test_create_refuses_unknown_and_mixed(tmp_path):
    path = str(tmp_path / 'fresh.db')
    client, headers = client_for(path)
    with client:
        for name, protocol in (('q1', 'x-new'), ('q2', 'mixed')):
            result = client.post('/queues', json={'name': name, 'protocol': protocol}, headers=headers['owner'])
            queue_check_ok = (result.status_code == 422)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (protocol in response_json(result)["detail"])
            assert queue_check_ok, 'queue contract failed'
        for name, body, protocol in (('q3', {'protocol': 'conversation'}, 'conversation'),
                                      ('q4', {}, 'goals')):
            result = client.post('/queues', json={'name': name, **body}, headers=headers['owner'])
            queue_check_ok = (result.status_code == 201)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (response_json(result)['protocol'] == protocol)
            assert queue_check_ok, 'queue contract failed'
    store = SQLiteStore(path)
    try:
        queue_check_ok = (store.get_queue('q1') is None and store.get_queue('q2') is None)
        assert queue_check_ok, 'queue contract failed'
        created = [event for event in store.log() if event.event == 'queue_created']
        queue_check_ok = ({event.queue: event.detail['protocol'] for event in created} == {'q3': 'conversation', 'q4': 'goals'})
        assert queue_check_ok, 'queue contract failed'
    finally:
        store.close()


def test_add_goal_protocol_rule(old_store):
    client, headers = client_for(old_store)
    body = {'goal': 'next visible outcome', 'acceptance': acc()}
    cases = [('g', {'conversation': 'g:history'}, 'goals'),
             ('c', {}, 'conversation'), ('c', {'conversation': ''}, 'conversation'), ('m', {}, 'mixed'),
             ('m', {'conversation': 'm:history'}, 'mixed')]
    with client:
        for queue, extra, protocol in cases:
            denied = client.post(f'/queues/{queue}/goals', json={**body, **extra}, headers=headers['outsider'])
            queue_check_ok = (denied.status_code == 403)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (response_json(denied)['missing_grant']['right'] == 'write')
            assert queue_check_ok, 'queue contract failed'
            result = client.post(f'/queues/{queue}/goals', json={**body, **extra}, headers=headers['owner'])
            queue_check_ok = (result.status_code == 422)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (response_json(result)["detail"] == f"queue protocol {protocol!r} refuses this goal's conversation binding")
            assert queue_check_ok, 'queue contract failed'
        with sqlite3.connect(old_store) as db:
            queue_check_ok = (dict(db.execute('SELECT queue, count(*) FROM goals GROUP BY queue')) == {'g': 1, 'c': 1, 'm': 2})
            assert queue_check_ok, 'queue contract failed'
            # Existing audit contract excludes InvalidGoal 422s (refusals.py);
            # their field-specific errors were checked on the HTTP responses above.
            queue_check_ok = (db.execute("SELECT count(*) FROM refusals WHERE code=422").fetchone()[0] == 0)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (db.execute("SELECT count(*) FROM refusals WHERE code=403").fetchone()[0] == 5)
            assert queue_check_ok, 'queue contract failed'
        result = client.post('/queues/c/goals', json={**body, 'conversation': 'c:history'}, headers=headers['owner'])
        queue_check_ok = (result.status_code == 201)
        assert queue_check_ok, 'queue contract failed'
        queue_check_ok = (response_json(result)['conversation'] == 'c:history')
        assert queue_check_ok, 'queue contract failed'
        result = client.post('/queues/g/goals', json=body, headers=headers['owner'])
        queue_check_ok = (result.status_code == 201)
        assert queue_check_ok, 'queue contract failed'


def test_initially_blocked_proposer_cannot_learn_protocol(old_store):
    client, headers = client_for(old_store)
    with client:
        grant = client.post('/queues/c/grants', json={'principal': 'outsider', 'right': 'propose'}, headers=headers['owner'])
        queue_check_ok = (grant.status_code == 201)
        assert queue_check_ok, 'queue contract failed'
        body = {'goal': 'held proposal', 'acceptance': acc(), 'initially_blocked': True}
        for queue in ('c', 'absent'):
            response = client.post(f'/queues/{queue}/goals', json=body, headers=headers['outsider'])
            queue_check_ok = (response.status_code == 403)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (response_json(response)['missing_grant']['right'] == 'write')
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = ('protocol' not in response.text)
            assert queue_check_ok, 'queue contract failed'
        with sqlite3.connect(old_store) as db:
            queue_check_ok = (db.execute('SELECT count(*) FROM goals').fetchone()[0] == 4)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (db.execute("SELECT count(*) FROM refusals WHERE code=403").fetchone()[0] == 2)
            assert queue_check_ok, 'queue contract failed'


@pytest.mark.parametrize('target', range(5))
def test_protocol_detail_assertion_rejects_generic_error(old_store, monkeypatch, target):
    original = TestClient.post
    seen, altered = [], []
    def post(self, url, **kwargs):
        response = original(self, url, **kwargs)
        if url.endswith('/goals') and response.status_code == 422:
            seen.append(url)
            if len(seen) - 1 == target:
                body = Credentials(response_json(response))
                body['detail'] = 'invalid conversation binding'
                monkeypatch.setattr(response, 'json', lambda: body)
                altered.append(target)
        return response
    monkeypatch.setattr(TestClient, 'post', post)
    with pytest.raises(AssertionError):
        test_add_goal_protocol_rule(old_store)
    queue_check_ok = (altered == [target])
    assert queue_check_ok, 'queue contract failed'


def test_ungranted_bootstrap_metadata_does_not_disclose_queue(old_store):
    client, headers = client_for(old_store)
    with client:
        for name, protocol in [('g', 'goals'), ('c', 'conversation'), ('m', 'mixed')]:
            response = client.get(f'/queues/{name}', headers=headers['outsider'])
            queue_check_ok = (response.status_code == 403)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (response_json(response)['missing_grant']['right'] == 'view')
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = ('owner' not in response.text and 'protocol' not in response.text)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (client.get(f'/queues/{name}', headers=headers['owner']).json()['protocol'] == protocol)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (client.post(f'/queues/{name}/grants', json={'principal': 'outsider', 'right': 'view'}, headers=headers['owner']).status_code == 201)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (client.get(f'/queues/{name}', headers=headers['outsider']).json()['protocol'] == protocol)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (client.delete(f'/queues/{name}/grants/outsider/view', headers=headers['owner']).status_code == 200)
            assert queue_check_ok, 'queue contract failed'
            queue_check_ok = (client.get(f'/queues/{name}', headers=headers['outsider']).content == response.content)
            assert queue_check_ok, 'queue contract failed'
