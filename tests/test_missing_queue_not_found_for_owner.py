"""The local owner asking for a queue it does not have is told "no queue named Q" (exit 3, try: queue list).

The server stays existence-blind (audit F2: a caller without a grant gets the same missing grant for a
missing and an existing queue). The CLI decides from the owner's OWN queue list: when the owner identity
is refused on Q and Q is not among the queues the owner can see, it says so. That list only shows what the
owner already sees, so nothing is probed. Any other identity (a worker) keeps the server's missing grant.
"""
import pytest

from apuq.cli import client
from cli_harness import free_port, run as run_cli, stop_server, user_env


@pytest.fixture
def live(tmp_path, monkeypatch):
    env = user_env(tmp_path)
    for key in ('HOME', 'APUQ_HOME', 'APU_TOKEN_FILE'):
        monkeypatch.setenv(key, env[key])
    try:
        assert run_cli(env, 'server', 'start', '--detach', '--port', str(free_port())).returncode == 0
        assert run_cli(env, 'queue', 'create', 'stocks').returncode == 0
        client.issue_worker('stocks', 'stocks-w1')
        yield env
    finally:
        stop_server(env)


@pytest.mark.parametrize('args', [('goal', 'result', 'nosuch:1'), ('goal', 'list', 'nosuch')])
def test_owner_is_told_the_queue_does_not_exist(live, args):
    result = run_cli(live, *args)
    assert result.returncode == 3, result.stderr
    assert 'because: no queue named nosuch\n' in result.stderr, result.stderr
    assert 'try: apuq queue list' in result.stderr
    assert 'missing grant' not in result.stderr


@pytest.mark.parametrize('args', [('goal', 'result', 'nosuch:1'), ('goal', 'list', 'nosuch')])
def test_known_negative_a_worker_keeps_the_missing_grant(live, args):
    result = run_cli(live, *args, '--identity', 'stocks-w1')
    assert result.returncode == 4, result.stderr
    assert 'missing grant: view on nosuch for stocks-w1' in result.stderr
    assert 'no queue named' not in result.stderr


def test_control_the_owner_on_an_existing_queue_is_unchanged(live):
    result = run_cli(live, 'goal', 'list', 'stocks')
    assert result.returncode == 0, result.stderr
