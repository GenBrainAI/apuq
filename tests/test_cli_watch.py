"""Q-T6 watch through the public parser and real HTTP/core transitions."""
from collections import Counter

import pytest

from apuq import cli
from apuq.names import shown
from apuq.cli import goal, local
from apuq.cli.out import CliError, exit_for_status
from conftest import acc
from test_goal_summary_view import api, headers, hidden_goal


@pytest.fixture
def watch_env(api, monkeypatch, tmp_path):
    q, c, tokens, clock = api
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    local.local_dir(create=True)
    calls = []
    monkeypatch.setattr(goal, '_selected', lambda args: (None, args.identity))
    def call(directory, path, token=None, **kw):
        calls.append(path)
        r = c.get(path, headers=headers(tokens, token))
        if r.status_code >= 400:
            raise CliError(exit_for_status(r.status_code), 'request refused', r.json()['detail'])
        return r.json()
    monkeypatch.setattr(goal.client, 'call_owner', call)
    return q, clock, calls


def run(*args):
    # Parser absence is an observed exit 2 on the red base, not an import error.
    try:
        return cli.main(['goal', 'watch', *args])
    except SystemExit as e:
        return e.code


def add(q):
    return q.add_goal('owner', 'stocks', 'answer this', acceptance=acc())


def answered(q):
    g = add(q)
    q.claim('w/1', g.ref)
    q.evidence('w/1', g.ref, {'answer': 'first\nsecond\nthird'})
    return g


def released(q, reason='limit'):
    g = add(q)
    q.claim('w/1', g.ref)
    q.release('w/1', g.ref, 'harness echo: usage limit reached, resets 2026-12-06T10:00:00Z' if reason == 'limit' else 'harness broke',
              reason_code=reason, retry_after='2026-12-06T10:00:00Z' if reason == 'limit' else None)
    return g


def test_all_answered_exit_0(watch_env, capsys):
    q, _, _ = watch_env
    answered(q)
    answered(q)
    assert run('stocks', '--until-done') == 0
    assert capsys.readouterr().out.count('answered') == 2


def test_empty_queue_exit_0(watch_env, capsys):
    assert run('stocks', '--until-done') == 0
    assert 'empty' in capsys.readouterr().err


def test_cancelled_exit_1(watch_env, capsys):
    q, _, _ = watch_env
    q.cancel('owner', add(q).ref)
    assert run('stocks', '--until-done') == 1
    assert 'cancelled' in capsys.readouterr().err


def test_blocked_exit_1_named(watch_env, capsys):
    q, _, _ = watch_env
    g = add(q)
    q.claim('w/1', g.ref)
    q.block('w/1', g.ref, 'credential')
    assert run('stocks', '--until-done') == 1
    assert 'stocks:1 blocked' in capsys.readouterr().err


def test_all_harness_error_exit_1_named(watch_env, capsys):
    q, _, _ = watch_env
    released(q, 'harness_error')
    released(q, 'harness_error')
    assert run('stocks', '--until-done') == 1
    err = capsys.readouterr().err
    assert 'stocks:1' in err and 'stocks:2' in err and err.count('harness_error') >= 2


def test_unblocked_after_limit_exit_1_not_6(watch_env, capsys):
    q, clock, _ = watch_env
    g = released(q)
    q.claim('w/1', g.ref)
    q.block('w/1', g.ref, 'credential')
    clock.advance(q.lease_seconds + 1)
    q.unblock('owner', g.ref)
    assert run('stocks', '--until-done') == 1
    err = capsys.readouterr().err
    assert 'unblocked' in err and 'retry_after=' not in err


def test_limit_exit_6(watch_env, capsys):
    q, _, _ = watch_env
    released(q)
    assert run('stocks', '--until-done') == 6
    err = capsys.readouterr().err
    assert 'error:' in err and 'try:' in err
    assert 'harness echo: usage limit reached, resets 2026-12-06T10:00:00Z' in err
    assert 'retry_after=2026-12-06T10:00:00Z; run this after then' in err


def test_declined_and_limit_exit_6(watch_env, capsys):
    q, _, _ = watch_env
    q.grant('owner', 'stocks', 'proposer', 'propose')
    g = q.add_goal('proposer', 'stocks', 'proposed', acceptance=acc())
    q.decline('owner', g.ref)
    released(q)
    assert run('stocks', '--until-done') == 6
    assert 'stocks:1 declined' in capsys.readouterr().err


def test_conversation_view_only_exit_4(watch_env, capsys):
    q, _, calls = watch_env
    hidden_goal(q)
    assert run('notes', '--until-done', '--identity', 'viewer') == 4
    assert 'write or verify' in capsys.readouterr().err
    assert calls == ['/queues/notes']


def test_hidden_count_exit_4(watch_env, capsys):
    q, _, _ = watch_env
    hidden_goal(q)
    assert run('notes', '--until-done', '--identity', 'writer') == 4
    assert 'because: 1 goals on notes read other queues this identity cannot read' in capsys.readouterr().err


def test_lines_1(watch_env, capsys):
    answered(watch_env[0])
    assert run('stocks', '--until-done', '--lines', '1') == 0
    assert capsys.readouterr().out.splitlines() == ['stocks:1 answered', 'third']


def test_save_dir(watch_env, tmp_path):
    answered(watch_env[0])
    directory = tmp_path / 'answers'
    assert run('stocks', '--until-done', '--save', str(directory)) == 0
    assert (directory / 'stocks-1.txt').read_text() == 'first\nsecond\nthird'


def test_save_existing_file_exit_2(watch_env, tmp_path, capsys):
    answered(watch_env[0])
    p = tmp_path / 'stocks-1.txt'
    p.write_text('keep me')
    assert run('stocks', '--until-done', '--save', str(tmp_path)) == 2
    assert shown(str(p), False) in capsys.readouterr().err  # as watch prints it: 128 characters, then "..."
    assert watch_env[2] == [] and p.read_text() == 'keep me'


def test_save_existing_file_exit_2_under_a_deep_dir(watch_env, tmp_path, capsys):
    """apuq #141 sweep census: the refusal prints the path through names.shown() (128 characters and "...")."""
    answered(watch_env[0])
    directory = tmp_path / ('d' * 40)
    directory.mkdir(mode=0o700)
    directory = directory / ('e' * 40)
    directory.mkdir(mode=0o700)
    p = directory / 'stocks-1.txt'
    p.write_text('keep me')
    assert len(str(p)) > 128, 'the deep dir must make the path longer than names.shown() keeps'
    assert run('stocks', '--until-done', '--save', str(directory)) == 2
    err = capsys.readouterr().err
    assert shown(str(p), False) in err  # as watch prints it: 128 characters, then "..."
    assert 'answer file already exists' in err  # over 128 characters shown(directory) == shown(p): name the refusal
    # CSO NIT-1 on #154: the first 128 characters bare, then "...", never the whole path (not via the product's shown())
    assert str(p)[:128] + '...' in err and str(p) not in err
    assert watch_env[2] == [] and p.read_text() == 'keep me'


def test_never_claimed_exit_1(watch_env, capsys):
    add(watch_env[0])
    assert run('stocks', '--until-done') == 1
    assert 'never claimed' in capsys.readouterr().err


def test_polls_summary_and_fetches_only_changed_versions(watch_env, monkeypatch, capsys):
    from apuq.cli import watch
    q, _, calls = watch_env
    g = add(q)
    ticks = []
    monkeypatch.setattr(watch.WorkerPresence, 'running', lambda self, queue: True)
    def sleep(seconds):
        assert seconds == 2
        ticks.append(1)
        if len(ticks) == 2:
            q.claim('w/1', g.ref)
            q.evidence('w/1', g.ref, {'answer': 'finished'})
        assert len(ticks) <= 2
    monkeypatch.setattr(watch.time, 'sleep', sleep)
    assert run('stocks', '--until-done') == 0
    counts = Counter(calls)
    assert counts['/queues/stocks/goals?view=summary'] == 3
    assert counts['/goals/stocks%3A1'] == 2
    assert counts['/goals/stocks%3A1/log'] <= 2
    assert capsys.readouterr().out.count('stocks:1 todo') == 1


@pytest.mark.parametrize('reason', ['lease_expired', 'none (older worker)'])
def test_todo_without_current_limit_is_exit_1(watch_env, capsys, reason):
    q, clock, _ = watch_env
    g = released(q)
    q.claim('w/1', g.ref)
    if reason == 'lease_expired':
        clock.advance(q.lease_seconds + 1)
        q.sweep('stocks')
    else:
        q.release('w/1', g.ref, 'old worker')
    assert run('stocks', '--until-done') == 1
    err = capsys.readouterr().err
    assert reason in err and 'retry_after=' not in err


def test_verified_goal_prints_done(watch_env, capsys):
    q, _, _ = watch_env
    g = answered(q)
    q.grant('owner', 'stocks', 'verifier', 'verify')
    q.pass_('verifier', g.ref)
    assert run('stocks', '--until-done') == 0
    assert 'stocks:1 done' in capsys.readouterr().out


def test_conversation_answer_comes_from_commit(watch_env, capsys):
    q, _, _ = watch_env
    g = hidden_goal(q)
    assert run('notes', '--until-done', '--lines', '1') == 0
    assert capsys.readouterr().out.splitlines() == ['notes:1 answered', 'private']


@pytest.mark.parametrize('payload', [{}, {'queue': 'stocks', 'goals': [], 'hidden': True},
                                    {'queue': 'stocks', 'goals': [], 'hidden': -1}])
def test_malformed_summary_is_not_empty_success(watch_env, monkeypatch, payload, capsys):
    original = goal.client.call_owner
    monkeypatch.setattr(goal.client, 'call_owner', lambda directory, path, **kw:
                        payload if '?view=summary' in path else original(directory, path, **kw))
    assert run('stocks', '--until-done') == 7
    assert not capsys.readouterr().out


def test_save_symlink_is_refused_before_poll(watch_env, tmp_path):
    link = tmp_path / 'stocks-1.txt'
    link.symlink_to(tmp_path / 'missing')
    assert run('stocks', '--until-done', '--save', str(tmp_path)) == 2
    assert watch_env[2] == [] and not (tmp_path / 'missing').exists()


def test_save_race_does_not_overwrite(watch_env, tmp_path, monkeypatch):
    answered(watch_env[0])
    original = goal.client.call_owner
    p = tmp_path / 'stocks-1.txt'
    def call(directory, path, **kw):
        if '?view=summary' in path:
            p.write_text('concurrent file')
        return original(directory, path, **kw)
    monkeypatch.setattr(goal.client, 'call_owner', call)
    assert run('stocks', '--until-done', '--save', str(tmp_path)) == 2
    assert p.read_text() == 'concurrent file'


def test_watch_without_until_done_stays_until_interrupt(watch_env, monkeypatch):
    from apuq.cli import watch
    answered(watch_env[0])
    def interrupt(_):
        raise KeyboardInterrupt
    monkeypatch.setattr(watch.time, 'sleep', interrupt)
    assert run('stocks') == 130


def test_in_progress_is_not_settled_without_worker(watch_env, monkeypatch, capsys):
    from apuq.cli import watch
    q, _, _ = watch_env
    g = add(q)
    q.claim('w/1', g.ref)
    def finish(_):
        q.evidence('w/1', g.ref, {'answer': 'ready'})
    monkeypatch.setattr(watch.time, 'sleep', finish)
    assert run('stocks', '--until-done') == 0
    assert capsys.readouterr().out.splitlines() == ['stocks:1 in_progress w/1', 'stocks:1 answered', 'ready']


from test_presence_lock import worker


def test_presence_uses_real_lock_not_stale_record(worker):
    from apuq.cli.watch import WorkerPresence
    proc, _, _ = worker
    presence = WorkerPresence()
    assert presence.running('stocks')
    proc.kill()
    proc.wait(timeout=10)
    assert not presence.running('stocks')


def test_changed_detail_retries_instead_of_reporting_stale_limit(watch_env, monkeypatch, capsys):
    from apuq.cli import watch
    q, _, _ = watch_env
    g = released(q)
    original = goal.client.call_owner
    changed = []
    def call(directory, path, **kw):
        if path == '/goals/stocks%3A1' and not changed:
            changed.append(True)
            q.claim('w/1', g.ref)
            q.evidence('w/1', g.ref, {'answer': 'ready'})
        return original(directory, path, **kw)
    monkeypatch.setattr(goal.client, 'call_owner', call)
    monkeypatch.setattr(watch.time, 'sleep', lambda _: None)
    assert run('stocks', '--until-done') == 0
    out = capsys.readouterr()
    assert 'answered' in out.out and 'limit' not in out.err


def test_verify_failed_supersedes_old_limit(watch_env, capsys):
    q, _, _ = watch_env
    q.create_queue('notes', 'owner', apu_type='w', protocol='conversation')
    q.create_conversation('owner', 'notes', id='c', objective='finish', instructions='')
    q.grant('owner', 'notes', 'w/1', 'write')
    q.grant('owner', 'notes', 'verifier', 'verify')
    g = q.add_goal('owner', 'notes', 'finish', acceptance=acc(), conversation='notes:c')
    g = q.claim('w/1', g.ref)
    q.release('w/1', g.ref, 'usage limit', claim_generation=g.claim_generation,
              reason_code='limit', retry_after='2026-12-06T10:00:00Z')
    g = q.claim('w/1', g.ref)
    q.commit_execution('w/1', g.ref, commit_id='answer', claim_generation=g.claim_generation,
                       expected_revision=0, response='needs revision')
    q.fail('verifier', g.ref, 'not accepted')
    assert run('notes', '--until-done') == 1
    err = capsys.readouterr().err
    assert 'verify_failed' in err and 'retry_after=' not in err


def test_answered_conversation_without_commit_is_not_fallback(watch_env, monkeypatch, capsys):
    q, _, _ = watch_env
    g = hidden_goal(q)
    original = goal.client.call_owner
    def read(directory, path, **kw):
        body = original(directory, path, **kw)
        if path == '/goals/notes%3A1':
            body['evidence'] = {'answer': 'wrong fallback'}
        return body
    monkeypatch.setattr(goal.client, 'call_owner', read)
    assert run('notes', '--until-done') == 1
    out = capsys.readouterr()
    assert 'no conversation commit' in out.err and 'wrong fallback' not in out.out


@pytest.mark.parametrize('lines', ['-1', 'abc'])
def test_invalid_lines_refused_before_poll(watch_env, lines):
    assert run('stocks', '--until-done', '--lines', lines) == 2
    assert watch_env[2] == []


def test_changed_answer_never_silently_keeps_stale_save(watch_env, tmp_path, monkeypatch):
    from apuq.cli import watch
    q, _, _ = watch_env
    g = answered(q)
    q.grant('owner', 'stocks', 'verifier', 'verify')
    def revise(_):
        q.fail('verifier', g.ref, 'revise')
        q.evidence('w/1', g.ref, {'answer': 'new answer'})
    monkeypatch.setattr(watch.time, 'sleep', revise)
    assert run('stocks', '--save', str(tmp_path)) == 2
    assert (tmp_path / 'stocks-1.txt').read_text() == 'first\nsecond\nthird'
