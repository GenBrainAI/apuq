"""Q-T5 R8: the public command renders new and append-only historical evidence safely."""
import copy
from dataclasses import asdict

import pytest

from apuq import APUQ, SQLiteStore, cli
from apuq.cli import goal
from apuq.model import Event
from conftest import OWNER, WORKER, acc
from test_evidence_answer_digest import CANARY, digest
from test_release_reason import ok


@pytest.mark.parametrize('answer', [CANARY, {'text': CANARY}, {'bytes': 12, 'sha256': 'a' * 64}])
def test_legacy_answer_is_digested_without_rewriting_store(q, answer, monkeypatch, capsys):
    g = q.add_goal(OWNER, 'Q', 'outcome', acceptance=acc())
    q.store.append(Event('2026-01-01T00:00:00Z', 'Q', g.id, WORKER, 'evidence', {'evidence': {'answer': answer}}))
    q.store.append(Event('2026-01-01T00:01:00Z', 'Q', g.id, WORKER, 'release', {'note': 'old worker note'}))
    raw = [asdict(e) for e in q.log(g.ref)]
    before = copy.deepcopy(raw)
    monkeypatch.setattr(goal, '_owner', lambda: (None, None))
    def call(_directory, path, **kwargs):
        ok(path == '/goals/Q%3A1/log')
        return {'ref': g.ref, 'log': raw}
    monkeypatch.setattr(goal.client, 'call_owner', call)
    ok(cli.main(['goal', 'logs', g.ref]) == 0)
    output = capsys.readouterr().out
    record = digest(answer)
    ok(f"answer=<{record['bytes']} bytes, sha256 {record['sha256']}>" in output)
    ok(CANARY not in output and 'reason_code=none (older worker)' in output)
    ok(raw == before and [asdict(e) for e in q.log(g.ref)] == before)


def test_new_log_through_real_cli_and_owner_socket(tmp_path, server):
    # `server` is the same real local-server fixture used by existing CLI tests.
    from cli_harness import local_dir, run
    q = APUQ(SQLiteStore(str(local_dir(tmp_path) / 'apuq.db')))
    q.create_queue('logs', 'owner', apu_type='w')
    g = q.add_goal('owner', 'logs', 'outcome', acceptance=acc())
    q.claim(WORKER, g.ref)
    q.release(WORKER, g.ref, 'harness echo: usage limit reached', reason_code='limit',
              retry_after='2026-12-06T10:00:00Z')
    q.claim(WORKER, g.ref)
    q.evidence(WORKER, g.ref, {'answer': CANARY, 'seconds': 1})
    before = q.log(g.ref)
    response = run(server, 'goal', 'logs', g.ref)
    ok(response.returncode == 0 and CANARY not in response.stdout + response.stderr)
    ok(digest(CANARY)['sha256'] in response.stdout and 'reason_code=limit' in response.stdout)
    ok('retry_after=2026-12-06T10:00:00Z' in response.stdout)
    ok(q.log(g.ref) == before and q.get(g.ref).evidence['answer'] == CANARY)
    missing = run(server, 'goal', 'logs', 'logs:999999')
    ok(missing.returncode == 3)


@pytest.mark.parametrize('payload', [{}, {'log': {}}, {'log': [None]}, {'log': [{'event': 'evidence', 'detail': []}]}])
def test_malformed_log_is_a_refusal(payload, monkeypatch, capsys):
    monkeypatch.setattr(goal, '_owner', lambda: (None, None))
    monkeypatch.setattr(goal.client, 'call_owner', lambda *args, **kwargs: payload)
    ok(cli.main(['goal', 'logs', 'Q:1']) == 7)
    captured = capsys.readouterr()
    ok(not captured.out and 'error:' in captured.err)


# Override conftest's HTTP server with the existing private owner-socket fixture.
from test_cli_queue import server


def test_logs_uses_selected_identity_without_owner_fallback(monkeypatch, capsys):
    selected, owners, sent = [], [], []
    token = object()
    monkeypatch.setattr(goal, '_owner', lambda: owners.append(True) or (None, None))
    monkeypatch.setattr(goal.client, 'selected_identity', lambda name: selected.append(name) or ('private-dir', token))
    def read(directory, path, **kwargs):
        sent.append((directory, kwargs.get('token') is token))
        return {'ref': 'Q:1', 'log': []}
    monkeypatch.setattr(goal.client, 'call_owner', read)
    ok(cli.main(['goal', 'logs', 'Q:1', '--identity', 'worker-one']) == 0)
    ok(selected == ['worker-one'] and not owners and sent == [('private-dir', True)])
    capsys.readouterr()
