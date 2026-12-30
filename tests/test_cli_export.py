"""T7: lossless formats, explicit omissions and protocol-specific answers."""
import csv,io,json
import pytest
from apuq.cli import goal
from conftest import acc
from test_cli_result import api, result_env, run, headers, hidden_goal, answered, add, released

def rows(text): return list(csv.DictReader(io.StringIO(text)))

def test_state_filter_answered_done_all(result_env,capsys):
    q,c,tokens,_,_=result_env
    a=answered(q); b=answered(q)
    assert c.post('/goals/'+b.ref+'/transition',headers=headers(tokens),json={'action':'override','reason':'accepted'}).status_code==200
    assert run('goal','export','stocks')==0
    assert [x['state'] for x in rows(capsys.readouterr().out)]==['testing','done']
    assert run('goal','export','stocks','--state','done')==1
    out=capsys.readouterr(); assert [x['ref'] for x in rows(out.out)]==[b.ref] and a.ref in out.err
    add(q)
    assert run('goal','export','stocks','--state','all')==0
    out=capsys.readouterr(); assert len(rows(out.out))==3 and not out.err

def test_thirty_two_limit_exit_6(result_env,capsys):
    q=result_env[0]
    for _ in range(28): answered(q)
    released(q); released(q)
    assert run('goal','export','stocks')==6
    out=capsys.readouterr(); assert len(rows(out.out))==28
    assert 'stocks:29 todo limit retry_after=' in out.err and 'stocks:30 todo limit retry_after=' in out.err

def test_mid_run_running_exit_1(result_env,capsys):
    q=result_env[0]; g=add(q); q.claim('w/1',g.ref)
    assert run('goal','export','stocks')==1
    out=capsys.readouterr(); assert rows(out.out)==[] and 'stocks:1 running' in out.err

def test_viewless_exit_4(result_env,capsys):
    assert run('goal','export','stocks','--identity','viewer')==4
    out=capsys.readouterr(); assert not out.out and 'view' in out.err

def test_conversation_view_only_exit_4(result_env,capsys):
    hidden_goal(result_env[0])
    assert run('goal','export','notes','--identity','viewer')==4
    out=capsys.readouterr(); assert not out.out and 'write or verify' in out.err
    assert result_env[4]==['/queues/notes']

def test_hidden_count_is_not_short_success(result_env,capsys):
    hidden_goal(result_env[0])
    assert run('goal','export','notes','--identity','writer')==4
    out=capsys.readouterr(); assert not out.out and '1 goals on notes read other queues' in out.err

def seeded(q):
    expected=[]
    for i in range(5):
        source={'ticker':str(i),'name':'comma, quote" and\n雪'}
        g=q.add_goal('owner','stocks','answer',acceptance=acc(),source=source)
        q.claim('w/1',g.ref); q.evidence('w/1',g.ref,{'answer':'text, "quoted"\nnext'})
        expected.append({'ref':g.ref,'state':'testing',**source,'answer':'text, "quoted"\nnext'})
    return expected

def test_round_trip_csv(result_env,capsys,tmp_path):
    q=result_env[0]; path=tmp_path/'t.csv'; checks=tmp_path/'checks.json'
    checks.write_text(json.dumps(acc()))
    with path.open('w',newline='') as f:
        w=csv.writer(f); w.writerow(['ticker','name'])
        for i in range(5): w.writerow([str(i),'comma, quote" and\n雪'])
    assert run('goal','add','stocks','--from',str(path),'--template','Summarize {ticker} ({name})','--acceptance',str(checks),'-q')==0
    capsys.readouterr()
    expected=[]
    for g in q.goals('stocks'):
        q.claim('w/1',g.ref); q.evidence('w/1',g.ref,{'answer':'text, "quoted"\nnext'})
        expected.append({'ref':g.ref,'state':'testing',**g.source,'answer':'text, "quoted"\nnext'})
    assert run('goal','export','stocks')==0
    out=capsys.readouterr(); assert rows(out.out)==expected and not out.err
    assert next(csv.reader(io.StringIO(out.out)))==['ref','state','ticker','name','answer']

def test_jsonl_and_md(result_env,capsys):
    expected=seeded(result_env[0])
    assert run('goal','export','stocks','--format','jsonl')==0
    assert [json.loads(x) for x in capsys.readouterr().out.splitlines()]==expected
    assert run('goal','export','stocks','--format','md')==0
    out=capsys.readouterr().out
    assert out.count('## stocks:')==5 and 'ticker' in out and 'text, "quoted"' in out

def test_conversation_no_commit_excluded(result_env,monkeypatch,capsys):
    q=result_env[0]; hidden_goal(q)
    second=q.add_goal('owner','notes','next answer',acceptance=acc(),conversation='notes:c')
    second=q.claim('w/1',second.ref)
    q.commit_execution('w/1',second.ref,commit_id='second',claim_generation=second.claim_generation,
                       expected_revision=1,response='good second')
    original=goal.client.call_owner
    def read(directory,path,**kw):
        body=original(directory,path,**kw)
        if path=='/queues/notes/goals?view=full': body['goals'][0]['evidence']={'answer':'wrong fallback'}
        if path=='/goals/notes%3A1': body['evidence']={'answer':'wrong fallback'}
        return body
    monkeypatch.setattr(goal.client,'call_owner',read)
    assert run('goal','result','notes:1')==1
    out=capsys.readouterr(); assert not out.out and 'goal notes:1 has no conversation commit' in out.err
    assert run('goal','export','notes')==1
    out=capsys.readouterr(); assert [r['answer'] for r in rows(out.out)]==['good second'] and 'notes:1 no conversation commit' in out.err
    assert 'wrong fallback' not in out.out

def test_source_union_and_missing_values(result_env,capsys):
    q=result_env[0]
    for source in ({'b':'B','a':'A'}, {'c':'C'},None):
        g=q.add_goal('owner','stocks','answer',acceptance=acc(),source=source)
        q.claim('w/1',g.ref); q.evidence('w/1',g.ref,{'answer':'ok'})
    assert run('goal','export','stocks')==0
    out=capsys.readouterr().out
    assert next(csv.reader(io.StringIO(out)))==['ref','state','b','a','c','answer']
    assert rows(out)[1]['b']=='' and rows(out)[2]['c']==''

def test_empty_export_is_header_only(result_env,capsys):
    assert run('goal','export','stocks')==0
    # security-check BLOCKING-1: CSV quotes every cell (deliberate change of this raw-text assert).
    assert capsys.readouterr().out=='"ref","state","answer"\n'

@pytest.mark.parametrize('field',['ref','state','answer'])
def test_source_collision_is_explicit_not_silent_overwrite(result_env,capsys,field):
    q=result_env[0]
    g=q.add_goal('owner','stocks','answer',acceptance=acc(),source={field:'source value'})
    q.claim('w/1',g.ref); q.evidence('w/1',g.ref,{'answer':'real answer'})
    assert run('goal','export','stocks')==2
    out=capsys.readouterr(); assert not out.out and 'source columns' in out.err

def test_missing_hidden_is_not_empty_export(result_env,monkeypatch,capsys):
    original=goal.client.call_owner
    monkeypatch.setattr(goal.client,'call_owner',lambda directory,path,**kw:
        {'queue':'stocks','goals':[]} if path.endswith('?view=full') else original(directory,path,**kw))
    assert run('goal','export','stocks')==7
    assert not capsys.readouterr().out

def test_latest_unblock_supersedes_limit(result_env,capsys):
    q,_,_,clock,_=result_env
    g=released(q); q.claim('w/1',g.ref); q.block('w/1',g.ref,'credential')
    clock.advance(q.lease_seconds+1); q.unblock('owner',g.ref)
    assert run('goal','export','stocks')==1
    out=capsys.readouterr(); assert 'unblocked' in out.err and 'retry_after' not in out.err

def test_conversation_export_reads_commit(result_env,capsys):
    hidden_goal(result_env[0])
    assert run('goal','export','notes')==0
    assert rows(capsys.readouterr().out)[0]['answer']=='private'
