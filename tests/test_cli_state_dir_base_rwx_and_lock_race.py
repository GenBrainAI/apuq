"""task-e9e72bf7.

(1) The owner rwx rule of ``_dir_problem`` also covers the ``$APUQ_HOME`` base. That is intended: the CLI writes into
the base (``local_dir(create=True)`` makes ``local/`` there and ``worker_dir(create=True)`` makes ``workers/``), so a
base the owner cannot write would fail later instead of being refused up front. This test pins it: base 0500 with a
normal 0700 ``local/`` is the state-directory refusal, rc 4, naming the base and its mode, for the read-only verbs
too. Known-negative: the same verbs on a 0700 base keep their answers (0/7/7); relaxing the base rule to owner r-x
turns the pin red.

(2) ``lifecycle()`` opens ``lifecycle.lock`` after ``local_dir`` checked the directory. If the owner removes the rights
in between, the open raised PermissionError and the CLI printed a traceback. It must be the same state-directory
refusal. The race is made real by chmod-ing the checked directory before ``lifecycle`` opens the lock."""
import os
import stat
import sys

import pytest

from cli_harness import run as run_cli, user_env

pytestmark = [pytest.mark.skipif(sys.platform == 'win32', reason='POSIX modes'),
              pytest.mark.skipif(hasattr(os, 'geteuid') and os.geteuid() == 0, reason='root ignores the mode bits')]

VERBS = {'stop': (('server', 'stop'), 0), 'status': (('server', 'status'), 7), 'queue-list': (('queue', 'list'), 7)}


def _home(tmp_path, base_mode):
    env = user_env(tmp_path, token_file=False)
    base = tmp_path / 'apuq'
    (base / 'local').mkdir(parents=True, mode=0o700)
    base.chmod(base_mode)
    return env, base


@pytest.mark.parametrize('verb', sorted(VERBS))
def test_base_without_owner_write_is_the_state_directory_refusal(tmp_path, verb):
    env, base = _home(tmp_path, 0o500)
    try:
        result = run_cli(env, *VERBS[verb][0])
        after = stat.S_IMODE(os.lstat(base).st_mode)
    finally:
        base.chmod(0o700)
    assert 'Traceback' not in result.stderr and result.returncode == 4, (verb, result.returncode, result.stderr)
    lines = result.stderr.splitlines()
    assert lines[0] == 'error: the APUQ state directory is refused', lines
    assert lines[1] == f"because: '{base}' is not readable, writable and searchable by you (mode 500)", lines
    assert lines[2] == f"try: chmod 700 '{base}' (it must be yours)", lines
    assert result.stdout == ''
    assert after == 0o500, f'{verb} changed the base mode to {after:03o}'
    assert sorted(p.name for p in base.iterdir()) == ['local'], f'{verb} created state in a refused base'


@pytest.mark.parametrize('verb', sorted(VERBS))
def test_kn_a_normal_base_keeps_its_answer(tmp_path, verb):
    env, _ = _home(tmp_path, 0o700)
    argv, code = VERBS[verb]
    result = run_cli(env, *argv)
    assert result.returncode == code and 'Traceback' not in result.stderr and 'refused' not in result.stderr, (
        verb, result.returncode, result.stderr)


@pytest.mark.parametrize('mode', [0o500, 0o100, 0o000])
def test_lifecycle_rights_removed_after_the_check_is_the_refusal(monkeypatch, tmp_path, mode):
    from apuq.cli import local
    from apuq.cli.out import CliError
    monkeypatch.setenv(local.HOME_ENV, str(tmp_path / 'apuq'))
    directory = local.local_dir(create=True)  # checked: 0700 and ours
    directory.chmod(mode)  # the owner removes the rights between the check and the open
    try:
        with pytest.raises(CliError) as caught:
            with local.lifecycle(directory):
                pass
    finally:
        directory.chmod(0o700)
    err = caught.value
    assert err.code == local.AUTH, err.code
    assert err.what == 'the APUQ state directory is refused', err.what
    problem = f'is not readable, writable and searchable by you (mode {mode:03o})'
    if local._kernel_proof(local._user_namespace()) and not mode & 0o400:
        problem = local.NOT_PROVEN  # a rootless container: the owner is proven by an open, which this mode refuses
    assert err.because == f"'{directory}' {problem}", err.because
    assert err.try_ == f"chmod 700 '{directory}' (it must be yours)", err.try_
    assert sorted(p.name for p in directory.iterdir()) == [], 'lifecycle created a file in the refused dir'


def test_kn_lifecycle_on_a_usable_directory_takes_the_lock(monkeypatch, tmp_path):
    from apuq.cli import local
    monkeypatch.setenv(local.HOME_ENV, str(tmp_path / 'apuq'))
    directory = local.local_dir(create=True)
    with local.lifecycle(directory):
        assert (directory / 'lifecycle.lock').is_file()
