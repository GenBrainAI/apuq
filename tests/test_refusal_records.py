"""Persistent refusals from real HTTP/core operations; direct SQLite and CLI readers."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest
from apuq import APUQ, SQLiteStore
from apuq.errors import MissingGrant
from conftest import acc, _free_port


@contextmanager
def server(directory, fault=False):
    directory.mkdir()
    values={name:secrets.token_urlsafe(48) for name in ['owner','worker','verifier','stranger']}
    registry=directory/'tokens.json'
    registry.write_text(json.dumps({'version':1,'identities':{
        name:hashlib.sha256(token.encode()).hexdigest() for name,token in values.items()}}))
    db=directory/'queue.db'; port=_free_port();url=f'http://127.0.0.1:{port}'
    args=['-m','apuq','serve','--db',str(db),'--tokens',str(registry),'--port',str(port)]
    if fault:
        code='from apuq.store import SQLiteStore; SQLiteStore.append_refusal=lambda *a,**kw: None; from apuq.cli import main; main()'
        args=['-c',code,*args[2:]]
    with (directory/'server.log').open('w+') as log:
        p=subprocess.Popen([sys.executable,*args],stdout=log,stderr=log)
        try:
            deadline=time.monotonic()+60
            # A scheduling gap is not negative readiness evidence. Observe first;
            # the deadline bounds only a server that still has not answered healthy.
            while True:
                assert p.poll() is None
                try:
                    if httpx.get(url+'/healthz',timeout=1).status_code==200:break
                except httpx.TransportError:pass
                if time.monotonic()>=deadline:
                    raise AssertionError('server did not become ready')
                time.sleep(.05)
            yield url,db,registry,values
        finally:
            p.terminate()
            try:p.wait(10)
            except subprocess.TimeoutExpired:p.kill();p.wait(10)
            log.seek(0);output=log.read()
            assert not any(token in output for token in values.values())


def rows(db):
    with sqlite3.connect(db) as c:
        c.row_factory=sqlite3.Row
        return [dict(r) for r in c.execute('SELECT * FROM refusals ORDER BY seq')]


def snapshot(db):
    with sqlite3.connect(db) as c:
        return [c.execute('SELECT * FROM '+table).fetchall() for table in ['goals','log']]


def owner_setup(client):
    for q in ['A','B']:
        assert client.post('/queues',json={'name':q}).status_code==201
        assert client.post('/queues/'+q+'/goals',json={'goal':'work','acceptance':acc()}).status_code==201
    for who,right in [('worker','write'),('verifier','verify')]:
        assert client.post('/queues/A/grants',json={'principal':who,'right':right}).status_code==201


def test_http_core_store_reader_and_cli_refusals(tmp_path):
    with server(tmp_path/'data') as (url,db,registry,tokens):
        def client(who):return httpx.Client(base_url=url,headers={'Authorization':'Bearer '+tokens[who]},timeout=10)
        with client('owner') as owner,client('worker') as worker,client('verifier') as verifier,client('stranger') as outsider:
            owner_setup(owner)
            def refused(c,path,body,status,op):
                before=snapshot(db); previous=len(rows(db))
                r=c.post(path,json=body);assert r.status_code==status
                record_matches = snapshot(db)==before
                assert record_matches, 'structured record mismatch'
                recorded=rows(db);assert len(recorded)==previous+1
                record_matches = recorded[-1]['queue']=='A' and recorded[-1]['op']==op and recorded[-1]['code']==status
                assert record_matches, 'structured record mismatch'
                return recorded[-1]
            refused(outsider,'/queues/A/goals',{'goal':tokens['stranger'],'acceptance':acc()},403,'enqueue')
            refused(outsider,'/queues/A/claim',{},403,'claim')
            refused(outsider,'/goals/A:1/transition',{'action':'evidence','evidence':tokens['stranger']},403,'close')
            assert worker.post('/goals/A:1/claim').status_code==200
            assert worker.post('/goals/A:1/transition',json={'action':'evidence','evidence':'review'}).status_code==200
            refused(worker,'/goals/A:1/transition',{'action':'pass'},403,'verify')
            assert verifier.post('/goals/A:1/transition',json={'action':'pass'}).status_code==200
            refused(verifier,'/goals/A:1/transition',{'action':'pass'},409,'verify')
            refused(worker,'/goals/A:1/transition',{'action':'evidence','evidence':'repeat'},409,'close')
            unknown=secrets.token_urlsafe(48)
            with httpx.Client(base_url=url,headers={'Authorization':'Bearer '+unknown},timeout=10) as bad:
                for path,body,op in [('/queues/A/claim',{},'claim'),('/queues/A/goals',{'goal':unknown,'acceptance':acc()},'enqueue'),('/goals/A:1/transition',{'action':'evidence','evidence':unknown},'close'),('/goals/A:1/transition',{'action':'pass'},'verify')]:
                    r=refused(bad,path,body,401,op)
                    record_matches = r['identity']=='[unauthenticated]' and r['reason']=='unauthenticated'
                    assert record_matches, 'structured record mismatch'
            expected=rows(db)
            assert len(expected)==10
            record_matches = {r['code'] for r in expected}=={401,403,409}
            assert record_matches, 'structured record mismatch'
            assert all(set(r)=={'seq','at','identity','queue','op','code','reason'} for r in expected)
            assert not any(t in json.dumps(expected) for t in [unknown,*tokens.values()])
            record_matches = owner.get('/queues/A/refusals').json()['refusals']==expected
            assert record_matches, 'structured record mismatch'
            record_matches = owner.get('/queues/B/refusals').json()['refusals']==[]
            assert record_matches, 'structured record mismatch'
            assert outsider.get('/queues/A/refusals').status_code==403
            assert verifier.get('/queues/A/refusals').status_code==403
            record_matches = owner.get('/queues/A/refusals',params={'after':expected[0]['seq'],'limit':2}).json()['refusals']==expected[1:3]
            assert record_matches, 'structured record mismatch'
            cmd=[sys.executable,'-m','apuq','refusals','--db',str(db),'--tokens',str(registry),'--queue','A']
            c=subprocess.run(cmd,input=tokens['owner']+'\n',text=True,capture_output=True)
            record_matches = c.returncode==0 and json.loads(c.stdout)['refusals']==expected
            assert record_matches, 'structured record mismatch'
            before=snapshot(db)
            c=subprocess.run(cmd,input=tokens['stranger'],text=True,capture_output=True)
            credential_absent = c.returncode==2 and tokens['stranger'] not in c.stdout+c.stderr
            assert credential_absent, 'credential found in output or store'
            record_matches = rows(db)==expected and snapshot(db)==before
            assert record_matches, 'structured record mismatch'
        # The write-protection is in the actual SQLite schema, not just the API.
        with sqlite3.connect(db) as c:
            for sql in ['DELETE FROM refusals','UPDATE refusals SET reason="changed"']:
                with pytest.raises(sqlite3.IntegrityError,match='append-only'):c.execute(sql)


def test_removed_write_detector_and_direct_core_redaction(tmp_path):
    with server(tmp_path/'fault',fault=True) as (url,db,_,tokens):
        with httpx.Client(base_url=url,headers={'Authorization':'Bearer '+tokens['owner']}) as owner:
            owner_setup(owner)
        with httpx.Client(base_url=url,headers={'Authorization':'Bearer '+tokens['stranger']}) as stranger:
            assert stranger.post('/queues/A/claim').status_code==403
        with pytest.raises(AssertionError):
            assert len(rows(db))==1  # identical record-presence criterion must catch the removed write
    db=tmp_path/'direct.db';store=SQLiteStore(str(db));q=APUQ(store)
    q.create_queue('Q','owner')
    token=secrets.token_urlsafe(48)
    with pytest.raises(MissingGrant):q.claim_next(token,'Q')
    record_matches = rows(db)[0]['identity']=='[redacted]'
    assert record_matches, 'structured record mismatch'
    credential_absent = token not in json.dumps(rows(db))
    assert credential_absent, 'credential found in output or store'
    store.close()
