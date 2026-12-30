"""Q-T6: the summary is an authorized, counted projection of the full view."""
import hashlib

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, FakeClock, SQLiteStore
from apuq.http import create_app
from conftest import acc


@pytest.fixture
def api(tmp_path):
    clock = FakeClock()
    db = str(tmp_path / 'watch.db')
    q = APUQ(SQLiteStore(db), clock=clock)
    q.create_queue('stocks', 'owner', apu_type='w')
    tokens = {i: hashlib.sha256(i.encode()).hexdigest() * 2 for i in ('owner', 'writer', 'viewer')}
    app = create_app(db, {hashlib.sha256(t.encode()).hexdigest(): i for i, t in tokens.items()}, clock=clock)
    with TestClient(app) as c:
        yield q, c, tokens, clock
    q.store.close()


def headers(tokens, who='owner'):
    return {'Authorization': 'Bearer ' + tokens[who]}


def hidden_goal(q):
    q.create_queue('notes', 'owner', apu_type='w', protocol='conversation')
    q.create_queue('other', 'owner', protocol='conversation')
    q.create_conversation('owner', 'notes', id='c', objective='finish', instructions='')
    g = q.add_goal('owner', 'notes', 'hidden answer', acceptance=acc(), conversation='notes:c')
    q.grant('owner', 'notes', 'w/1', 'write')
    g = q.claim('w/1', g.ref)
    q.grant('owner', 'other', 'w/1', 'write')
    q.commit_execution('w/1', g.ref, commit_id='first', claim_generation=g.claim_generation,
                       expected_revision=0, response='private',
                       followups=[{'queue': 'other', 'goal': 'next', 'acceptance': acc()}])
    q.grant('owner', 'notes', 'writer', 'write')
    q.grant('owner', 'notes', 'writer', 'view')
    q.grant('owner', 'notes', 'viewer', 'view')
    return g


def test_summary_exact_fields_and_hidden_on_full(api):
    q, c, tokens, _ = api
    g = q.add_goal('owner', 'stocks', 'not summary text', acceptance=acc())
    for view in ('summary', 'full'):
        r = c.get('/queues/stocks/goals?view=' + view, headers=headers(tokens))
        assert r.status_code == 200
        body = r.json()
        assert body['hidden'] == 0 and len(body['goals']) == 1
        if view == 'summary':
            assert body['goals'] == [dict(ref=g.ref, state='todo', worker=None,
                                          version=g.version, claim_generation=0)]
        else:
            assert body['goals'][0]['goal'] == 'not summary text'
    assert c.get('/queues/stocks/goals', headers=headers(tokens)).json()['hidden'] == 0
    assert c.get('/queues/stocks/goals?view=garbage', headers=headers(tokens)).status_code == 422
    assert c.get('/queues/stocks/goals?view=summary', headers=headers(tokens, 'viewer')).status_code == 403


@pytest.mark.parametrize('view', ['summary', 'full'])
def test_hidden_count_preserves_cross_queue_read_boundary(api, view):
    q, c, tokens, _ = api
    hidden_goal(q)
    r = c.get('/queues/notes/goals?view=' + view, headers=headers(tokens, 'writer'))
    assert r.status_code == 200
    assert r.json() == {'queue': 'notes', 'goals': [], 'hidden': 1}
    q.grant('owner', 'other', 'writer', 'write')
    body = c.get('/queues/notes/goals?view=' + view, headers=headers(tokens, 'writer')).json()
    assert body['hidden'] == 0 and len(body['goals']) == 1


def test_summary_tracks_real_transition_version_and_state_filter(api):
    q, c, tokens, _ = api
    g = q.add_goal('owner', 'stocks', 'answer', acceptance=acc())
    g = q.claim('w/1', g.ref)
    row = c.get('/queues/stocks/goals?view=summary&state=in_progress', headers=headers(tokens)).json()['goals'][0]
    assert row == dict(ref=g.ref, state='in_progress', worker='w/1', version=g.version, claim_generation=1)
    assert c.get('/queues/stocks/goals?view=summary&state=done', headers=headers(tokens)).json()['goals'] == []


def test_core_summary_uses_same_boundary_and_missing_queue_is_not_empty(api):
    from apuq.errors import MissingGrant
    q, _, _, _ = api
    hidden_goal(q)
    assert q.list_goals('writer', 'notes', view='summary') == {'queue': 'notes', 'goals': [], 'hidden': 1}
    with pytest.raises(MissingGrant):
        q.list_goals('viewer', 'missing', view='summary')
