"""Q-T5 D8: new event records contain digests; the goal reader retains the answer."""
import copy
import hashlib
import json

import pytest

from apuq import APUQ, SQLiteStore
from conftest import OWNER, WORKER, acc, http_goal, http_queue
from quiet_credentials import response_json
from test_release_reason import ok

CANARY = 'private-answer-canary-unique'


def digest(answer):
    data = (answer.encode('utf-8') if isinstance(answer, str) else
            json.dumps(answer, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode())
    return {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


@pytest.mark.parametrize('answer', [CANARY + ' é雪', {'text': CANARY}, [CANARY, 2], None, 7,
                                     {'bytes': 12, 'sha256': 'a' * 64}])
def test_api_answer_logged_as_digest(server, answer):
    import uuid
    queue = 'digest-' + uuid.uuid4().hex[:8]
    http_queue(server, queue)
    ref = response_json(http_goal(server, queue))['ref']
    evidence = {'answer': answer, 'apu_protocol': 'legacy-goals-v1', 'seconds': 2.5}
    with server.client(WORKER) as worker, server.client(OWNER) as owner:
        claim = response_json(worker.post(f'/goals/{ref}/claim'))
        sent = worker.post(f'/goals/{ref}/transition', json={
            'action': 'evidence', 'evidence': evidence, 'claim_generation': claim['claim_generation']})
        ok(sent.status_code == 200)
        row = response_json(owner.get(f'/goals/{ref}'))
        logged = response_json(owner.get(f'/goals/{ref}/log'))['log'][-1]['detail']
        ok(row['evidence'] == evidence)  # Known-negative: the reader still returns the original answer.
        ok(logged['evidence'] == {**evidence, 'answer': digest(answer)})
        ok(CANARY not in json.dumps(logged))
    fresh = APUQ(SQLiteStore(server.db))
    ok(fresh.get(ref).evidence == evidence)
    ok(fresh.log(ref)[-1].detail['evidence']['answer'] == digest(answer))


def test_core_does_not_mutate_input_and_other_evidence_shapes_stay(q):
    for evidence in ({'answer': CANARY, 'worker': WORKER}, {'sha': 'abc'}, 'artifact-sha'):
        g = q.add_goal(OWNER, 'Q', 'outcome', acceptance=acc())
        q.claim(WORKER, g.ref)
        before = copy.deepcopy(evidence)
        q.evidence(WORKER, g.ref, evidence)
        ok(evidence == before and q.get(g.ref).evidence == before)
        expected = {**evidence, 'answer': digest(evidence['answer'])} if isinstance(evidence, dict) and 'answer' in evidence else evidence
        ok(q.log(g.ref)[-1].detail['evidence'] == expected)
