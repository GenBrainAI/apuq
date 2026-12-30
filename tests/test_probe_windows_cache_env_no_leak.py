"""A failing check in the Windows probe test must not print the env it compares (apuq #102 CSO r2 B1, r3 B1/B2).

tests/test_probe_windows_cache_env.py compares the env the HOME probe hands its child. pytest renders an env
three ways on failure: assertion rewriting renders every name in a failing assert (r2), the long traceback
prints each frame's arguments, so a helper that takes the env shows `env = {...}` (r3), and `-l` prints every
local. This runs a copy of that test against a probe whose env pins are removed, with a pip config that
disables the cache so the pip helper fails too, with one fake secret FIRST in the env and one LAST (a dict
render is key-sorted and truncated at one end), and asserts neither secret reaches the output.

The test keeps the env out of a report by two independent layers: the probe's `_RedactedEnv` has a constant
repr, and the checks assert only on locals while the pip helper never asserts. Each layer is checked on its
own, with the other one switched off in the copy (apuq #102 r6 CSO N1): otherwise removing either one alone
leaks nothing and no test notices. Switching both off must leak (the known-negative).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from quiet_env import QuietEnv, quiet_start

HERE = Path(__file__).resolve().parent
PROBE = HERE / "test_suite_never_writes_home_pip_cache.py"
UNDER_TEST = HERE / "test_probe_windows_cache_env.py"
FIRST = ("AAA_PROBE_FAKE_TOKEN", "fake-secret-7f3a9c41e2d8")
LAST = ("zzz_PROBE_FAKE_TOKEN", "fake-secret-last-0b6e5d27c4a1")
PINS = re.compile(r"env\.update\(HOME=.*?\*\*extra\)", re.S)
# Layer 1 off: the probe's env renders as a plain dict.
REPR_OFF = ('    def __repr__(self) -> str:\n        return "<env: values not shown>"\n\n    __str__ = __repr__\n',
            '    __repr__ = dict.__repr__\n    __str__ = dict.__str__\n')
# Layer 2 off: the pip helper asserts in its own frame, whose argument is the env (the r3 bug put back).
ASSERT_ON = ("    return Path(lines[-1]).resolve() if lines else None\n",
             "    assert lines, PIP_FAILED\n    return Path(lines[-1]).resolve()\n")
FAST = ["-vv", "--tb=long"]
LOCALS = [*FAST, "-l"]


def _edit(text: str, edit: tuple[str, str] | None) -> str:
    if edit is None:
        return text
    old, new = edit
    assert text.count(old) == 1, "the copy's edit point was not found, so the copy is not what this case says"
    return text.replace(old, new)


def _run_against_a_probe_without_pins(tmp_path: Path, flags, probe_edit=None, test_edit=None):
    """Runs the copy; returns (exit code, failed count, pip-failure lines, secret shown). Only these reach the
    caller: the child's output stays in this frame, which has returned before any check fails (#102 r5 N2)."""
    d = tmp_path / "copy"
    d.mkdir()
    broken, n = PINS.subn("env.update(**extra)", PROBE.read_text())
    assert n == 1, "the probe's env pins were not found, so the copy is not broken"
    (d / PROBE.name).write_text(_edit(broken, probe_edit))
    (d / UNDER_TEST.name).write_text(_edit(UNDER_TEST.read_text(), test_edit))
    shutil.copy(HERE / "quiet_env.py", d / "quiet_env.py")
    home = tmp_path / "home"
    home.mkdir()
    nocache = tmp_path / "pip-nocache.ini"
    nocache.write_text("[global]\nno-cache-dir = true\n")
    # One secret sorts and sits first, one last: pytest's repr sorts a dict's keys and truncates it.
    env = QuietEnv([FIRST])
    env.update(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PIP_NO_CACHE_DIR", None)
    env.pop("PIP_CACHE_DIR", None)
    # A pip with its cache disabled makes `pip cache dir` fail, so the pip helper's failure path is rendered.
    env.update(PIP_CONFIG_FILE=str(nocache), HOME=str(home), PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    env[LAST[0]] = LAST[1]
    env.pop("PYTEST_PLUGINS", None)  # the outer plugin list, dropped after the last write to env
    # The quiet env and quiet_start() keep this frame's own env out of a timeout or exec failure (#102 r5 N1);
    # the child's output below never depends on them.
    with quiet_start():
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", *flags, "-rA", "-p", "no:cacheprovider", "--rootdir", str(d),
             "--basetemp", str(tmp_path / "bt"), str(d / UNDER_TEST.name)],
            cwd=d, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
        )
    out = proc.stdout + proc.stderr
    failed = re.search(r"(\d+) failed", out)
    pip_failed = sum(1 for line in out.splitlines()
                     if line.startswith("FAILED ") and "pip cache dir failed" in line)
    shown = FIRST[1] in out or LAST[1] in out
    code, n_failed = proc.returncode, int(failed.group(1)) if failed else 0
    del proc, out, env
    return code, n_failed, pip_failed, shown


# name: (flags, probe edit, test edit). `-l` renders every local's repr by design, so the case with the
# probe's repr off runs without it and checks only the asserts and the helper.
CASES = {
    "both-layers": (LOCALS, None, None),
    "repr-only": (LOCALS, None, ASSERT_ON),
    "asserts-only": (FAST, REPR_OFF, None),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_failing_probe_check_never_prints_the_env(tmp_path, case):
    flags, probe_edit, test_edit = CASES[case]
    code, n_failed, pip_failed, shown = _run_against_a_probe_without_pins(tmp_path, flags, probe_edit, test_edit)
    # Control: the copy's checks did fail, so their failure reports were rendered: the env checks, and both
    # pip checks through the pip helper's failure (the disabled cache).
    has_failures = code == 1 and n_failed >= 5
    assert has_failures, "the broken probe's checks did not fail, so nothing was rendered"
    both_pip = pip_failed == 2
    assert both_pip, "the pip helper's failure path was not forced in both pip checks"
    assert not shown, f"a failing check in test_probe_windows_cache_env.py printed the env ({case})"


def test_known_negative_with_both_layers_off_the_env_is_printed(tmp_path):
    code, n_failed, pip_failed, shown = _run_against_a_probe_without_pins(tmp_path, FAST, REPR_OFF, ASSERT_ON)
    controls = code == 1 and n_failed >= 5 and pip_failed == 2
    assert controls, "the doubly broken copy did not fail as expected, so the known-negative measures nothing"
    assert shown, "with both layers off the env is not printed: this check cannot see a leak"
