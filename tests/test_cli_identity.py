"""G101 T1 G03, G04, G05, G08: where the owner token lives (HLD §4).

On e3720eeb each fails: there is no `server` command and no `apuq.cli.secrets` module."""

from __future__ import annotations

import os
import stat

import pytest

from cli_harness import free_port, local_dir, run, stop_server, user_env

pytestmark = pytest.mark.skipif(__import__('sys').platform == 'win32', reason='POSIX lock and token-file rules')
FAIL_BACKEND = 'keyring.backends.fail.Keyring'


def _refused_naming(result, text: str) -> bool:
    return result.returncode == 4 and any(text in line for line in result.stderr.splitlines()
                                          if line.startswith('because:'))


def test_no_keychain_no_token_file_exit_4(tmp_path):
    env = user_env(tmp_path, token_file=False, PYTHON_KEYRING_BACKEND=FAIL_BACKEND)
    result = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
    lines = result.stderr.splitlines()
    assert result.returncode == 4, 'no keychain and no APU_TOKEN_FILE did not exit 4'
    assert 'because: no OS keychain is available' in lines, 'no because: line naming the keychain'
    assert 'try: set APU_TOKEN_FILE to a 0600 file' in lines, 'no try: line naming APU_TOKEN_FILE'
    assert not (local_dir(tmp_path) / 'tokens.json').exists(), 'a digest was written with no place for the token'


def test_plaintext_backend_is_no_keychain(monkeypatch):
    import keyring
    from keyring.backend import KeyringBackend
    from keyring.backends.chainer import ChainerBackend

    from apuq.cli import secrets
    from apuq.cli.out import CliError

    class PlaintextKeyring(KeyringBackend):  # the shape of keyrings.alt.file.PlaintextKeyring
        priority = 1

        def get_password(self, service, username):
            raise AssertionError('a plaintext backend was read')

        def set_password(self, service, username, password):
            raise AssertionError('a plaintext backend was written')

        def delete_password(self, service, username):
            raise AssertionError('a plaintext backend was changed')

    monkeypatch.delenv('APU_TOKEN_FILE', raising=False)
    monkeypatch.setattr(secrets, 'BUILTIN_BACKENDS', {})  # no built-in one here, also where this machine has a keychain
    for backend in (PlaintextKeyring(), ChainerBackend()):
        monkeypatch.setattr(keyring, 'get_keyring', lambda backend=backend: backend)
        assert secrets.keychain() is None, 'a plaintext backend or an empty chainer counted as a keychain'
        with pytest.raises(CliError) as refused:
            secrets.owner_source()
        assert refused.value.code == 4 and refused.value.because == 'no OS keychain is available', \
            'a plaintext backend did not refuse as no keychain'


def test_reset_owner_on_running_server_exit_5(tmp_path):
    env = user_env(tmp_path)
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
        assert started.returncode == 0, 'server start --detach did not exit 0'
        token_file, tokens = tmp_path / 'owner.tok', local_dir(tmp_path) / 'tokens.json'
        before = token_file.read_bytes(), tokens.read_bytes()
        reset = run(env, 'server', 'start', '--reset-owner')
        assert reset.returncode == 5, '--reset-owner on a running server did not exit 5'
        assert 'try: apuq server stop' in reset.stderr.splitlines(), 'no try: line naming server stop'
        assert (token_file.read_bytes(), tokens.read_bytes()) == before, '--reset-owner changed the token or digest'
    finally:
        stop_server(env)


def test_token_file_0644_exit_4(tmp_path):
    token_file = tmp_path / 'owner.tok'
    token_file.write_text('A' * 64 + '\n')
    token_file.chmod(0o644)
    result = run(user_env(tmp_path), 'server', 'start', '--detach', '--port', str(free_port()))
    assert _refused_naming(result, str(token_file)), 'a 0644 token file did not exit 4 naming its path'
    assert not (local_dir(tmp_path) / 'tokens.json').exists(), 'a digest was written for a refused token file'


def test_token_file_missing_created_0600(tmp_path):
    env, token_file = user_env(tmp_path), tmp_path / 'owner.tok'
    assert not token_file.exists()
    try:
        started = run(env, 'server', 'start', '--detach', '--port', str(free_port()))
        assert started.returncode == 0, 'server start with a missing APU_TOKEN_FILE did not exit 0'
        st = os.lstat(token_file)
        assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600, 'the token file is not a 0600 file'
        assert len(token_file.read_text().strip()) == 64, 'the token file does not hold a 64-character token'
        assert run(env, 'server', 'status').returncode == 0, 'the server did not start'
    finally:
        stop_server(env)


def test_token_file_symlink_exit_4(tmp_path):
    target, link = tmp_path / 'real.tok', tmp_path / 'owner.tok'
    target.write_text('B' * 64 + '\n')
    target.chmod(0o600)
    link.symlink_to(target)
    before = target.read_bytes()
    result = run(user_env(tmp_path), 'server', 'start', '--detach', '--port', str(free_port()))
    assert _refused_naming(result, str(link)), 'a symlinked token file did not exit 4 naming its path'
    assert target.read_bytes() == before and stat.S_IMODE(target.stat().st_mode) == 0o600, 'the link target changed'


def test_windows_token_file_refused(tmp_path, monkeypatch):
    from apuq.cli import secrets
    from apuq.cli.out import CliError

    token_file = tmp_path / 'owner.tok'
    token_file.write_text('C' * 64 + '\n')
    token_file.chmod(0o600)
    monkeypatch.setenv('APU_TOKEN_FILE', str(token_file))
    monkeypatch.setattr(secrets.sys, 'platform', 'win32')
    opened = []
    real_open = os.open
    monkeypatch.setattr(secrets.os, 'open', lambda *a, **k: opened.append(a) or real_open(*a, **k))
    with pytest.raises(CliError) as refused:
        secrets.owner_token(reset=False, digest_exists=False)
    assert refused.value.code == 4, 'APU_TOKEN_FILE on Windows did not exit 4'
    assert refused.value.because == 'the token-file owner/ACL check is not built for Windows yet', 'wrong because'
    assert opened == [], 'the token file was opened on Windows'
