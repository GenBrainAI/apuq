"""Real MCP client/subprocess controls; synthetic file-issued credentials, no model."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from apuq import APUQ, SQLiteStore
from conftest import acc
from quiet_env import QuietEnv, quiet_start


@pytest.fixture
def local(tmp_path, request):
    db = tmp_path / 'queue.db'
    registry = tmp_path / 'hashes.json'
    token_file = tmp_path / 'caller.token'
    token = secrets.token_urlsafe(48)
    registry.write_text(json.dumps({'version': 1, 'identities': {
        'external': hashlib.sha256(token.encode()).hexdigest(),
        'owner': hashlib.sha256(secrets.token_urlsafe(48).encode()).hexdigest()}}))
    token_file.write_text(token)
    token_file.chmod(0o600)
    q = APUQ(SQLiteStore(str(db)))
    q.create_queue('allowed', 'owner', protocol=getattr(request, 'param', 'goals'))
    q.create_queue('denied', 'owner')
    q.grant('owner', 'allowed', 'external', 'write')
    q.grant('owner', 'allowed', 'reviewer', 'verify')
    q.add_goal('owner', 'denied', 'protected', acceptance=acc())
    yield q, db, registry, token_file, token
    q.store.close()


@asynccontextmanager
async def client(local, fault=False):
    _, db, registry, token_file, _ = local
    args = ['-m', 'apuq', 'mcp', '--db', str(db), '--tokens', str(registry), '--token-file', str(token_file)]
    if fault:
        # Detector control in a disposable process only: remove the list access check.
        code = ('import sys; from apuq.mcp_server import LocalTools, run; '
                'LocalTools.require=staticmethod(lambda *a, **k: None); '
                'sys.exit(run(*sys.argv[1:]))')
        args = ['-c', code, str(db), str(registry), str(token_file)]
    with (db.parent / ('fault-stderr' if fault else 'stderr')).open('w+') as errors:
        async with AsyncExitStack() as stack:
            # Only the spawn is quiet: a failure in the session body keeps its own report.
            with quiet_start():
                reader, writer = await stack.enter_async_context(stdio_client(StdioServerParameters(
                    command=sys.executable, args=args,
                    env=QuietEnv({**os.environ, 'PYTHONPATH': str(Path.cwd())})), errlog=errors))
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                yield session
        errors.seek(0)
        credential_absent = local[-1] not in errors.read()
        assert credential_absent, 'credential found in output or store'


def body(result, error=False):
    assert result.isError is error
    assert result.structuredContent is not None
    record_matches = json.loads(result.content[0].text) == result.structuredContent
    assert record_matches, 'structured record mismatch'
    return result.structuredContent


def test_stdio_cycle_persists_and_independent_verifier_closes(local):
    q, db, registry, credential, token = local
    async def scenario():
        async with client(local) as c:
            listing = await c.list_tools()
            assert {t.name for t in listing.tools} == {'list', 'claim', 'heartbeat', 'complete', 'send', 'enqueue', 'close',
            'release', 'input', 'create_conversation', 'conversation', 'commit', 'receipt'}
            for t in listing.tools:
                assert t.inputSchema['additionalProperties'] is False
                assert 'token' not in t.inputSchema['properties'] and 'actor' not in t.inputSchema['properties']
            created = body(await c.call_tool('send', {'queue': 'allowed', 'goal': 'first',
                'acceptance': acc(), 'verifier': 'reviewer', 'brief': 'full instructions'}))['goal']
            ref = created['ref']
            assert created['state'] == 'todo'
            claimed = body(await c.call_tool('claim', {'queue': 'allowed'}))['goal']
            assert claimed['ref'] == ref and claimed['worker'] == 'external'
            assert claimed['brief'] == 'full instructions'
            heartbeat = body(await c.call_tool('heartbeat', {'ref': ref}))['goal']
            assert heartbeat['lease_expires'] >= claimed['lease_expires']
            child = body(await c.call_tool('send', {'queue': 'allowed', 'goal': 'continuation',
                'acceptance': acc(), 'from_ref': ref}))['goal']
            assert child['origin'] == ref
            completed = body(await c.call_tool('complete', {'ref': ref, 'evidence': {'sha': 'fixture'}}))['goal']
            assert completed['state'] == 'testing'
            assert q.get(ref).evidence == {'sha': 'fixture'}
            assert q.pass_('reviewer', ref).state == 'done'
            assert {g['ref'] for g in body(await c.call_tool('list', {'queue': 'allowed'}))['goals']} == {ref, child['ref']}
        async with client(local) as c:
            persisted = body(await c.call_tool('list', {'queue': 'allowed', 'state': 'done'}))['goals']
            assert len(persisted) == 1 and persisted[0]['evidence'] == {'sha': 'fixture'}
        # Only the caller-owned credential file holds the token; never the owner registry/DB/logs.
        for path in db.parent.iterdir():
            if path.is_file() and path != credential:
                credential_absent = token.encode() not in path.read_bytes()
                assert credential_absent, 'credential found in output or store'
    asyncio.run(scenario())


def test_refusals_revoke_and_unknown_arguments_change_nothing(local):
    q, _, registry, credential, token = local
    def snapshot():
        return {name: ([g.__dict__ for g in q.goals(name)], q.log(queue=name)) for name in ('allowed', 'denied')}
    async def scenario():
        async with client(local) as c:
            before = snapshot()
            calls = [('list', {'queue': 'denied'}), ('claim', {'queue': 'denied'}),
                     ('heartbeat', {'ref': 'denied:1'}), ('complete', {'ref': 'denied:1', 'evidence': 'x'}),
                     ('send', {'queue': 'denied', 'goal': 'no', 'acceptance': acc()}),
                     ('send', {'queue': 'allowed', 'from_ref': 'denied:1', 'goal': 'no', 'acceptance': acc()})]
            for name, args in calls:
                denied = body(await c.call_tool(name, args), True)
                assert denied['status'] == 403 and denied['missing_grant']['queue'] == 'denied'
                assert denied['missing_grant']['principal'] == 'external'
                assert snapshot() == before
            bad = body(await c.call_tool('claim', {'queue': 'allowed', 'actor': token}), True)
            credential_absent = bad['status'] == 422 and token not in json.dumps(bad)
            assert credential_absent, 'credential found in output or store'
            assert body(await c.call_tool('no-such-tool', {}), True)['status'] == 404
            assert snapshot() == before
            q.grant('owner', 'allowed', 'external', 'verify')
            q.revoke('owner', 'allowed', 'external', 'write')
            before = snapshot()
            assert body(await c.call_tool('list', {'queue': 'allowed'}))['goals'] == []
            assert body(await c.call_tool('claim', {'queue': 'allowed'}), True)['status'] == 403
            assert snapshot() == before
            q.grant('owner', 'allowed', 'external', 'write')
            assert body(await c.call_tool('list', {'queue': 'allowed'}))['goals'] == []
            document = json.loads(registry.read_text())
            del document['identities']['external']
            registry.write_text(json.dumps(document))
            before = snapshot()
            assert body(await c.call_tool('send', {'queue': 'allowed', 'goal': 'no', 'acceptance': acc()}), True)['status'] == 401
            assert snapshot() == before
            registry.write_text('{invalid')
            assert body(await c.call_tool('claim', {'queue': 'allowed'}), True)['status'] == 401
            credential.unlink()
            assert body(await c.call_tool('list', {'queue': 'allowed'}), True)['status'] == 401
            assert snapshot() == before
    asyncio.run(scenario())


def test_grant_detector_fails_when_guard_removed(local):
    async def scenario():
        async with client(local, fault=True) as c:
            leaked = await c.call_tool('list', {'queue': 'denied'})
            with pytest.raises(AssertionError):
                body(leaked, True)  # The normal refusal assertion must reject this faulty server.
            assert body(leaked)['goals'][0]['goal'] == 'protected'
    asyncio.run(scenario())


def test_unissued_token_refuses_before_stdio_and_store_creation(local):
    _, db, registry, credential, _ = local
    unknown = secrets.token_urlsafe(48)
    credential.write_text(unknown)
    absent = db.parent / 'must-not-exist.db'
    proc = subprocess.run([sys.executable, '-m', 'apuq', 'mcp', '--db', str(absent),
        '--tokens', str(registry), '--token-file', str(credential)], input='', text=True,
        capture_output=True, timeout=60)
    assert proc.returncode == 2 and proc.stdout == '' and not absent.exists()
    assert 'credential unavailable or not issued' in proc.stderr
    credential_absent = unknown not in proc.stderr
    assert credential_absent, 'credential found in output or store'
