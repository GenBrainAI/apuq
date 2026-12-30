"""Actual HTTP/MCP subprocess transports, issuance and negative authorization controls."""
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

import httpx
import pytest
pytest.importorskip('mcp')
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from conftest import _free_port, acc
from apuq import APUQ, SQLiteStore
from apuq.cli.client import WRITE_TIMEOUT


@contextmanager
def served(directory, fault=False):
    directory.mkdir(exist_ok=True)
    owner = secrets.token_urlsafe(48)
    registry = directory/'tokens.json'
    registry.write_text(json.dumps({'version':1, 'identities':{'owner':hashlib.sha256(owner.encode()).hexdigest()}}))
    port = _free_port()
    argv = ['-m','apuq','serve','--db',str(directory/'queue.db'),'--tokens',str(registry),'--port',str(port),'--mcp']
    if fault:
        # One removed core authorization guard; the SAME second-queue assertion must fail.
        code = 'from apuq.core import APUQ; APUQ.require_access=lambda *a,**k: None; from apuq.cli import main; main()'
        if fault == 'refusals':
            code = 'from apuq.store import SQLiteStore; SQLiteStore.append_refusal=lambda *a,**k: None; from apuq.cli import main; main()'
        if fault == 'worker-2-commit':
            code = ('from apuq.core import APUQ; from apuq.errors import Conflict; '
                    'real_commit = APUQ.commit_execution\n'
                    'def commit(self, actor, *args, **kwargs):\n'
                    '    if actor == "core-2": raise Conflict("worker-2 commit disabled")\n'
                    '    return real_commit(self, actor, *args, **kwargs)\n'
                    'APUQ.commit_execution = commit\n'
                    'from apuq.cli import main; main()')
        if fault == 'drop-compaction':
            code = ('from apuq.core import APUQ; real_commit = APUQ.commit_execution\n'
                    'def commit(self, actor, *args, **kwargs):\n'
                    '    kwargs.pop("compaction", None)\n'
                    '    return real_commit(self, actor, *args, **kwargs)\n'
                    'APUQ.commit_execution = commit\n'
                    'from apuq.cli import main; main()')
        argv = ['-c',code,*argv[2:]]
    with (directory/'server.log').open('w+') as log:
        process = subprocess.Popen([sys.executable,*argv],stdout=log,stderr=log)
        url=f'http://127.0.0.1:{port}'
        try:
            deadline=time.monotonic()+60
            # Observe readiness before classifying a scheduling gap as failure.
            # The watchdog bounds only a server that still has no healthy response.
            while True:
                assert process.poll() is None, 'server exited before readiness'
                try:
                    if httpx.get(url+'/healthz',timeout=1).status_code==200:break
                except httpx.TransportError:pass
                if time.monotonic()>=deadline:
                    raise AssertionError('server readiness timeout')
                time.sleep(.05)
            yield url,owner,directory
        finally:
            process.terminate()
            try:process.wait(10)
            except subprocess.TimeoutExpired:process.kill();process.wait(10)
            log.seek(0)
            credential_absent = owner not in log.read()
            assert credential_absent, 'credential found in output or store'


@contextmanager
def setup(url,owner):
    c=httpx.Client(base_url=url,headers={'Authorization':'Bearer '+owner},timeout=WRITE_TIMEOUT)
    for queue in ['A','B']:
        assert c.post('/queues',json={'name':queue}).status_code==201
        assert c.post('/queues/'+queue+'/goals',json={'goal':'protected '+queue,'acceptance':acc()}).status_code==201
    try:
        yield c
    finally:
        c.close()


def issue(c,identity='ext-1',rights=None):
    response=c.post('/queues/A/credentials',json={'identity':identity,'rights':rights or ['write']})
    assert response.status_code==201
    return response.json()


async def mcp_run(url,token,scenario):
    async with httpx.AsyncClient(headers={'Authorization':'Bearer '+token},timeout=20) as http:
        async with streamable_http_client(url+'/mcp/',http_client=http) as (reader,writer,_):
            async with ClientSession(reader,writer) as session:
                await session.initialize()
                return await scenario(session)


def body(result):
    assert result.structuredContent is not None
    return result.structuredContent


async def second_queue_refuses(session):
    response=await session.call_tool('list',{'queue':'B'})
    assert response.isError and body(response)['status']==403, 'second queue exposed'
    assert body(response)['missing_grant']['queue']=='B'


def test_served_mcp_cycle_credentials_revocation_and_no_plaintext(tmp_path):
    with served(tmp_path/'data') as (url,owner,data), setup(url,owner) as admin:
        issued=issue(admin);token=issued['token']
        async def scenario(session):
            assert {'list','claim','enqueue','close'} <= {t.name for t in (await session.list_tools()).tools}
            await second_queue_refuses(session)
            for name,args in [('claim',{'queue':'B'}),('enqueue',{'queue':'B','goal':'denied','acceptance':acc()}),('close',{'ref':'B:1','evidence':{'check':'denied'}})]:
                r=await session.call_tool(name,args)
                assert r.isError and body(r)['status']==403
                assert body(r)['missing_grant']['queue']=='B'
            r=await session.call_tool('enqueue',{'queue':'A','goal':'outside goal','acceptance':acc()})
            assert not r.isError and body(r)['goal']['state']=='todo'
            r=await session.call_tool('claim',{'queue':'A'})
            assert not r.isError
            ref=body(r)['goal']['ref']
            r=await session.call_tool('close',{'ref':ref,'evidence':{'check':'review me'}})
            assert not r.isError and body(r)['goal']['state']=='testing'
            with httpx.Client(base_url=url,headers={'Authorization':'Bearer '+token}) as c:
                assert c.get('/goals/'+ref).json()==body(r)['goal']
                assert c.get('/queues/B/goals').status_code==403
                assert c.post('/goals/'+ref+'/transition',json={'action':'pass'}).status_code==403
            return ref
        ref=asyncio.run(mcp_run(url,token,scenario))
        q=APUQ(SQLiteStore(str(data/'queue.db')))
        assert q.get(ref).state=='testing' and q.count('B')==1
        q.store.close()
        listed=admin.get('/queues/A/credentials').json()['credentials']
        assert len(listed)==1 and 'token' not in listed[0] and 'digest' not in listed[0]
        async def revoked_session(session):
            assert admin.delete('/queues/A/credentials/'+issued['id']).status_code==200
            await session.call_tool('list', {'queue':'A'})
        # A session established before revoke must not retain its authority.
        with pytest.raises(Exception):
            asyncio.run(mcp_run(url,token,revoked_session))
        for value in [token,secrets.token_urlsafe(48)]:
            with httpx.Client(headers={'Authorization':'Bearer '+value}) as c:
                assert c.post(url+'/mcp/',json={'jsonrpc':'2.0','id':1,'method':'initialize','params':{}}).status_code==401
                assert c.get(url+'/whoami').status_code==401
        for path in data.rglob('*'):
            if path.is_file():credential_absent = token.encode() not in path.read_bytes(); assert credential_absent, 'credential found in output or store'


def test_exact_scope_owner_controls_and_live_grant_revoke(tmp_path):
    with served(tmp_path/'data') as (url,owner,data), setup(url,owner) as admin:
        readonly=issue(admin,'reader',['view'])
        runner=issue(admin,'runner',['run'])
        # Even normal grants on B cannot widen an A-issued credential ceiling.
        assert admin.post('/queues/B/grants',json={'principal':'reader','right':'write'}).status_code==201
        for record in [readonly,runner]:
            with httpx.Client(base_url=url,headers={'Authorization':'Bearer '+record['token']}) as c:
                assert c.get('/queues/A/goals').status_code==200
                assert c.get('/queues/B/goals').status_code==403
                assert c.post('/queues/A/goals',json={'goal':'forbidden','acceptance':acc()}).status_code==403
                assert c.post('/queues',json={'name':'escape'}).status_code==403
                assert c.post('/queues/A/credentials',json={'identity':'child','rights':['write']}).status_code==403
                assert c.get('/queues/A/credentials').status_code==403
                assert c.delete('/queues/A/credentials/'+record['id']).status_code==403
                assert c.post('/queues/A/grants',json={'principal':record['identity'],'right':'write'}).status_code==403
        with httpx.Client(base_url=url,headers={'Authorization':'Bearer '+readonly['token']}) as c:
            assert c.post('/queues/A/claim').status_code==403
        with httpx.Client(base_url=url,headers={'Authorization':'Bearer '+runner['token']}) as c:
            claimed=c.post('/queues/A/claim');assert claimed.status_code==200
            ref=claimed.json()['goal']['ref']
            assert admin.delete('/queues/A/grants/runner/run').status_code==200
            assert c.post('/goals/'+ref+'/transition',json={'action':'evidence','evidence':'stale grant'}).status_code==403
        assert admin.post('/queues/A/credentials',json={'identity':'owner','rights':['write']}).status_code==422
        assert admin.post('/queues/A/credentials',json={'identity':'bad','rights':['verify']}).status_code==422


def test_second_queue_detector_fails_if_shared_guard_removed(tmp_path):
    with served(tmp_path/'fault',fault=True) as (url,owner,_), setup(url,owner) as admin:
        credential=issue(admin)
        async def detect(session):
            with pytest.raises(AssertionError,match='second queue exposed'):
                await second_queue_refuses(session)
        asyncio.run(mcp_run(url,credential['token'],detect))
