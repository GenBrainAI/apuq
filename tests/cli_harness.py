"""Shared helpers for the G101 T1 `server` tests: a private user home, a free port, and child runs.

Every child gets a QuietEnv and runs inside quiet_start(), and its result is a quiet(...) result, so a
failing test never renders the environment or the output (tests/quiet_env.py). Tests reduce output to
booleans before asserting, with constant messages."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import socket
import subprocess
import sys

from quiet_env import QuietEnv, quiet, quiet_start

KEEP = ('PATH', 'LANG', 'LC_ALL', 'SYSTEMROOT', 'TMPDIR', 'PIP_CACHE_DIR')


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def user_env(tmp_path: Path, token_file: bool = True, **extra: str) -> QuietEnv:
    """The acceptance's user level: HOME, APUQ_HOME and (unless token_file=False) APU_TOKEN_FILE in tmp_path."""
    env = QuietEnv({k: os.environ[k] for k in KEEP if k in os.environ})
    env['HOME'] = str(tmp_path)
    env['APUQ_HOME'] = str(tmp_path / 'apuq')
    if token_file:
        env['APU_TOKEN_FILE'] = str(tmp_path / 'owner.tok')
    env.update(extra)
    return env


def run(env: QuietEnv, *args: str, timeout: float = 60, input_text: str | None = None, prefix: tuple[str, ...] = ()):
    """`python -m apuq ARGS` as the user in `env`."""
    with quiet_start():
        return quiet(subprocess.run([*prefix, sys.executable, '-m', 'apuq', *args], env=env, capture_output=True,
                                    text=True, timeout=timeout, input=input_text,
                                    stdin=subprocess.DEVNULL if input_text is None else None))


def lock_is_free(path: Path) -> bool:
    """The §8 probe from another process's view: True when lockf(LOCK_EX | LOCK_NB) gets the lock."""
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    else:
        fcntl.lockf(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def local_dir(tmp_path: Path) -> Path:
    return tmp_path / 'apuq' / 'local'


def stop_server(env: QuietEnv, timeout: float = 60):
    """A test's teardown stop: `server stop` as the user in `env`, run from a finalizer (a fixture's yield or a
    `finally`), never inline. A stop whose own start fails (the env-render sweep's exec pass forces the k-th
    start of a node, and in a start/status/stop test the 3rd is this stop) is started once more, so a failed
    start never leaves the daemon running (ceo 22912: 16 orphaned serverproc daemons). Two failed starts
    raise the second failure."""
    try:
        return run(env, 'server', 'stop', timeout=timeout)
    except Exception:
        return run(env, 'server', 'stop', timeout=timeout)
