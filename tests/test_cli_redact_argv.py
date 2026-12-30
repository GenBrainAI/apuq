"""T9/G03 (APUQ half, e2 and the KN): a parser error echoes argument values but never a token-shaped run, and ends
with `try: <cmd> --help` (apu docs/plans/cli/units/T9.acceptance.md; HLD §6 "Parser errors")."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys

import pytest

from apuq.cli import out
from quiet_env import QuietEnv, quiet, quiet_start


def _apuq(*argv):
    # A QuietEnv started inside quiet_start(): a failed start or a failing test never renders the env (quiet_env.py).
    env = QuietEnv({k: v for k, v in os.environ.items() if not k.startswith("APU")})
    with quiet_start():
        proc = quiet(subprocess.run([sys.executable, "-m", "apuq.cli", *argv], capture_output=True, text=True,
                                    env=env, timeout=60))
    return proc.returncode, proc.stdout, proc.stderr


def test_e2_stray_token_positional_is_not_echoed():
    token = secrets.token_urlsafe(48)
    assert len(token) == 64
    code, stdout, stderr = _apuq("queue", "list", token)
    leaked = token in stdout or token in stderr
    names_the_problem = "unrecognized arguments" in stderr and "[redacted]" in stderr
    has_try = "try: apuq queue list --help" in stderr.splitlines()
    assert code == 2 and not leaked, "a 64-character token given as a positional must not be echoed"
    assert names_the_problem and has_try, "the message names the problem with the run replaced, then a try: line"


def test_kn_a_short_value_is_echoed():
    value = "abcdefghijkl"
    code, _, stderr = _apuq("queue", "list", value)
    shown = value in stderr
    assert code == 2 and shown, "values are echoed; only token-shaped runs are not"


def test_invalid_choice_names_the_value_and_the_try_line():
    code, _, stderr = _apuq("queue", "lst")
    names = "invalid choice: 'lst'" in stderr
    has_try = "try: apuq queue --help" in stderr.splitlines()
    assert code == 2 and names and has_try, "an invalid choice is named, then try: <cmd> --help"


def test_token_inside_an_option_value_is_redacted():
    token = secrets.token_urlsafe(48)
    code, stdout, stderr = _apuq("server", "start", "--port", token)
    leaked = token in stdout or token in stderr
    assert code == 2 and not leaked, "an invalid option value that is token-shaped is replaced"


@pytest.mark.parametrize("text", [
    "unrecognized arguments: " + "a" * 48,
    "argument --port: invalid int value: '" + "B" * 70 + "'",
    "invalid choice: '" + "x_" * 30 + "' (choose from 'a', 'b')",
])
def test_redact_replaces_every_token_shaped_run(text):
    redacted = out.redact(text)
    kept = "[redacted]" in redacted and not out.TOKEN_RUN.search(redacted)
    assert kept, "redact() must replace each 48+ run"


@pytest.mark.parametrize("argv", [
    ("hash-token", "--identity", "alice", "--token", "{v}"),
    ("serve", "--db", "x.db", "--port", "{v}"),
    ("refusals", "--db", "x.db", "--tokens", "t.json", "--queue", "q", "{v}"),
])
def test_old_commands_still_echo_no_value(argv):
    """The old commands keep their no-echo refusal until P1 (HLD §1): they take token files and stdin tokens."""
    value = "short-misplaced-value"
    code, stdout, stderr = _apuq(*(a.format(v=value) for a in argv))
    echoed = value in stdout or value in stderr
    assert code == 2 and not echoed, "an old command echoed a rejected value"
