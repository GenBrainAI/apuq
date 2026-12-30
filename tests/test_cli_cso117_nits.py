"""apuq #117 CSO r4 NITs (board seeds/cso/2026-12-03-apuq117-r4-cso.md), done in the follow-up as ruled.

N1: the shutdown deadline waits for a cleanup the main thread is already running, so the process never ends with
    server.json or server.sock left behind mid-cleanup.
N2: the forced end flushes stdout and stderr first, so server.log keeps the last lines.
N4: an ENOSPC on the token file's home binding is its own readable refusal (D2), and a keychain rotation whose
    digest write fails puts the previous keychain token back, or says it could not (D3).
N5: the state dir's missing parents are made 0700 (never 0777 minus umask), and a working directory that can be
    searched but not read (0311) does not hide a running server.
(N3 is in test_cli_cso117_r4.py: the D1 child imports the tree under test first.)"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX modes, locks and token-file rules')


def _user(monkeypatch, tmp_path, token_file: bool = True):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'apuq'))
    if token_file:
        monkeypatch.setenv('APU_TOKEN_FILE', str(tmp_path / 'owner.tok'))
    else:
        monkeypatch.delenv('APU_TOKEN_FILE', raising=False)


def _private_home(tmp_path) -> Path:
    home = tmp_path / 'apuq'
    home.mkdir(mode=0o700)
    local = home / 'local'
    local.mkdir(mode=0o700)
    return local


def _digest(local: Path) -> str:
    return json.loads((local / 'tokens.json').read_text())['identities']['owner']


class _Keychain:
    def __init__(self):
        self.entries, self.fail_sets_after = {}, None

    def get_password(self, service, account):
        return self.entries.get((service, account))

    def set_password(self, service, account, value):
        if self.fail_sets_after is not None:
            if self.fail_sets_after == 0:
                raise RuntimeError('injected keychain failure')
            self.fail_sets_after -= 1
        self.entries[(service, account)] = value


# N1 + N2 ------------------------------------------------------------------------------------------------------
def test_n1_the_deadline_waits_for_a_cleanup_already_running(monkeypatch):
    from apuq.cli import serverproc
    entered, finished, at_exit = threading.Event(), threading.Event(), []

    def slow_cleanup():
        entered.set()
        time.sleep(0.6)
        finished.set()
    once = serverproc._Once(slow_cleanup)
    monkeypatch.setattr(serverproc, '_hard_exit', lambda code: at_exit.append(finished.is_set()))
    main = threading.Thread(target=once)
    main.start()
    assert entered.wait(5), 'the main cleanup did not start'
    serverproc._end_after(0, once)
    deadline = time.monotonic() + 5
    while not at_exit and time.monotonic() < deadline:
        time.sleep(0.02)
    main.join(5)
    assert at_exit == [True], 'the forced end did not wait for the running cleanup'


def test_n1_control_the_cleanup_runs_once(monkeypatch):
    from apuq.cli import serverproc
    calls = []
    once = serverproc._Once(lambda: calls.append(1))
    once()
    once(wait=0.1)
    assert calls == [1], 'the cleanup ran more than once'


def test_n2_the_forced_end_flushes_stdout_and_stderr_first(monkeypatch):
    from apuq.cli import serverproc
    flushed, at_exit = [], []

    class Stream:
        def __init__(self, name):
            self.name = name

        def flush(self):
            flushed.append(self.name)

        def write(self, text):
            return len(text)
    monkeypatch.setattr(sys, 'stdout', Stream('stdout'))
    monkeypatch.setattr(sys, 'stderr', Stream('stderr'))
    monkeypatch.setattr(serverproc, '_hard_exit', lambda code: at_exit.append(sorted(flushed)))
    serverproc._end_after(0, serverproc._Once(lambda: None))
    deadline = time.monotonic() + 5
    while not at_exit and time.monotonic() < deadline:
        time.sleep(0.02)
    assert at_exit == [['stderr', 'stdout']], 'the forced end did not flush both streams before it ended'


# N4 -----------------------------------------------------------------------------------------------------------
def test_n4_d2_an_enospc_binding_write_is_its_own_refusal_and_leaves_no_binding(monkeypatch, tmp_path):
    from apuq.cli import secrets, server
    from apuq.cli.out import CliError
    _user(monkeypatch, tmp_path)
    local = _private_home(tmp_path)

    def full(fd, data, offset):
        raise OSError(errno.ENOSPC, 'No space left on device')
    monkeypatch.setattr(secrets.os, 'pwrite', full)
    with pytest.raises(CliError) as refused:
        server._store_owner(local, False)
    monkeypatch.undo()
    text = '\n'.join(refused.value.lines('apuq'))
    assert 'cannot be written' in text and secrets.SIDECAR_SUFFIX in text, 'ENOSPC on the binding was not named'
    assert 'the owner token was not stored' not in text, 'ENOSPC fell through to the generic store error'
    side = tmp_path / ('owner.tok' + secrets.SIDECAR_SUFFIX)
    assert not side.exists() or side.read_text() == '', 'ENOSPC left a partial home binding'


def _keychain_rotation(monkeypatch, tmp_path, fail_restore: bool):
    from apuq import tokens as tokens_mod
    from apuq.cli import secrets, server
    from apuq.cli.out import CliError
    keychain = _Keychain()
    monkeypatch.setattr(secrets, 'keychain', lambda: keychain)
    _user(monkeypatch, tmp_path, token_file=False)
    local = _private_home(tmp_path)
    server._store_owner(local, False)  # the old pair
    old = dict(keychain.entries)
    real_write = tokens_mod.write_identities

    def fail(*a, **k):
        raise OSError('injected digest-write failure')
    monkeypatch.setattr(tokens_mod, 'write_identities', fail)
    if fail_restore:
        keychain.fail_sets_after = 1  # the rotation's set succeeds, the rollback's set fails
    with pytest.raises(CliError) as error:
        server._store_owner(local, True)
    monkeypatch.setattr(tokens_mod, 'write_identities', real_write)
    keychain.fail_sets_after = None
    return keychain, old, local, error.value


def _paired(keychain, local) -> bool:
    (value,) = keychain.entries.values()
    return hashlib.sha256(value.encode()).hexdigest() == _digest(local)


def test_n4_d3_a_keychain_rotation_with_a_failed_digest_write_puts_the_old_token_back(monkeypatch, tmp_path):
    keychain, old, local, error = _keychain_rotation(monkeypatch, tmp_path, fail_restore=False)
    assert keychain.entries == old, 'the rollback did not put the previous keychain token back'
    assert _paired(keychain, local), 'a rolled-back keychain rotation broke the pair'
    assert 'previous owner token is kept' in '\n'.join(error.lines('apuq')), 'the kept token was not reported'


def test_n4_d3_a_failed_keychain_rollback_is_reported_and_the_next_start_repairs(monkeypatch, tmp_path):
    from apuq.cli import server
    keychain, old, local, error = _keychain_rotation(monkeypatch, tmp_path, fail_restore=True)
    text = '\n'.join(error.lines('apuq'))
    assert 'previous owner token is kept' not in text, 'a failed keychain rollback was reported as kept'
    assert keychain.entries != old, 'the injected rollback failure did not happen (instrument check)'
    server._store_owner(local, False)  # what the next `apuq server start` runs first
    assert _paired(keychain, local), 'the next start left the new keychain token paired with the old digest'


# N5 -----------------------------------------------------------------------------------------------------------
def test_n5_missing_parents_of_the_state_dir_are_made_0700_under_umask_000(monkeypatch, tmp_path):
    from apuq.cli import local
    from apuq.cli.out import CliError
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'x' / 'y' / 'apuq'))
    old = os.umask(0)
    try:
        try:
            local.local_dir(create=True)
        except CliError:
            pass  # the chain above tmp_path may be refused; the dirs made below it are what is checked
    finally:
        os.umask(old)
    for made in (tmp_path / 'x', tmp_path / 'x' / 'y', tmp_path / 'x' / 'y' / 'apuq'):
        assert made.is_dir(), f'{made.name} was not created'
        assert stat.S_IMODE(made.stat().st_mode) & 0o077 == 0, f'{made.name} was created open to others'


@pytest.mark.skipif(not hasattr(os, 'O_PATH'), reason='O_PATH is Linux-only; macOS keeps O_RDONLY')
def test_n5_an_unreadable_but_searchable_working_dir_still_reaches_the_state_dir(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod
    local = _private_home(tmp_path)
    blind = tmp_path / 'blind'
    blind.mkdir()
    blind.chmod(0o311)
    try:
        monkeypatch.chdir(blind)
        with local_mod.in_dir(local):
            assert os.path.samefile('.', local), 'in_dir did not enter the state dir'
        assert os.path.samefile('.', blind), 'in_dir did not restore the working dir'
    finally:
        monkeypatch.chdir(tmp_path)
        blind.chmod(0o700)


def test_n5_control_an_unsearchable_working_dir_is_still_a_readable_refusal(monkeypatch, tmp_path):
    from apuq.cli import local as local_mod
    from apuq.cli.out import CliError
    local = _private_home(tmp_path)
    shut = tmp_path / 'shut'
    shut.mkdir()
    keep = os.open('.', os.O_RDONLY)
    try:
        os.chdir(shut)
        shut.chmod(0o000)
        if os.access('.', os.X_OK):
            pytest.skip('this user ignores directory modes (root)')
        with pytest.raises(CliError) as refused:
            with local_mod.in_dir(local):
                pass
        assert 'cannot be opened' in '\n'.join(refused.value.lines('apuq')), 'the refusal does not name the cause'
    finally:
        shut.chmod(0o700)
        os.fchdir(keep)
        os.close(keep)
