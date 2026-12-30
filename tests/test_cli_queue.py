"""G101 T2b G01-G04: `apuq queue create | list` (HLD §3 row `queue create`, §5, §6; units/T2b.acceptance.md).

Each test starts a real local server with `apuq server start --detach` (T1) over the T2a store and runs the CLI
as the user. Every check carries its known-negative, and each test reads the store back where its reader reads it
(the server's `apuq.db` and `GET /queues`), not only the exit code.

Red at the Q-T2b base (T1 a2d606bd merged with T2a b45320d7): `queue` is not a command, so every `apuq queue ...`
exits 2 with no queue made."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import urllib.error
import urllib.request

import pytest

from cli_harness import free_port, local_dir, run, stop_server, user_env
from quiet_credentials import Secret
from test_queue_protocol import LEGACY_SQL

pytestmark = pytest.mark.skipif(__import__('sys').platform == 'win32', reason='POSIX lock and token-file rules')

OTHER = 'owner-b'  # a second bootstrap identity, as APUQ's own fixtures build them


def _start(env):
    """Start the user's server; call it inside the try whose finally runs stop_server(env), so a start that times
    out (subprocess.run kills the CLI, not its detached daemon) is still stopped (task-1406d24e)."""
    started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
    server_started = started.returncode == 0
    assert server_started, 'server start --detach did not exit 0'


@pytest.fixture
def server(tmp_path):
    env = user_env(tmp_path)
    try:
        _start(env)
        yield env
    finally:
        stop_server(env)


def _private_local(tmp_path):
    """The local dir as server start makes it (0700 down from APUQ_HOME), made first so a test can seed it."""
    (tmp_path / 'apuq').mkdir(mode=0o700)
    directory = local_dir(tmp_path)
    directory.mkdir(mode=0o700)
    return directory


def _queues(tmp_path) -> dict:
    """name -> (owner, protocol) read from the server's own store, read-only."""
    db = sqlite3.connect(f'file:{local_dir(tmp_path) / "apuq.db"}?mode=ro', uri=True)
    try:
        return {name: (owner, protocol) for name, owner, protocol in
                db.execute('SELECT name, owner, protocol FROM queues')}
    finally:
        db.close()


def _url(tmp_path) -> str:
    return json.loads((local_dir(tmp_path) / 'server.json').read_text())['url']


def _as_other(tmp_path, token, method, path, body=None):
    """``method path`` over the recorded TCP URL as the second bootstrap identity; the HTTP status only."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(_url(tmp_path) + path, data=data, method=method)
    request.add_header('Content-Type', 'application/json')
    request.add_unredirected_header('Authorization', 'Bearer ' + token)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def _lines(text):
    return [line.rstrip() for line in text.splitlines()]


def _table(stdout) -> dict:
    """The `queue list` table as name -> {column: value}, by the header's column names."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return {}
    header = lines[0].split()
    rows = {}
    for line in lines[1:]:
        fields = line.split()
        rows[fields[0]] = dict(zip(header, fields))
    return rows


def test_create_again_5_if_not_exists_0(tmp_path, server):
    env = server
    first = run(env, 'queue', 'create', 'stocks', '--protocol', 'goals')
    first_ok = first.returncode == 0
    assert first_ok, 'queue create on a new name did not exit 0'
    again = run(env, 'queue', 'create', 'stocks', '--protocol', 'goals')
    again_is_5 = again.returncode == 5  # known-negative: the same name again is a conflict, never a quiet 0
    assert again_is_5, 'queue create of an existing queue did not exit 5'
    err = _lines(again.stderr)
    has_error = any(line.startswith('error:') for line in err)
    assert has_error, 'the conflict printed no error: line'
    tries = [line for line in err if line.startswith('try: ')]
    try_names_flag = len(tries) == 1 and '--if-not-exists' in tries[0] and tries[0].startswith('try: apuq queue create')
    assert try_names_flag, 'the conflict has no single try: apuq queue create ... --if-not-exists line'
    no_data = again.stdout == ''
    assert no_data, 'the conflict wrote to stdout'
    tolerant = run(env, 'queue', 'create', 'stocks', '--protocol', 'goals', '--if-not-exists')
    tolerant_ok = tolerant.returncode == 0
    assert tolerant_ok, 'queue create --if-not-exists of your own queue with the same protocol did not exit 0'
    stored = _queues(tmp_path) == {'stocks': ('owner', 'goals')}
    assert stored, 'the store does not hold exactly one queue stocks, owner owner, protocol goals'


def test_create_protocol_conversation_and_default_goals(tmp_path, server):
    env = server
    made = run(env, 'queue', 'create', 'notes', '--protocol', 'conversation').returncode == 0
    assert made, 'queue create --protocol conversation did not exit 0'
    plain = run(env, 'queue', 'create', 'plain').returncode == 0
    assert plain, 'queue create without --protocol did not exit 0'
    bad = run(env, 'queue', 'create', 'odd', '--protocol', 'mixed')
    bad_is_2 = bad.returncode == 2  # known-negative: mixed is derived by migration only, never chosen
    assert bad_is_2, 'queue create --protocol mixed did not exit 2'
    stored = _queues(tmp_path) == {'notes': ('owner', 'conversation'), 'plain': ('owner', 'goals')}
    assert stored, 'the store does not hold notes=conversation and plain=goals (and no odd)'


def test_if_not_exists_other_owner_or_protocol_5(tmp_path):
    directory = _private_local(tmp_path)
    other = Secret(secrets.token_urlsafe(48))
    digest = hashlib.sha256(other.encode()).hexdigest()
    (directory / 'tokens.json').write_text(json.dumps({'version': 1, 'identities': {OTHER: digest}}))
    os.chmod(directory / 'tokens.json', 0o600)
    env = user_env(tmp_path)
    try:
        _start(env)
        made = _as_other(tmp_path, other, 'POST', '/queues', {'name': 'stocks', 'protocol': 'goals'}) == 201
        assert made, 'the second bootstrap identity could not create stocks over the API'
        theirs = run(env, 'queue', 'create', 'stocks', '--protocol', 'goals', '--if-not-exists')
        theirs_is_5 = theirs.returncode == 5
        assert theirs_is_5, "queue create --if-not-exists of another owner's queue did not exit 5"
        err = _lines(theirs.stderr)
        named = any('queue stocks exists or you have no rights to it' in line for line in err)
        assert named, 'the refusal does not say: queue stocks exists or you have no rights to it'
        tried = 'try: apuq queue list' in err
        assert tried, 'the refusal has no try: apuq queue list line'
        blind = OTHER not in theirs.stdout + theirs.stderr  # known-negative: the owner is never named (apuq #116 F1)
        assert blind, 'the refusal names the other owner'

        mine = run(env, 'queue', 'create', 'notes', '--protocol', 'conversation').returncode == 0
        assert mine, 'queue create notes --protocol conversation did not exit 0'
        same = run(env, 'queue', 'create', 'notes', '--protocol', 'conversation', '--if-not-exists')
        same_ok = same.returncode == 0  # the control: same owner, same protocol is 0
        assert same_ok, 'queue create --if-not-exists with the same protocol did not exit 0'
        differ = run(env, 'queue', 'create', 'notes', '--protocol', 'goals', '--if-not-exists')
        differ_is_5 = differ.returncode == 5
        assert differ_is_5, 'queue create --if-not-exists with another protocol did not exit 5'
        names_protocol = 'conversation' in differ.stderr
        assert names_protocol, 'the protocol refusal does not name the queue protocol conversation'

        stored = _queues(tmp_path) == {'stocks': (OTHER, 'goals'), 'notes': ('owner', 'conversation')}
        assert stored, 'the store changed: stocks must stay owner-b/goals and notes owner/conversation'
    finally:
        stop_server(env)


def test_list_q_ids_only(tmp_path, server):
    env = server
    empty = run(env, 'queue', 'list', '-q')
    empty_ok = empty.returncode == 0 and empty.stdout == ''  # known-negative: no queue, no line
    assert empty_ok, 'queue list -q on a server with no queues is not exit 0 with empty stdout'
    made = run(env, 'queue', 'create', 'stocks', '--protocol', 'goals').returncode == 0
    assert made, 'queue create stocks did not exit 0'
    ids = run(env, 'queue', 'list', '-q')
    ids_ok = ids.returncode == 0 and ids.stdout == 'stocks\n'
    assert ids_ok, 'queue list -q did not print exactly stocks and a newline'
    table = run(env, 'queue', 'list')
    table_ok = table.returncode == 0
    assert table_ok, 'queue list did not exit 0'
    header = table.stdout.splitlines()[0].split() if table.stdout.strip() else []
    columns = {'owner', 'protocol', 'my_rights'} <= set(header)
    assert columns, 'the queue list header lacks owner, protocol and my_rights'
    row = _table(table.stdout).get('stocks', {})
    row_ok = row.get('owner') == 'owner' and row.get('protocol') == 'goals'
    assert row_ok, 'queue list has no stocks row with owner owner and protocol goals'


def test_list_migrated_store_shows_mixed(tmp_path):
    directory = _private_local(tmp_path)
    db = sqlite3.connect(directory / 'apuq.db')
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(LEGACY_SQL)
    finally:
        db.close()
    os.chmod(directory / 'apuq.db', 0o600)
    env = user_env(tmp_path)
    try:
        _start(env)
        listed = run(env, 'queue', 'list')
        listed_ok = listed.returncode == 0
        assert listed_ok, 'queue list over a migrated store did not exit 0'
        protocols = {name: row.get('protocol') for name, row in _table(listed.stdout).items()}
        expected = protocols == {'g': 'goals', 'c': 'conversation', 'm': 'mixed', 'e': 'goals'}
        assert expected, 'queue list does not show g goals, c conversation, m mixed, e goals'
        derived = {name: p for name, (_, p) in _queues(tmp_path).items()} == {
            'g': 'goals', 'c': 'conversation', 'm': 'mixed', 'e': 'goals'}
        assert derived, 'the migrated store does not hold the derived protocols'
    finally:
        stop_server(env)


def test_queue_no_server_exit_7(tmp_path):
    env = user_env(tmp_path)
    for args in (('queue', 'list'), ('queue', 'create', 'stocks')):
        result = run(env, *args)
        unreachable = result.returncode == 7 and 'try: apuq server start' in _lines(result.stderr)
        assert unreachable, 'a queue command with no server did not exit 7 with try: apuq server start'


def test_if_not_exists_granted_other_owner_is_blind(tmp_path):
    """CSO NIT-1 on Q-T2b 57eeb178 (the reader's probe P1, adopted): a queue of another owner that you CAN view
    (granted), with the SAME protocol, is exit 5 and the same blind refusal as one you cannot see. The other-owner
    test above is refused by the server's 403 before the owner check (cli/queue.py `_check_existing`) runs; here the
    GET succeeds, so only the owner check stands between this and exit 0."""
    directory = _private_local(tmp_path)
    other = Secret(secrets.token_urlsafe(48))
    digest = hashlib.sha256(other.encode()).hexdigest()
    (directory / 'tokens.json').write_text(json.dumps({'version': 1, 'identities': {OTHER: digest}}))
    os.chmod(directory / 'tokens.json', 0o600)
    env = user_env(tmp_path)
    try:
        _start(env)
        for status, path, body in ((201, '/queues', {'name': 'seen', 'protocol': 'conversation'}),
                                   (201, '/queues/seen/grants', {'principal': 'owner', 'right': 'view'}),
                                   (201, '/queues', {'name': 'hidden', 'protocol': 'conversation'})):
            done = _as_other(tmp_path, other, 'POST', path, body) == status
            assert done, f'the second bootstrap identity could not POST {path}'
        same = run(env, 'queue', 'create', 'seen', '--protocol', 'conversation', '--if-not-exists')
        other_proto = run(env, 'queue', 'create', 'seen', '--protocol', 'goals', '--if-not-exists')
        hidden = run(env, 'queue', 'create', 'hidden', '--protocol', 'goals', '--if-not-exists')
        refused = (same.returncode, other_proto.returncode, hidden.returncode) == (5, 5, 5)
        assert refused, ('--if-not-exists on a granted queue of another owner was not 5 '
                         f'(same protocol {same.returncode}, other protocol {other_proto.returncode}, '
                         f'ungranted {hidden.returncode})')
        for result in (same, other_proto, hidden):
            blind = OTHER not in result.stdout + result.stderr and 'conversation' not in result.stderr
            assert blind, "the refusal names the other owner or the other queue's protocol"
            quiet = result.stdout == ''
            assert quiet, 'a refusal printed on stdout'
        alike = other_proto.stderr.replace('seen', 'Q') == hidden.stderr.replace('hidden', 'Q')
        assert alike, 'the refusal for a granted queue differs from the one for a queue you cannot see'
        owner = (tmp_path / 'owner.tok').read_text().strip()
        text = ''.join(r.stdout + r.stderr for r in (same, other_proto, hidden))
        no_token = len(owner) >= 48 and owner not in text and str(other) not in text
        assert no_token, 'a token reached the output'
        stored = _queues(tmp_path) == {'seen': (OTHER, 'conversation'), 'hidden': (OTHER, 'conversation')}
        assert stored, 'the store changed: a refused --if-not-exists created or altered a queue'
    finally:
        stop_server(env)


# CSO NIT-Q1 on ab0b1225: ASCII controls alone let a filter narrowed to ASCII pass; U+2028 and U+0085 also split
# str.splitlines, and U+202E reorders the terminal line.
EVIL = 'x\x1b[31mred\nfake\rz\x07\u2028ls\x85nl\u202ertl'


def test_list_cells_filter_control_characters(tmp_path):
    """CSO NIT-2 on Q-T2b 57eeb178: a migrated legacy queue name is not revalidated, so a cell from the server can
    hold an escape, a newline or a carriage return. `queue list` and `-q` print no control character, and `-q`
    keeps one name per line."""
    directory = _private_local(tmp_path)
    db = sqlite3.connect(directory / 'apuq.db')
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript(LEGACY_SQL)
        db.execute("INSERT INTO queues VALUES(?, 'owner', '', NULL, 3)", (EVIL,))
        db.commit()
    finally:
        db.close()
    os.chmod(directory / 'apuq.db', 0o600)
    env = user_env(tmp_path)
    try:
        _start(env)
        for args in (('queue', 'list', '-q'), ('queue', 'list')):
            listed = run(env, *args)
            ok = listed.returncode == 0
            assert ok, f'{" ".join(args)} over a store with a control-character name did not exit 0'
            controls = [c for c in listed.stdout if not c.isprintable() and c != '\n']
            assert not controls, f'{" ".join(args)} printed control characters {controls!r}'
        ids = run(env, 'queue', 'list', '-q').stdout.splitlines()
        held = EVIL in _queues(tmp_path)  # known-negative, read after the list migrated the store
        assert held, 'the migrated store does not hold the control-character name, so this test proves nothing'
        one_per_line = len(ids) == 5 and {'g', 'c', 'm', 'e'} <= set(ids)
        assert one_per_line, f'queue list -q is not one name per line for 5 queues: {ids!r}'
    finally:
        stop_server(env)


def test_list_malformed_answer_exit_7(tmp_path, monkeypatch, capsys):
    """CSO NIT-3 on Q-T2b 57eeb178: a server answer to GET /queues with no `queues` list is a server fault, exit 7
    (UNREACHABLE, as a 5xx is in out.exit_for_status), not 1."""
    import argparse
    from apuq.cli import client, queue
    from apuq.cli.out import UNREACHABLE, CliError
    monkeypatch.setattr(queue, '_owner', lambda: (tmp_path, 'not-a-token'))
    answers = []
    monkeypatch.setattr(client, 'call_owner', lambda *a, **k: answers.pop(0))
    answers.append({'queues': []})  # the control: a well-formed empty list is exit 0
    control = queue.list_(argparse.Namespace(quiet=True)) == 0
    assert control, 'a well-formed empty queue list was not exit 0'
    for bad in ({}, {'queues': 'stocks'}, ['stocks']):
        answers.append(bad)
        with pytest.raises(CliError) as caught:
            queue.list_(argparse.Namespace(quiet=True))
        fault = caught.value.code == UNREACHABLE
        assert fault, f'a malformed queue list answer {bad!r} exited {caught.value.code}, not 7'


@pytest.mark.parametrize('rights', [[1], 'view', [None], {'view': 1}, [['view']], True, [True], 'CANARY' * 700],
                         ids=['int-entry', 'string', 'none-entry', 'dict', 'nested-list', 'bool', 'bool-entry', 'long-string'])
def test_list_malformed_rights_exit_7(tmp_path, monkeypatch, rights):
    """CSO NIT-Q2 on ab0b1225: a queue entry whose my_rights is not a list of strings is a malformed answer, exit 7.
    Before, [1] raised an uncaught TypeError and "view" printed v,i,e,w."""
    import argparse
    from apuq.cli import client, queue
    from apuq.cli.out import UNREACHABLE, CliError
    monkeypatch.setattr(queue, '_owner', lambda: (tmp_path, 'not-a-token'))
    answers = [{'queues': [{'name': 'q', 'owner': 'o', 'protocol': 'goals', 'my_rights': ['view', 'claim']}]}]
    monkeypatch.setattr(client, 'call_owner', lambda *a, **k: answers.pop(0))
    control = queue.list_(argparse.Namespace(quiet=True)) == 0  # the control: well-formed rights list
    assert control, 'a well-formed rights list was not exit 0'
    answers.append({'queues': [{'name': 'q', 'owner': 'o', 'protocol': 'goals', 'my_rights': rights}]})
    with pytest.raises(CliError) as caught:
        queue.list_(argparse.Namespace(quiet=True))
    fault = caught.value.code == UNREACHABLE
    assert fault, f'my_rights {rights!r:.80} exited {caught.value.code}, not 7'
    echoed = 'CANARY' in repr(caught.value) + repr(caught.value.args) + str(vars(caught.value))
    assert not echoed, 'the malformed my_rights value was echoed in the refusal'  # CSO NIT-Q5 on a206b4f2
