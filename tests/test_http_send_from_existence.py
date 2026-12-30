"""HTTP send_from checks the source queue's grant before looking the goal up (audit F1, 2026-11-17).

POST /queues/{own}/goals with send_from=<ref> answered 403 RoleRefused for an existing goal in a
queue the caller has no grant on, and 404 for a missing one: a goal-existence oracle for any
queue. MCP send(from_ref) already requires a grant on the source queue first; HTTP must match.
"""
import hashlib

import pytest
from fastapi.testclient import TestClient

from apuq.http import create_app
from conftest import OWNER, acc

STRANGER = 'mallory'
REFS = ['Q:1', 'Q:999', 'Z:1', 'Q:abc', 'Q:01', 'Q:0']


@pytest.fixture
def probe(q, db):
    tokens = {OWNER: 'a' * 64, STRANGER: 'b' * 64}
    q.create_queue('M', STRANGER)
    q.add_goal(OWNER, 'Q', 'private', acceptance=acc())
    app = create_app(db, {hashlib.sha256(t.encode()).hexdigest(): p for p, t in tokens.items()},
                     clock=q.clock)
    with TestClient(app) as client:
        def send(actor, ref, target='M'):
            return client.post(f'/queues/{target}/goals',
                               headers={'Authorization': 'Bearer ' + tokens[actor]},
                               json={'goal': 'probe', 'send_from': ref, 'acceptance': acc()})
        yield send


def _answer(response, ref):
    # The echoed input (the ref, and the queue name in missing_grant) is not a leak: the caller wrote it.
    queue = ref.rpartition(':')[0]
    text = response.text.replace(ref, '<X>')
    text = text.replace(f'on {queue} for', 'on <Q> for').replace(f'"queue":"{queue}"', '"queue":"<Q>"')
    return response.status_code, text


def test_stranger_cannot_tell_existing_missing_or_malformed_source(probe, q):
    answers = {ref: _answer(probe(STRANGER, ref), ref) for ref in REFS}
    assert len(set(answers.values())) == 1, answers
    status, body = answers['Q:1']
    assert status == 403, body
    assert [g.ref for g in q.goals('Q')] == ['Q:1']
    assert q.goals('M') == []


def test_owner_control_still_distinguishes(probe, q):
    # Known-negative: the source queue's owner reaches the lookup, so the stranger's uniform
    # answer is blindness, not a dead instrument.
    assert probe(OWNER, 'Q:999', target='Q').status_code == 404
    assert probe(OWNER, 'Z:1', target='Q').status_code in (403, 404)
    assert probe(OWNER, 'Q:abc', target='Q').status_code == 404
    sent = probe(OWNER, 'Q:1', target='Q')
    assert sent.status_code == 201, sent.text
    assert sent.json()['origin'] == 'Q:1'
