"""B-0732: HTTP goal lookup checks grants before revealing existence."""
import hashlib
import pytest
from fastapi.testclient import TestClient
from apuq.http import create_app
from conftest import OWNER, acc


@pytest.fixture
def http_probe(q, db):
    tokens = {OWNER: 'a' * 64, 'outsider': 'b' * 64, 'runner': 'c' * 64}
    q.grant(OWNER, 'Q', 'runner', 'run')
    q.create_conversation(OWNER, 'Q', id='c', objective='private objective', instructions='private instructions')
    plain = q.claim('runner', q.add_goal(OWNER, 'Q', 'plain', acceptance=acc()).ref)
    q.create_queue('C', OWNER, apu_type='w', protocol='conversation')
    bound = q.claim('w/1', q.add_goal(OWNER, 'C', 'private', acceptance=acc(), conversation='Q:c').ref)
    app = create_app(db, {hashlib.sha256(t.encode()).hexdigest(): p for p, t in tokens.items()}, clock=q.clock)
    with TestClient(app) as client:
        yield client, tokens, plain, bound


ROUTES = [('GET', '', None), ('GET', '/log', None), ('POST', '/claim', None),
          ('GET', '/commits/receipt', None)] + [
    ('POST', '/transition', {'action': action, **extra}) for action, extra in [
        ('heartbeat', {}), ('release', {}), ('block', {'kind': 'credential'}),
        ('usage', {'tokens': 1}), ('evidence', {'evidence': {'check': 'done'}}),
        ('pass', {}), ('fail', {}), ('cancel', {'reason': 'cancel'})]]


def test_owner_can_read_canonical_ref_without_accepting_aliases(http_probe):
    client, tokens, plain, _ = http_probe
    assert plain.ref == 'Q:1'
    headers = {'Authorization': 'Bearer ' + tokens[OWNER]}
    response = client.get('/goals/' + plain.ref, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()['id'] == plain.id
    assert response.json()['queue'] == 'Q'
    for ref in ['Q:0', 'Q:01', 'Q:１', 'Q:999999', 'bad queue:1', 'Q']:
        request_matches = client.get('/goals/' + ref, headers=headers).status_code == 404
        assert request_matches, 'authenticated request contract failed'


@pytest.mark.parametrize('method,suffix,body', ROUTES)
@pytest.mark.parametrize('bound', [False, True])
def test_http_unauthorized_existing_missing_pairs(http_probe, q, method, suffix, body, bound):
    client, tokens, plain, conversation = http_probe
    goal = conversation if bound else plain
    def request(actor, ref):
        kw = {'headers': {'Authorization': 'Bearer ' + tokens[actor]}}
        if body is not None:
            kw['json'] = body
        return client.request(method, '/goals/' + ref + suffix, **kw)
    # Verify credentials and visibility: uniform 401/403 is not a working instrument.
    control = client.get('/goals/' + goal.ref, headers={'Authorization': 'Bearer ' + tokens[OWNER]})
    assert control.status_code == 200
    before = q.get(goal.ref)
    existing, missing = request('outsider', goal.ref), request('outsider', goal.queue + ':999999')
    for ref in [goal.queue + ':not-an-id', goal.queue + ':', goal.queue + ':-1']:
        malformed = request('outsider', ref)
        assert (malformed.status_code, malformed.json()) == (existing.status_code, existing.json())
        assert request(OWNER, ref).status_code == 404
    assert (existing.status_code, existing.json()) == (missing.status_code, missing.json())
    assert existing.status_code == 403
    assert request(OWNER, goal.queue + ':999999').status_code == 404
    assert q.get(goal.ref) == before


@pytest.mark.parametrize('action,extra', [('heartbeat', {}), ('release', {}),
                                         ('block', {'kind': 'credential'}), ('usage', {'tokens': 1})])
def test_http_run_only_worker_keeps_transition_rights(http_probe, action, extra):
    client, tokens, plain, _ = http_probe
    response = client.post('/goals/' + plain.ref + '/transition',
                           headers={'Authorization': 'Bearer ' + tokens['runner']},
                           json={'action': action, 'claim_generation': plain.claim_generation, **extra})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize('suffix,body,op', [('/claim', None, 'claim'),
    ('/transition', {'action': 'evidence', 'evidence': 'not retained'}, 'close'),
    ('/transition', {'action': 'pass'}, 'verify'),
    ('/transition', {'action': 'fail'}, 'verify')])
def test_early_refusals_persist_once_for_existing_and_missing(http_probe, q, suffix, body, op):
    client, tokens, plain, _ = http_probe
    for ref in [plain.ref, 'Q:999999', 'Q:not-an-id', 'Q:', 'Q:-1']:
        before = q.refusal_rows(OWNER, 'Q')
        response = client.post('/goals/' + ref + suffix,
            headers={'Authorization': 'Bearer ' + tokens['outsider']}, json=body)
        assert response.status_code == 403
        after = q.refusal_rows(OWNER, 'Q')
        assert len(after) == len(before) + 1
        assert after[-1]['op'] == op
        assert after[-1]['reason'] == 'missing_grant'
        assert after[-1]['identity'] == 'outsider'
        assert 'not retained' not in str(after)
