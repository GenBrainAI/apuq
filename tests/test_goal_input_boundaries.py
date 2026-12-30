"""Hostile inputs and no-request controls for Q-T3's CLI and streamed API cap."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from apuq.cli import main
from apuq.cli import client
from test_goal_source_batch import api, body, ok
from quiet_credentials import response_json


def test_invalid_input_sends_no_request(tmp_path, monkeypatch, capsys):
    checks = tmp_path / 'checks.yaml'
    checks.write_text('- check: valid\n  known_negative: true\n')
    data = tmp_path / 'input.csv'
    data.write_text('ticker,name\n,Missing\n')
    requests = []
    monkeypatch.setattr(client, 'call_owner', lambda *a, **k: requests.append(True))
    code = main(['goal', 'add', 'stocks', '--from', str(data), '--template', '{ticker}', '--acceptance', str(checks)])
    result = capsys.readouterr()
    ok(code == 2 and 'row 1' in result.err and requests == [])
    # If validation were skipped the absent local server would be exit 7, not 2.
    data.write_text('ticker,name\nT,Present\n')
    from apuq.cli import goal
    monkeypatch.setattr(goal, '_owner', lambda: (None, None))
    def answer(directory, path, **kwargs):
        requests.append(path)
        if path.endswith('/batch'):
            return {'goals': [{'ref': 'stocks:1'}]}
        return {'protocol': 'goals'}
    monkeypatch.setattr(client, 'call_owner', answer)
    code = main(['goal', 'add', 'stocks', '--from', str(data), '--template', '{ticker}', '--acceptance', str(checks)])
    ok(code == 0 and requests == ['/queues/stocks', '/queues/stocks/goals/batch'])


@pytest.mark.parametrize('raw', ['- check: x\n  known_negative: yes\n  extra: bad\n',
    '- check: x\n  known_negative: "true"\n', '!!python/object/apply:os.system [false]',
    '- check: ""\n  known_negative: true\n'])
def test_acceptance_is_safe_and_strict(tmp_path, raw):
    from apuq.cli.goal import acceptance
    from apuq.cli.out import CliError
    checks = tmp_path / 'checks.yaml'
    checks.write_text(raw)
    with pytest.raises(CliError) as caught:
        acceptance(str(checks))
    ok(caught.value.code == 2)
    checks.write_text('- check: valid\n  known_negative: true\n')
    ok(len(acceptance(str(checks))) == 1)


def test_literal_braces_and_untrusted_cell_are_not_reinterpreted(tmp_path):
    from apuq.cli.goal import prepare
    checks = tmp_path / 'checks.yaml'
    checks.write_text('- check: valid\n  known_negative: true\n')
    data = tmp_path / 'data.notcsv'
    data.write_text('{"ticker": "{name.__class__}"}\n')
    args = SimpleNamespace(acceptance=str(checks), from_file=str(data), text=None, template='{{value}} {ticker}')
    payload = prepare(args)
    ok(payload['goals'][0]['goal'] == '{value} {name.__class__}')


@pytest.mark.parametrize('headers', [[], [(b'content-length', b'1')]])
def test_counted_stream_cap_not_only_content_length(headers):
    from apuq.http import BatchBodyLimit, BATCH_MAX_BYTES
    calls, messages = [], []
    async def downstream(scope, receive, send):
        calls.append((await receive())['body'])
    async def run(chunks):
        async def receive():
            part = chunks.pop(0)
            return {'type': 'http.request', 'body': part, 'more_body': bool(chunks)}
        async def send(message):
            messages.append(message)
        await BatchBodyLimit(downstream)({'type': 'http', 'method': 'POST',
            'path': '/queues/stocks/goals/batch', 'headers': headers}, receive, send)
    asyncio.run(run([b'x' * BATCH_MAX_BYTES, b'x']))
    ok(calls == [] and messages[0]['status'] == 413)
    messages.clear()
    asyncio.run(run([b'{}']))
    ok(calls == [b'{}'] and messages == [])


def test_batch_protocol_failure_rolls_back_creation_log(api):
    client, _, _ = api
    ok(client.post('/queues/stocks/conversations', json={'id': 'history', 'objective': 'obj'}).status_code == 201)
    baseline = response_json(client.get('/queues/stocks/goals'))
    response = client.post('/queues/stocks/goals/batch', json={'goals': [body(), body(), body(conversation='stocks:history')]})
    ok(response.status_code == 422 and 'goals' in response_json(response)['detail'])
    ok(response_json(client.get('/queues/stocks/goals')) == baseline)
    ok(client.post('/queues/stocks/goals/batch', json={'goals': [body()]}).status_code == 201)
    ok(response_json(client.get('/queues/stocks/goals'))['goals'][0]['id'] == 1)


def test_mounted_app_batch_cap(api):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from quiet_credentials import Credentials
    client, _, _ = api
    app = FastAPI()
    app.mount('/api', client.app)
    with TestClient(app, headers=Credentials(dict(client.headers))) as mounted:
        ok(mounted.post('/api/queues/stocks/goals/batch', json={'goals': [body()]}).status_code == 201)
        raw = json.dumps({'goals': [body(goal='x' * 9000) for _ in range(950)]}).encode()
        response = mounted.post('/api/queues/stocks/goals/batch', content=raw, headers={'Content-Type': 'application/json'})
        ok(response.status_code == 413)
        ok(len(response_json(mounted.get('/api/queues/stocks/goals'))['goals']) == 1)


def test_batch_auth_refuses_before_protocol_or_existence(api):
    from quiet_credentials import Credentials
    client, _, other = api
    headers = Credentials({'Authorization': 'Bearer ' + other})
    existing = client.post('/queues/stocks/goals/batch', json={'goals': [body(conversation='')]}, headers=headers)
    missing = client.post('/queues/absent/goals/batch', json={'goals': [body(conversation='')]}, headers=headers)
    ok(existing.status_code == missing.status_code == 403)
    ok(response_json(existing)['error'] == response_json(missing)['error'] == 'MissingGrant')
    ok(response_json(client.get('/queues/stocks/goals'))['goals'] == [])
    ok(client.post('/queues/stocks/goals/batch', json={'goals': [body()]}).status_code == 201)


def test_batch_size_bounds_and_propose_state(api):
    from quiet_credentials import Credentials
    client, _, other = api
    ok(client.post('/queues/stocks/grants', json={'principal': 'other', 'right': 'propose'}).status_code == 201)
    headers = Credentials({'Authorization': 'Bearer ' + other})
    for goals in ([], [body()] * 1001):
        ok(client.post('/queues/stocks/goals/batch', json={'goals': goals}, headers=headers).status_code == 422)
    response = client.post('/queues/stocks/goals/batch', json={'goals': [body()]}, headers=headers)
    ok(response.status_code == 201 and response_json(response)['goals'][0]['state'] == 'proposed')
    ok(len(response_json(client.get('/queues/stocks/goals'))['goals']) == 1)


def test_empty_send_from_matches_single_goal(api):
    client, _, _ = api
    single = client.post('/queues/stocks/goals', json=body(send_from=''))
    batch = client.post('/queues/stocks/goals/batch', json={'goals': [body(send_from='')]})
    ok(single.status_code == batch.status_code == 201)
    ok(response_json(single)['origin'] is None and response_json(batch)['goals'][0]['origin'] is None)
