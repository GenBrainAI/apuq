"""Refusal evidence read from SQLite after actual MCP transport calls."""
import asyncio
import json
import secrets
import sqlite3

import pytest
pytest.importorskip('mcp')
from test_mcp_served import served, setup, issue, mcp_run, body
from apuq import SQLiteStore


def rows(db):
    with sqlite3.connect(db) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute('SELECT * FROM refusals ORDER BY seq')]


def assert_recorded(db, expected):
    actual = [(r['op'], r['code'], r['reason']) for r in rows(db)]
    assert actual == expected, 'MCP refusal record missing or duplicated'


def exercise(url, token, db):
    expected = []
    async def scenario(session):
        for tool, arguments, code, reason in [
            ('list', {'queue': 'B'}, 403, 'missing_grant'),
            ('claim', {'queue': 'B'}, 403, 'missing_grant'),
            ('enqueue', {'queue': 'B', 'goal': 'private argument', 'acceptance': []}, 403, 'missing_grant'),
            ('close', {'ref': 'B:1', 'evidence': token}, 403, 'missing_grant'),
            ('claim', {'queue': 'A', 'unexpected': token}, 422, 'invalid_arguments'),
            ('close', {'ref': 'A:1', 'evidence': 'not claimed'}, 403, 'wrong_role'),
        ]:
            r = await session.call_tool(tool, arguments)
            assert r.isError and body(r)['status'] == code
            expected.append(('mcp.' + tool, code, reason))
        # Keep assertion outside SDK task groups for the mutation control.
    asyncio.run(mcp_run(url, token, scenario))
    assert_recorded(db, expected)


def test_mcp_refusals_transport_store_and_secrets(tmp_path):
    with served(tmp_path/'data') as (url, owner, data), setup(url, owner) as admin:
        credential = issue(admin)
        db = data/'queue.db'
        with sqlite3.connect(db) as c:
            before = [c.execute('SELECT * FROM '+t).fetchall() for t in ['goals', 'log']]
        exercise(url, credential['token'], db)
        records = rows(db)
        assert all(r['identity'] == 'ext-1' for r in records)
        assert [r['queue'] for r in records] == ['B']*4 + [None, 'A']
        with sqlite3.connect(db) as c:
            assert before == [c.execute('SELECT * FROM '+t).fetchall() for t in ['goals', 'log']]
        assert admin.delete('/queues/A/credentials/'+credential['id']).status_code == 200
        unknown = secrets.token_urlsafe(48)
        async def noop(session):
            pass
        for token in [credential['token'], unknown]:
            with pytest.raises(Exception):
                asyncio.run(mcp_run(url, token, noop))
        auth = [r for r in rows(db) if r['code'] == 401]
        assert len(auth) >= 2
        assert all((r['op'], r['identity'], r['queue'], r['reason']) ==
                   ('mcp.authenticate', '[unauthenticated]', None, 'unauthenticated') for r in auth)
        with sqlite3.connect(db) as c:
            tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            values = json.dumps({t: c.execute('SELECT * FROM "'+t+'"').fetchall() for t in tables})
        for secret in [owner, credential['token'], unknown, 'private argument']:
            credential_absent = secret not in values
            assert credential_absent, 'credential found in output or store'


def test_missing_mcp_audit_is_detected(tmp_path):
    with served(tmp_path/'fault', fault='refusals') as (url, owner, data), setup(url, owner) as admin:
        credential = issue(admin)
        with pytest.raises(AssertionError, match='MCP refusal record missing'):
            exercise(url, credential['token'], data/'queue.db')


def test_legacy_refusal_migration_preserves_rows_and_append_only(tmp_path):
    db = tmp_path/'legacy.db'
    with sqlite3.connect(db) as c:
        c.executescript('''CREATE TABLE refusals (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, identity TEXT NOT NULL,
            queue TEXT, op TEXT NOT NULL, code INTEGER NOT NULL CHECK(code IN (401,403,409)), reason TEXT NOT NULL);
            INSERT INTO refusals VALUES(7,'old','owner','A','claim',403,'missing_grant');''')
    store = SQLiteStore(str(db))
    store.append_refusal('new', 'owner', 'A', 'mcp.claim', 422, 'invalid_arguments')
    store.close()
    assert [(r['seq'],r['code']) for r in rows(db)] == [(7,403),(8,422)]
    with sqlite3.connect(db) as c:
        for statement in ['DELETE FROM refusals', "UPDATE refusals SET reason='changed'"]:
            with pytest.raises(sqlite3.IntegrityError, match='append-only'):
                c.execute(statement)
