"""Q-T5 D4: release metadata is validated, fenced and read from the actual event store."""
import pytest

from apuq import APUQ, SQLiteStore
from apuq.errors import InvalidGoal, StaleClaim
from conftest import OWNER, WORKER, acc, http_goal, http_queue
from quiet_credentials import response_json

REASONS = ('limit', 'harness_error', 'timeout', 'stopped')
RETRY = '2026-12-06T10:00:00Z'


def ok(value):
    assert bool(value), 'Q-T5 release contract failed'


@pytest.mark.parametrize('reason', REASONS)
def test_reason_and_retry_are_in_durable_release_event(q, db, reason):
    g = q.add_goal(OWNER, 'Q', 'outcome', acceptance=acc())
    g = q.claim(WORKER, g.ref)
    extra = {'reason_code': reason}
    if reason == 'limit':
        extra['retry_after'] = RETRY
    released = q.release(WORKER, g.ref, 'fixed note', claim_generation=g.claim_generation, **extra)
    fresh = APUQ(SQLiteStore(db))
    detail = fresh.log(g.ref)[-1].detail
    ok(released.state == 'todo' and detail['reason_code'] == reason)
    ok(detail.get('retry_after') == extra.get('retry_after') and detail['note'] == 'fixed note')
    ok(detail['claim_generation'] == g.claim_generation)


@pytest.mark.parametrize('extra', [
    {'reason_code': 'unknown'}, {'reason_code': 1}, {'reason_code': []},
    {'retry_after': RETRY}, {'reason_code': 'timeout', 'retry_after': RETRY},
    {'reason_code': 'limit', 'retry_after': 'tomorrow'},
    {'reason_code': 'limit', 'retry_after': '2026-12-06T10:00:00'},
    {'reason_code': 'limit', 'retry_after': '2026-12-06T10:00:00+02:00'},
    {'reason_code': 'limit', 'retry_after': 1796551200},
])
def test_invalid_metadata_does_not_release_or_append_event(q, extra):
    g = q.add_goal(OWNER, 'Q', 'outcome', acceptance=acc())
    g = q.claim(WORKER, g.ref)
    before = q.log(g.ref)
    refusals_before = q.refusal_rows(OWNER, 'Q')
    with pytest.raises(InvalidGoal) as refused:
        q.release(WORKER, g.ref, claim_generation=g.claim_generation, **extra)
    ok(q.get(g.ref) == g and q.log(g.ref) == before)
    ok(refused.value.status == 422)
    ok(q.refusal_rows(OWNER, 'Q') == refusals_before)  # ordinary 422s are not refusal audit rows


def test_new_metadata_preserves_claim_fencing(q):
    g = q.add_goal(OWNER, 'Q', 'outcome', acceptance=acc())
    first = q.claim(WORKER, g.ref)
    q.release(WORKER, g.ref, claim_generation=first.claim_generation)
    second = q.claim(WORKER, g.ref)
    before = q.log(g.ref)
    with pytest.raises(StaleClaim):
        q.release(WORKER, g.ref, claim_generation=first.claim_generation, reason_code='stopped')
    ok(q.get(g.ref) == second and q.log(g.ref) == before)


def test_http_metadata_and_old_worker_compatibility(server):
    http_queue(server, 'release-reasons')
    ref = response_json(http_goal(server, 'release-reasons'))['ref']
    with server.client(WORKER) as worker, server.client(OWNER) as owner:
        for reason in (*REASONS, None):
            claim = response_json(worker.post(f'/goals/{ref}/claim'))
            body = {'action': 'release', 'note': 'fixed worker note',
                    'claim_generation': claim['claim_generation']}
            if reason is not None:
                body['reason_code'] = reason
            if reason == 'limit':
                body['retry_after'] = RETRY
            response = worker.post(f'/goals/{ref}/transition', json=body)
            ok(response.status_code == 200)
            detail = response_json(owner.get(f'/goals/{ref}/log'))['log'][-1]['detail']
            ok(detail.get('reason_code') == reason and detail['note'] == 'fixed worker note')
            ok(detail.get('retry_after') == body.get('retry_after'))


@pytest.mark.parametrize('body', [
    {'action': 'release', 'reason_code': 'unknown'},
    {'action': 'release', 'retry_after': RETRY},
    {'action': 'release', 'reason_code': 'timeout', 'retry_after': RETRY},
    {'action': 'release', 'reason_code': 'limit', 'retry_after': 'not-a-date'},
    {'action': 'heartbeat', 'reason_code': 'limit'},
])
def test_http_invalid_metadata_is_422_without_state_change(server, body):
    name = 'invalid-release-' + str(len(body)) + '-' + body['action']
    # One queue per node even where two cases have the same shape.
    import uuid
    name += '-' + uuid.uuid4().hex[:8]
    http_queue(server, name)
    ref = response_json(http_goal(server, name))['ref']
    with server.client(WORKER) as worker, server.client(OWNER) as owner:
        before = response_json(worker.post(f'/goals/{ref}/claim'))
        log = response_json(owner.get(f'/goals/{ref}/log'))
        response = worker.post(f'/goals/{ref}/transition', json={**body, 'claim_generation': before['claim_generation']})
        ok(response.status_code == 422)
        ok(response_json(owner.get(f'/goals/{ref}')) == before)
        ok(response_json(owner.get(f'/goals/{ref}/log')) == log)
