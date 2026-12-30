"""task-f02323ef: `apuq server stop` on a fresh home is idempotent, never a traceback.

On main 8e4d7bd2 a user who runs `apuq server stop` before ever starting a server (no $APUQ_HOME, or an $APUQ_HOME
without `local/`) gets `FileNotFoundError` from `local.lifecycle` opening `local/lifecycle.lock`, exit 1. Stop must
answer as it does for a local dir with no server running (ceo ruling 2026-12-07): `no APUQ server is running; nothing
to stop` on stderr, exit 0, and create nothing. Control: `server status` on the same fresh home stays the exit-7
refusal (on main too)."""
import os
import sys

import pytest

from cli_harness import run as run_cli, user_env

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='the local server CLI is POSIX')

NO_SERVER = ['error: no APUQ server answers', 'because: no APUQ server is running', 'try: apuq server start']
NOTHING_TO_STOP = ['no APUQ server is running; nothing to stop']
EXPECTED = {'stop': (0, NOTHING_TO_STOP), 'status': (7, NO_SERVER)}


def _fresh(tmp_path, variant):
    env = user_env(tmp_path, token_file=False)
    if variant == 'no-apuq-home':
        del env['APUQ_HOME']  # the default under HOME, which has no .local/share/apuq
    else:
        os.mkdir(tmp_path / 'apuq', 0o700)  # $APUQ_HOME exists, local/ does not
    return env


def _tree(tmp_path):
    return sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob('*'))


@pytest.mark.parametrize('variant', ['no-apuq-home', 'apuq-home-without-local'])
@pytest.mark.parametrize('verb', ['stop', 'status'])
def test_fresh_home_server_command_answers_without_a_traceback(tmp_path, variant, verb):
    env = _fresh(tmp_path, variant)
    before = _tree(tmp_path)
    result = run_cli(env, 'server', verb)
    code, lines = EXPECTED[verb]
    traceback = 'Traceback' in result.stderr
    assert not traceback and result.returncode == code, f'server {verb} on a fresh home: rc {result.returncode}'
    assert result.stderr.splitlines() == lines and result.stdout == ''
    assert _tree(tmp_path) == before, f'server {verb} on a fresh home created state'
