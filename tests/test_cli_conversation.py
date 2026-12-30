"""G101 J15 GAP-2/GAP-3: `conversation start` and `conversation say` through the real CLI and server.

Each negative reads the store back (the reader's path): a refused command leaves no conversation and no goal.
The J15 pair runs a worker identity over the owner socket (claim, /input, commit) against the served store, as
`apu work` does: a follow-up turn holds the earlier turn's codeword, a new conversation's first turn does not."""
import json
import re
import sqlite3
from urllib.parse import quote

import pytest

from apuq.cli import client, local, main as cli_main, secrets
from apuq.cli.out import UNREACHABLE, CliError
from cli_harness import free_port, local_dir, run as run_cli, stop_server, user_env

CODEWORD = 'PERIWINKLE-4821'
TURN1 = f'Remember this codeword for later: {CODEWORD}. Reply only OK.'
TURN2 = 'What codeword did I give you earlier? Reply with the codeword only.'


@pytest.fixture
def live(tmp_path, monkeypatch):
    env = user_env(tmp_path)
    for key in ('HOME', 'APUQ_HOME', 'APU_TOKEN_FILE'):
        monkeypatch.setenv(key, env[key])
    started = run_cli(env, 'server', 'start', '--detach', '--port', str(free_port()))
    try:
        assert started.returncode == 0, 'server did not start'
        assert run_cli(env, 'queue', 'create', 'chat', '--protocol', 'conversation').returncode == 0
        assert run_cli(env, 'queue', 'create', 'plain').returncode == 0
        checks = tmp_path / 'checks.yaml'
        checks.write_text('- check: answers the turn\n- check: an empty reply is refused\n  known_negative: true\n')
        yield env, str(checks), tmp_path
    finally:
        stop_server(env)


def rows(tmp_path, sql, *args):
    with sqlite3.connect(f'file:{local_dir(tmp_path) / "apuq.db"}?mode=ro', uri=True) as db:
        return db.execute(sql, args).fetchall()


def conversations(tmp_path, queue):
    return [k for (k,) in rows(tmp_path, "SELECT key FROM records WHERE kind='conversation' AND key LIKE ?",
                                queue + ':%')]


def revisions(tmp_path, ref):
    return rows(tmp_path, "SELECT key FROM records WHERE kind='revision' AND key LIKE ?", ref + ':%')


def goals(tmp_path, queue):
    return rows(tmp_path, 'SELECT id, goal FROM goals WHERE queue=? ORDER BY id', queue)


def start(env, checks, *args):
    return run_cli(env, 'conversation', 'start', *args, '--acceptance', checks)


def say(env, checks, *args):
    return run_cli(env, 'conversation', 'say', *args, '--acceptance', checks)


# GAP-2 conversation start

def test_start_prints_conversation_and_first_turn(live):
    env, checks, tmp_path = live
    result = start(env, checks, 'chat', TURN1, '--id', 'c1')
    assert result.returncode == 0, 'start did not succeed'
    assert result.stdout.splitlines() == ['conversation: chat:c1', 'goal: chat:1'], 'start output is not the contract'
    assert 'started conversation chat:c1' in result.stderr
    assert conversations(tmp_path, 'chat') == ['chat:c1'] and goals(tmp_path, 'chat') == [(1, TURN1)]
    quiet = start(env, checks, 'chat', TURN1, '--id', 'c2', '-q')
    assert quiet.returncode == 0 and quiet.stdout.splitlines() == ['chat:c2'], '-q prints the conversation ref only'


def test_start_on_a_goals_queue_exit_2_creates_nothing(live):
    env, checks, tmp_path = live
    result = start(env, checks, 'plain', TURN1, '--id', 'c1')
    assert result.returncode == 2, 'a goals queue must be refused as usage'
    assert 'queue plain uses protocol goals' in result.stderr
    assert conversations(tmp_path, 'plain') == [] and goals(tmp_path, 'plain') == [], 'nothing may be created'


def test_start_repeated_id_exit_5_leaves_the_conversation(live):
    env, checks, tmp_path = live
    assert start(env, checks, 'chat', TURN1, '--id', 'c1').returncode == 0
    again = start(env, checks, 'chat', 'another first turn', '--id', 'c1')
    assert again.returncode == 5, 'a repeated id must be a conflict'
    assert 'conversation exists' in again.stderr
    assert len(revisions(tmp_path, 'chat:c1')) == 1 and goals(tmp_path, 'chat') == [(1, TURN1)], \
        'the existing conversation and its goals must be unchanged'


@pytest.mark.parametrize('budget', ['0', '1000001', 'ten'])
def test_start_budget_out_of_bounds_exit_2_creates_nothing(live, budget):
    env, checks, tmp_path = live
    result = start(env, checks, 'chat', TURN1, '--id', 'c1', '--context-budget', budget)
    assert result.returncode == 2, 'a budget outside 1..1000000 must be refused as usage'
    assert '--context-budget must be 1 to 1000000' in result.stderr, 'the refusal must name the bound'
    assert conversations(tmp_path, 'chat') == [] and goals(tmp_path, 'chat') == [], 'nothing may be created'


# GAP-3 conversation say

def test_say_unknown_conversation_exit_3_adds_nothing(live):
    env, checks, tmp_path = live
    result = say(env, checks, 'chat', 'nope', TURN2)
    assert result.returncode == 3, 'an unknown conversation must be not-found'
    assert goals(tmp_path, 'chat') == [], 'no goal may be added'


def test_say_without_write_exit_4_one_refusal_row(live):
    env, checks, tmp_path = live
    assert start(env, checks, 'chat', TURN1, '--id', 'c1').returncode == 0
    client.issue_worker('chat', 'chat-w1', ('view', 'run'))
    result = say(env, checks, 'chat', 'c1', TURN2, '--identity', 'chat-w1')
    assert result.returncode == 4, 'a caller without write must be refused'
    assert goals(tmp_path, 'chat') == [(1, TURN1)], 'no goal may be added'
    refusals = client.call_owner(local.local_dir(), '/queues/chat/refusals', token=secrets.read_token())['refusals']
    assert len([r for r in refusals if r.get('identity') == 'chat-w1' and r.get('op') == 'enqueue']) == 1, \
        'the refused say must be recorded exactly once'


def test_say_adds_a_bound_turn(live):
    env, checks, tmp_path = live
    assert start(env, checks, 'chat', TURN1, '--id', 'c1').returncode == 0
    result = say(env, checks, 'chat', 'c1', TURN2)
    assert result.returncode == 0 and result.stdout.splitlines() == [f'chat:2\t{TURN2}']
    assert 'added a turn to chat:c1' in result.stderr
    bound = rows(tmp_path, "SELECT key FROM records WHERE kind='conversation_goal' AND key LIKE 'chat:c1:%'")
    assert len(bound) == 2, 'both turns must be bound to the conversation'


# The J15 pair, over the served store with a worker identity

def _worker():
    client.issue_worker('chat', 'chat-w1', ('view', 'run', 'write'))
    return local.local_dir(), secrets.read_token('chat-w1')


def _take(directory, token):
    claimed = client.call_owner(directory, '/queues/chat/claim', token=token, method='POST')['goal']
    ref, generation = claimed['ref'], claimed['claim_generation']
    path = '/goals/' + quote(ref, safe='')
    payload = client.call_owner(directory, f'{path}/input?claim_generation={generation}', token=token)
    return path, generation, payload


def _answer(directory, token, path, generation, revision, response):
    client.call_owner(directory, path + '/commit', token=token, method='POST',
                      body={'commit_id': f'c-{generation}-{revision}', 'claim_generation': generation,
                            'expected_revision': revision, 'response': response})


def test_j15_follow_up_turn_sees_the_codeword(live):
    env, checks, _ = live
    directory, token = _worker()
    assert start(env, checks, 'chat', TURN1, '--id', 'c1').returncode == 0
    path, generation, _ = _take(directory, token)
    _answer(directory, token, path, generation, 0, 'OK')
    assert say(env, checks, 'chat', 'c1', TURN2).returncode == 0
    _, _, payload = _take(directory, token)
    assert payload['goal'] == TURN2 and CODEWORD in json.dumps(payload['messages']), \
        "turn 2's history must hold turn 1's codeword"


def test_j15_known_negative_new_conversation_has_no_codeword(live):
    env, checks, _ = live
    directory, token = _worker()
    assert start(env, checks, 'chat', TURN1, '--id', 'c1').returncode == 0
    path, generation, _ = _take(directory, token)
    _answer(directory, token, path, generation, 0, 'OK')
    assert start(env, checks, 'chat', TURN2, '--id', 'k1').returncode == 0
    _, _, payload = _take(directory, token)
    assert payload['goal'] == TURN2 and CODEWORD not in json.dumps(payload), 'a new conversation must not see it'


# J15 follow-up NITs

@pytest.mark.parametrize('verb, args, what', [
    ('start', ('chat', TURN1, '--id', 'c1'), 'the conversation was not started'),
    ('say', ('chat', 'c1', TURN2), 'the turn was not added')])
def test_missing_acceptance_names_the_conversation_step(live, verb, args, what):
    env, _, tmp_path = live
    result = run_cli(env, 'conversation', verb, *args)
    assert result.returncode == 2, 'a missing --acceptance is usage'
    assert f'error: {what}' in result.stderr, 'the refusal must name the conversation step, not goal input'
    assert 'because: --acceptance FILE is required' in result.stderr
    assert conversations(tmp_path, 'chat') == [] and goals(tmp_path, 'chat') == [], 'nothing may be created'


def test_say_unknown_conversation_names_the_turn(live):
    env, checks, _ = live
    result = say(env, checks, 'chat', 'nope', TURN2)
    assert result.returncode == 3
    assert 'error: the turn was not added' in result.stderr, 'say must wrap the server refusal'


@pytest.mark.parametrize('verb, args, what', [
    ('start', ('chat', TURN1, '--id', 'bad id'), 'the conversation was not started'),
    ('say', ('chat', 'bad id', TURN2), 'the turn was not added')])
def test_bad_conversation_id_is_refused_before_any_request(tmp_path, verb, args, what):
    # No server runs: a local check exits 2; anything that reads a credential or calls the server exits otherwise.
    env = user_env(tmp_path)
    checks = tmp_path / 'checks.yaml'
    checks.write_text('- check: answers the turn\n- check: an empty reply is refused\n  known_negative: true\n')
    result = run_cli(env, 'conversation', verb, *args, '--acceptance', str(checks))
    assert result.returncode == 2, 'a bad ID must be refused locally, before the credential read'
    assert f'error: {what}' in result.stderr and 'conversation id' in result.stderr


@pytest.mark.parametrize('verb, args', [('start', ('chat', TURN1, '--id', 'c1')), ('say', ('chat', 'c1', TURN2))])
def test_known_negative_good_id_without_a_server_is_not_usage(tmp_path, verb, args):
    env = user_env(tmp_path)
    checks = tmp_path / 'checks.yaml'
    checks.write_text('- check: answers the turn\n- check: an empty reply is refused\n  known_negative: true\n')
    result = run_cli(env, 'conversation', verb, *args, '--acceptance', str(checks))
    assert result.returncode == UNREACHABLE, 'a good ID passes the local check and fails later: no server (7)'


# #144 N1: a failure AFTER the turn's POST was sent must not
# say "not added": the turn may be stored, and a user who believes "not added" retries and makes a duplicate turn.

def _after_send(monkeypatch, failure):
    """Wrap client.call_owner so the goal POST reaches the real server (the turn IS stored), then fails as ``failure``."""
    real = client.call_owner

    def call_owner(directory, path, *args, **kwargs):
        answer = real(directory, path, *args, **kwargs)
        if kwargs.get('method') == 'POST' and path.endswith('/goals'):
            if failure == 'receipt':
                return {}  # a 2xx whose body carries no goal ref
            raise CliError(UNREACHABLE, 'the APUQ server does not answer', 'nothing answers on the server socket',
                           ('server', 'status'))  # what call_owner raises when the reply times out
        return answer

    monkeypatch.setattr(client, 'call_owner', call_owner)


@pytest.mark.parametrize('failure', ['receipt', 'timeout'])
def test_say_failure_after_the_post_does_not_say_not_added(live, monkeypatch, capsys, failure):
    env, checks, tmp_path = live
    assert start(env, checks, 'chat', TURN1, '--id', 'c1').returncode == 0
    _after_send(monkeypatch, failure)
    code = cli_main(['conversation', 'say', 'chat', 'c1', TURN2, '--acceptance', checks])
    err = capsys.readouterr().err
    assert goals(tmp_path, 'chat') == [(1, TURN1), (2, TURN2)], 'the premise: the turn was stored before the failure'
    assert code == UNREACHABLE, 'an unconfirmed write is UNREACHABLE (7)'
    assert 'not added' not in err.replace('may not have been added', ''), 'the turn may be stored: never "not added"'
    assert 'error: the turn may not have been added' in err
    assert 'goal list chat' in err, 'the try line must say to inspect before retrying'


@pytest.mark.parametrize('failure', ['receipt', 'timeout'])
def test_start_first_turn_failure_after_the_post_does_not_say_not_added(live, monkeypatch, capsys, failure):
    env, checks, tmp_path = live
    _after_send(monkeypatch, failure)
    code = cli_main(['conversation', 'start', 'chat', TURN1, '--id', 'c1', '--acceptance', checks])
    err = capsys.readouterr().err
    assert goals(tmp_path, 'chat') == [(1, TURN1)], 'the premise: the first turn was stored before the failure'
    assert code == UNREACHABLE
    assert 'not added' not in err.replace('may not have been added', ''), 'never "not added" after the send'
    assert 'error: the first turn may not have been added' in err
    assert 'conversation say' not in err, 'the try line must not invite a duplicate turn'


def test_known_negative_server_refusal_before_storing_still_says_not_added(live):
    # KN: the server refuses before it stores anything (an unknown conversation, 404): "not added" is the truth.
    env, checks, tmp_path = live
    result = say(env, checks, 'chat', 'nope', TURN2)
    assert result.returncode == 3 and 'error: the turn was not added' in result.stderr
    assert 'may not have been added' not in result.stderr
    assert goals(tmp_path, 'chat') == [], 'nothing was stored'


# team-bagent N1 on #140: `conversation start|say` refuse a missing --acceptance (acceptance() above), so the help must
# not show it optional, and no example may omit it (an example run as printed is refused, exit 2).

def _bracketed(usage: str) -> list[str]:
    return re.findall(r"\[[^\[\]]*\]", usage)


def _missing_required(command) -> list[str]:
    """What a command's help gets wrong about --acceptance, for every command that registers it."""
    import argparse
    import shlex
    parser = argparse.ArgumentParser()
    command.add_args(parser)
    if not any("--acceptance" in action.option_strings for action in parser._actions):  # noqa: SLF001
        return []
    name = f"{command.noun} {command.verb}"
    bad = [f"{name}: usage shows {group}" for group in _bracketed(command.usage) if "--acceptance" in group]
    if "--acceptance FILE" not in re.sub(r"\[[^\[\]]*\]", "", command.usage):
        bad.append(f"{name}: usage does not name --acceptance FILE outside brackets")
    bad += [f"{name}: example without --acceptance: {example}" for example in command.examples
            if "--acceptance" not in shlex.split(example)]
    return bad


def test_acceptance_is_shown_required_wherever_it_is_required():
    from apuq.cli import tree
    from apuq.cli.goal import acceptance
    with pytest.raises(CliError) as refused:
        acceptance(None)  # the premise: a command taking --acceptance refuses its absence
    assert refused.value.because == "--acceptance FILE is required"
    takers = [c for c in tree.COMMANDS if "--acceptance" in c.usage]
    assert {(c.noun, c.verb) for c in takers} >= {("goal", "add"), ("conversation", "start"),
                                                   ("conversation", "say")}
    bad = [line for c in tree.COMMANDS for line in _missing_required(c)]
    assert not bad, "\n".join(bad)


def test_the_required_check_catches_an_optional_usage_and_a_bare_example():
    # Known-negative: a planted row with each defect is reported, once per defect.
    import dataclasses
    from apuq.cli import tree
    good = next(c for c in tree.COMMANDS if (c.noun, c.verb) == ("conversation", "say"))
    planted = dataclasses.replace(good, usage="conversation say Q ID TEXT [--acceptance FILE] [-q]",
                                  examples=("conversation say notes c-trip 'Hi'",
                                            "conversation say notes c-trip 'Hi' --acceptance checks.yaml"))
    assert _missing_required(planted) == [
        "conversation say: usage shows [--acceptance FILE]",
        "conversation say: usage does not name --acceptance FILE outside brackets",
        "conversation say: example without --acceptance: conversation say notes c-trip 'Hi'"]
