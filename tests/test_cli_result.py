"""T7: result uses authorized real transitions and prints only the selected answer."""
import pytest
from apuq import cli
from apuq.cli import goal
from apuq.cli.out import CliError, exit_for_status
from conftest import acc
from test_goal_summary_view import api, headers, hidden_goal
from test_cli_watch import answered, add, released
from test_evidence_answer_digest import CANARY

@pytest.fixture
def result_env(api, monkeypatch):
    q, client, tokens, clock = api
    calls = []
    monkeypatch.setattr(goal, '_selected', lambda args: (None, args.identity))
    def call(directory, path, token=None, method='GET', body=None, **kw):
        calls.append(path)
        r = client.request(method, path, headers=headers(tokens, token), json=body)
        if r.status_code >= 400:
            raise CliError(exit_for_status(r.status_code), 'request refused', r.json()['detail'])
        return r.json()
    monkeypatch.setattr(goal.client, 'call_owner', call)
    return q, client, tokens, clock, calls

def run(*args):
    try:
        return cli.main(list(args))
    except SystemExit as e:
        return e.code

@pytest.mark.parametrize('state', ['testing','done','todo','in_progress','proposed','blocked','declined','cancelled','missing'])
def test_result_every_state(result_env, capsys, state):
    q, c, tokens, _, _ = result_env
    if state in ('proposed','declined'):
        q.grant('owner','stocks','proposer','propose')
        g=q.add_goal('proposer','stocks','proposed',acceptance=acc())
        if state=='declined': q.decline('owner',g.ref)
    else:
        g=add(q)
        if state in ('testing','done','in_progress','blocked'):
            q.claim('w/1',g.ref)
        if state in ('testing','done'): q.evidence('w/1',g.ref,{'answer':'answer only'})
        if state=='done':
            r=c.post('/goals/'+g.ref+'/transition',headers=headers(tokens),json={'action':'override','reason':'accepted'})
            assert r.status_code==200
        if state=='blocked': q.block('w/1',g.ref,'credential')
        if state=='cancelled': q.cancel('owner',g.ref)
    code=run('goal','result', 'stocks:99999' if state=='missing' else g.ref)
    out=capsys.readouterr()
    if state in ('testing','done'):
        assert code==0 and out.out=='answer only\n' and not out.err
    elif state=='missing': assert code==3 and not out.out
    else:
        assert code==1 and not out.out
        assert ('not answered yet' if state in ('todo','in_progress') else state) in out.err
        if state in ('todo','in_progress'): assert 'try: apuq goal watch stocks' in out.err

def test_conversation_view_only_exit_4(result_env,capsys):
    hidden_goal(result_env[0])
    assert run('goal','result','notes:1','--identity','viewer')==4
    out=capsys.readouterr()
    assert not out.out and 'write or verify' in out.err
    assert result_env[4]==['/queues/notes']

def test_conversation_answer_from_commit(result_env,capsys):
    hidden_goal(result_env[0])
    assert run('goal','result','notes:1')==0
    assert capsys.readouterr().out=='private\n'
    assert any('/commits/first' in x for x in result_env[4])

def test_result_prints_canary_logs_does_not(result_env,capsys):
    q=result_env[0]; g=add(q); q.claim('w/1',g.ref); q.evidence('w/1',g.ref,{'answer':CANARY})
    assert run('goal','result',g.ref)==0
    assert capsys.readouterr().out==CANARY+'\n'
    assert run('goal','logs',g.ref)==0
    out=capsys.readouterr().out
    assert CANARY not in out and 'sha256' in out and 'bytes' in out

@pytest.mark.parametrize('ref',['bad','stocks:0','stocks:../x'])
def test_invalid_ref_before_read(result_env,ref):
    assert run('goal','result',ref)==2
    assert result_env[4]==[]

def test_mixed_selects_answer_per_goal(result_env,capsys):
    q=result_env[0]; answered(q); hidden_goal(q)
    q.store._conn.execute("UPDATE queues SET protocol='mixed' WHERE name IN ('stocks','notes')")
    assert run('goal','result','stocks:1')==0
    assert capsys.readouterr().out=='first\nsecond\nthird\n'
    assert run('goal','result','notes:1')==0
    assert capsys.readouterr().out=='private\n'
