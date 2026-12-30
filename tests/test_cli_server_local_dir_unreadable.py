"""task-60303935: a local/ state dir the user cannot read, write and search is refused, never a
traceback.

On main 8e4d7bd2, with `$APUQ_HOME/local` at mode 000, `apuq server stop` and `server start` raise PermissionError
from `local.lifecycle` opening `local/lifecycle.lock` (rc 1), and `server status` misreports it as a refused
server record. Each must be the state-directory refusal that `local_dir` already gives a dir with the wrong owner or
mode: exit 4 (AUTH: rights on the state the CLI needs, HLD §6), `try: chmod 700 <dir>`. Nothing is chmod-ed or
created. KN: the same verbs on a normal 0700 local/ keep their answers."""
import os
import stat
import sys

import pytest

from apuq.cli import local as state
from cli_harness import free_port, run as run_cli, user_env

pytestmark = [pytest.mark.skipif(sys.platform == 'win32', reason='POSIX modes'),
              pytest.mark.skipif(hasattr(os, 'geteuid') and os.geteuid() == 0, reason='root ignores the mode bits')]


def _home(tmp_path, mode):
    env = user_env(tmp_path, token_file=False)
    local = tmp_path / 'apuq' / 'local'
    local.mkdir(parents=True, mode=0o700)
    (tmp_path / 'apuq').chmod(0o700)
    local.chmod(mode)
    return env, local


def _because(mode):
    """In a user namespace (a rootless container) the owner is proven by opening the dir, which a dir its owner cannot
    read refuses: the same refusal, with that reason."""
    if state._kernel_proof(state._user_namespace()) and not mode & 0o400:
        return state.NOT_PROVEN
    return 'not readable, writable and searchable by you'


def _argv(verb):
    return ('server', verb, '--detach', '--port', str(free_port())) if verb == 'start' else ('server', verb)


@pytest.mark.parametrize('mode', [0o000, 0o500, 0o300])
@pytest.mark.parametrize('verb', ['start', 'stop', 'status'])
def test_unusable_local_dir_is_the_state_directory_refusal(tmp_path, mode, verb):
    env, local = _home(tmp_path, mode)
    try:
        result = run_cli(env, *_argv(verb))
        after = stat.S_IMODE(os.lstat(local).st_mode)
    finally:
        local.chmod(0o700)  # let tmp_path cleanup in
    created = sorted(p.name for p in local.iterdir())
    traceback = 'Traceback' in result.stderr
    assert not traceback and result.returncode == 4, f'server {verb} on a mode {mode:03o} local/: rc {result.returncode}'
    lines = result.stderr.splitlines()
    assert lines[0] == 'error: the APUQ state directory is refused', lines
    assert lines[1].startswith('because: ') and _because(mode) in lines[1], lines
    assert lines[2] == f"try: chmod 700 '{local}' (it must be yours)", lines
    assert result.stdout == ''
    assert after == mode, f'server {verb} changed the mode of local/ to {after:03o}'
    assert created == [], f'server {verb} created {created} in an unusable local/'


@pytest.mark.parametrize('verb, code', [('stop', 0), ('status', 7)])
def test_kn_a_normal_local_dir_keeps_its_answer(tmp_path, verb, code):
    env, _ = _home(tmp_path, 0o700)
    result = run_cli(env, 'server', verb)
    assert result.returncode == code and 'Traceback' not in result.stderr and 'refused' not in result.stderr
