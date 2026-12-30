"""Q-T4 CSO B1: worker-lock policy must not strand an existing local server."""
import os
import sys

import pytest

from apuq.cli import local
from cli_harness import free_port, local_dir, run as run_cli, stop_server, user_env

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX server locks')


@pytest.mark.parametrize('kind', ['mode', 'hardlink'])
@pytest.mark.parametrize('state', ['live', 'stale'])
@pytest.mark.parametrize('verb', ['status', 'stop', 'start'])
def test_server_lock_compatibility(tmp_path, kind, state, verb):
    env = user_env(tmp_path)
    lock = local_dir(tmp_path) / 'server.lock'
    alias = tmp_path / 'lock-alias'
    port = str(free_port())
    try:
        started = run_cli(env, 'server', 'start', '--detach', '--port', port)
        assert started.returncode == 0, 'control server did not start'
        record = local.read_record(local_dir(tmp_path) / 'server.json')
        if state == 'stale':
            assert stop_server(env).returncode == 0, 'control server did not stop'
            local.publish_record(local_dir(tmp_path) / 'server.json', record)
        if kind == 'mode':
            lock.chmod(0o644)
        else:
            os.link(lock, alias)
        extra = ('--detach', '--port', port) if verb == 'start' else ()
        result = run_cli(env, 'server', verb, *extra)
        expected = 7 if state == 'stale' and verb == 'status' else 0
        assert result.returncode == expected, 'server lock changed the established exit code'
        if expected == 7:
            assert 'error: no APUQ server answers' in result.stderr
            assert 'try: apuq server start' in result.stderr
        else:
            assert 'error:' not in result.stderr, 'successful server command printed an error'
            if verb == 'stop':
                message = 'the APUQ server stopped' if state == 'live' else 'nothing to stop'
                assert message in result.stderr
            if verb == 'start' and state == 'live':
                assert 'an APUQ server is already running' in result.stderr
    finally:
        # Restore the fixture even at the unfixed head so its server remains stoppable.
        if lock.exists():
            lock.chmod(0o600)
        alias.unlink(missing_ok=True)
        stop_server(env)


def test_server_symlink_probe_headline(tmp_path):
    target = tmp_path / 'target'
    target.write_text('')
    lock = tmp_path / 'server.lock'
    lock.symlink_to(target)
    from apuq.cli.out import CliError
    with pytest.raises(CliError) as refused:
        local.lock_held(lock)
    assert 'the lock cannot be probed' in str(refused.value)
