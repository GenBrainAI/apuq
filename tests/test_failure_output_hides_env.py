"""A failing clean-install test, or a failing HOME pip-cache probe, must not print the environment.

apuq #104 CSO N1: tests/test_install_clean.py passes `env = dict(os.environ)` to `run(...)` inside an
assertion, so a failed `assert 'serve' in run([...], tmp_path, env).stdout` renders the whole env, and
`-l` renders it as a local. The probe (tests/test_suite_never_writes_home_pip_cache.py) then echoes the
child's stdout through its own assertion rewriting, and `-l` shows its env and CompletedProcess.
N2: the probe's `"1 passed" in proc.stdout` also matches "11 passed" and never checks the `[current]` case ran.

Each case runs a child pytest with a fake canary key that sorts first (reprlib sorts dict keys, so a
truncated repr still shows it), forces the failure with a plugin that needs no network, and asserts the
canary is absent under -vv -l --tb=long. The known-negative shows the same instrument finds the canary
when a test does render its env.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from pathlib import Path

from quiet_env import QuietEnv, quiet_start

ROOT = Path(__file__).resolve().parents[1]
WRITER = "tests/test_install_clean.py::test_wheel_installs_http_runtime_in_empty_venv[current]"
PROBE = "tests/test_suite_never_writes_home_pip_cache.py::test_the_clean_install_test_leaves_home_empty"

# Fakes every command the clean-install test runs: `pip wheel` leaves a wheel file, every command
# "succeeds" with empty output, so the first output assertion (`'serve' in ... --help`) fails.
FAKE_RUN = '''
import subprocess, pathlib, pytest

def _fake_run(command, cwd, env):
    command = [str(c) for c in command]
    if "--wheel-dir" in command:
        out = pathlib.Path(command[command.index("--wheel-dir") + 1])
        out.mkdir(parents=True, exist_ok=True)
        (out / "apuq-0-py3-none-any.whl").write_text("")
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if item.module.__name__.endswith("test_install_clean"):
        item.module.run = _fake_run
'''

# Points the probe's WRITER at a stand-in test file.
POINT_WRITER = '''
import pytest

@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if item.module.__name__.endswith("test_suite_never_writes_home_pip_cache"):
        item.module.WRITER = {writer!r}
'''


def _run(tmp_path: Path, plugin: str, node: str, canary: str) -> subprocess.CompletedProcess:
    plugdir = tmp_path / "plug"
    plugdir.mkdir(exist_ok=True)
    (plugdir / "hide_env_plugin.py").write_text(plugin)
    env = QuietEnv({k: v for k, v in os.environ.items() if k not in ("PYTEST_PLUGINS", "PYTEST_ADDOPTS")})
    env["AAA_FAKE_CANARY_TOKEN"] = canary
    env["PYTHONPATH"] = os.pathsep.join([str(plugdir)] + [p for p in [env.get("PYTHONPATH")] if p])
    env.pop("PYTEST_PLUGINS", None)  # the child loads only the plugin named here
    with quiet_start():
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "hide_env_plugin", "-p", "no:cacheprovider", "-vv", "-l",
             "--tb=long", "--basetemp", str(tmp_path / "bt"), node],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
        )


def _shown(proc: subprocess.CompletedProcess, canary: str) -> bool:
    return canary in proc.stdout or canary in proc.stderr


def test_a_failing_clean_install_test_does_not_print_the_env(tmp_path):
    canary = "canary-" + secrets.token_hex(16)
    proc = _run(tmp_path, FAKE_RUN, WRITER, canary)
    failed = proc.returncode == 1 and "1 failed" in proc.stdout
    shown = _shown(proc, canary)
    del proc
    assert failed, "the forced failure did not happen, so this measures nothing"
    assert not shown, "a failing clean-install test printed the environment"


def _stand_in(tmp_path: Path, body: str) -> str:
    path = tmp_path / "standin" / "test_standin.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return str(path)


def test_a_failing_probe_does_not_print_the_env_or_the_child_output(tmp_path):
    canary = "canary-" + secrets.token_hex(16)
    writer = _stand_in(tmp_path, "import os\n\ndef test_x():\n"
                       "    print(os.environ['AAA_FAKE_CANARY_TOKEN'])\n    assert False\n")
    proc = _run(tmp_path, POINT_WRITER.format(writer=writer), PROBE, canary)
    failed = proc.returncode == 1 and "1 failed" in proc.stdout
    shown = _shown(proc, canary)
    del proc
    assert failed, "the forced probe failure did not happen, so this measures nothing"
    assert not shown, "a failing probe printed the environment or its child's output"


def test_the_probe_fails_when_eleven_other_tests_pass(tmp_path):
    canary = "canary-" + secrets.token_hex(16)
    writer = _stand_in(tmp_path, "".join(f"def test_{i}():\n    pass\n\n" for i in range(11)))
    proc = _run(tmp_path, POINT_WRITER.format(writer=writer), PROBE, canary)
    failed = proc.returncode == 1 and "1 failed" in proc.stdout
    del proc
    assert failed, "the probe accepted '11 passed' of other tests as its one [current] case"


def test_known_negative_the_instrument_finds_an_env_a_test_does_render(tmp_path):
    canary = "canary-" + secrets.token_hex(16)
    node = _stand_in(tmp_path, "import os\n\ndef test_x():\n    env = dict(os.environ)\n    assert not env\n")
    proc = _run(tmp_path, "", node, canary)
    failed = proc.returncode == 1
    shown = _shown(proc, canary)
    del proc
    assert failed and shown, "the instrument did not see an env that a failing test rendered"
