"""Q-T4: selected credentials reach the real server; file storage stays private."""
import os
import stat
from pathlib import Path

import pytest

from apuq.cli import client, local, secrets
from apuq.cli.out import CliError
from test_goal_source_batch import ok
from cli_harness import free_port, run as run_cli, stop_server, user_env


@pytest.fixture
def live(tmp_path, monkeypatch):
    env = user_env(tmp_path)
    for key in ('HOME', 'APUQ_HOME', 'APU_TOKEN_FILE'):
        monkeypatch.setenv(key, env[key])
    try:
        started = run_cli(env, 'server', 'start', '--detach', '--port', str(free_port()))
        assert started.returncode == 0, 'server did not start'
        assert run_cli(env, 'queue', 'create', 'stocks').returncode == 0
        yield env
    finally:
        stop_server(env)


def test_worker_identity_add_exit_4_one_refusal_row(live, tmp_path):
    client.issue_worker('stocks', 'stocks-w1')
    checks = tmp_path / 'checks.yaml'
    checks.write_text('- check: positive\n- check: negative\n  known_negative: true\n')
    result = run_cli(live, 'goal', 'add', 'stocks', 'x', '--acceptance', str(checks), '--identity', 'stocks-w1')
    assert result.returncode == 4, 'worker enqueue did not refuse'
    assert 'stocks-w1 has role worker (view, run); adding a goal needs write' in result.stderr
    directory = local.local_dir()
    rows = client.call_owner(directory, '/queues/stocks/refusals', token=secrets.read_token())
    rows = rows['refusals']
    matching = [r for r in rows if r.get('identity') == 'stocks-w1' and r.get('op') == 'enqueue']
    assert len(matching) == 1, 'enqueue refusal must be recorded exactly once'
    assert matching[0]['code'] == 403 and matching[0]['reason'] == 'missing_grant'
    allowed = run_cli(live, 'goal', 'list', 'stocks', '--identity', 'stocks-w1')
    assert allowed.returncode == 0, 'worker cannot view its queue'
    for token in (secrets.read_token(), secrets.read_token('stocks-w1')):
        ok(token.reveal() not in result.stdout + result.stderr + allowed.stdout + allowed.stderr)
        token_path = Path(live['APU_TOKEN_FILE'])
        if token.reveal() != secrets.read_token().reveal():
            token_path = token_path.with_name(token_path.name + '.stocks-w1')
        ok(token.reveal() in token_path.read_text())


def test_unknown_identity_exit_4(live):
    result = run_cli(live, 'goal', 'list', 'stocks', '--identity', 'nobody')
    assert result.returncode == 4
    assert 'try: check the selected identity and its stored credential' in result.stderr


@pytest.mark.parametrize('args', [('queue', 'list'), ('queue', 'create', 'other'), ('goal', 'list', 'stocks')])
def test_identity_flag_on_queue_half(live, args):
    result = run_cli(live, *args, '--identity', 'owner')
    assert result.returncode == 0


def test_worker_store_replace_and_binding(tmp_path, monkeypatch):
    monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner'))
    directory = tmp_path / 'home'
    first, second = secrets.new_token(), secrets.new_token()
    secrets.store_worker_token('stocks-w1', first, directory)
    path = tmp_path / 'owner.stocks-w1'
    inode = path.stat().st_ino
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    ok(secrets.read_token('stocks-w1', directory).reveal() == first.reveal())
    secrets.store_worker_token('stocks-w1', second, directory)
    assert path.stat().st_ino != inode
    ok(secrets.read_token('stocks-w1', directory).reveal() == second.reveal())
    with pytest.raises(CliError):
        secrets.read_token('stocks-w1', tmp_path / 'another-home')
    with pytest.raises(CliError):
        secrets.store_worker_token('stocks-w1', first, tmp_path / 'another-home')


@pytest.mark.parametrize('bad', ['../outside', 'x/y', 'owner', '.', '..', 'a'*64])
def test_worker_store_refuses_unsafe_identity(tmp_path, monkeypatch, bad):
    monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner'))
    with pytest.raises(CliError):
        secrets.store_worker_token(bad, secrets.new_token(), tmp_path / 'home')
    assert list(tmp_path.iterdir()) == []


def test_worker_store_symlink_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner'))
    path, victim = tmp_path / 'owner.stocks-w1', tmp_path / 'victim'
    victim.write_text('untouched')
    path.symlink_to(victim)
    with pytest.raises(CliError):
        secrets.store_worker_token('stocks-w1', secrets.new_token(), tmp_path / 'home')
    assert victim.read_text() == 'untouched'
    path.unlink()
    path.write_text('A' * 64)
    path.chmod(0o644)
    with pytest.raises(CliError):
        secrets.store_worker_token('stocks-w1', secrets.new_token(), tmp_path / 'home')
    assert path.read_text() == 'A' * 64


def test_reissue_revokes_previous_token(live):
    client.issue_worker('stocks', 'stocks-w1')
    old = secrets.read_token('stocks-w1')
    client.issue_worker('stocks', 'stocks-w1')
    directory = local.local_dir()
    ok(secrets.read_token('stocks-w1').reveal() != old.reveal())
    with pytest.raises(CliError) as refused:
        client.call_owner(directory, '/queues/stocks', token=old)
    assert refused.value.code == 4
    assert client.call_owner(directory, '/queues/stocks', token=secrets.read_token('stocks-w1'))['name'] == 'stocks'


def test_worker_keychain_reissue(tmp_path, monkeypatch):
    class Keychain:
        def __init__(self):
            self.values = {}

        def set_password(self, service, account, value):
            self.values[service, account] = secrets.Secret(value)

        def get_password(self, service, account):
            value = self.values.get((service, account))
            return value.reveal() if value else None

    backend = Keychain()
    monkeypatch.setattr(secrets, 'owner_source', lambda: ('keychain', backend))
    first, second = secrets.new_token(), secrets.new_token()
    secrets.store_worker_token('stocks-w1', first, tmp_path)
    ok(secrets.read_token('stocks-w1', tmp_path).reveal() == first.reveal())
    secrets.store_worker_token('stocks-w1', second, tmp_path)
    ok(secrets.read_token('stocks-w1', tmp_path).reveal() == second.reveal())
    with pytest.raises(CliError):
        secrets.read_token('stocks-w1', tmp_path / 'other')


def test_worker_store_failure_revokes_new_issue(live, monkeypatch):
    def refused(*args, **kwargs):
        raise CliError(4, 'store refused', 'fixture store failure')

    monkeypatch.setattr(secrets, 'store_worker_token', refused)
    with pytest.raises(CliError):
        client.issue_worker('stocks', 'stocks-w1')
    rows = client.call_owner(local.local_dir(), '/queues/stocks/credentials', token=secrets.read_token())
    assert rows['credentials'], 'the negative did not reach credential issue'
    assert all(row['revoked'] for row in rows['credentials']), 'failed store left an active credential'
