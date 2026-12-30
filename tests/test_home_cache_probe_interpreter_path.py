"""The HOME pip-cache probe must select the clean-install test whatever the interpreter's path is.

tests/test_suite_never_writes_home_pip_cache.py runs one parametrized case of
tests/test_install_clean.py in a child pytest, by node id. When that id embedded sys.executable,
pytest 9.2's default parametrize_long_str_id_strategy ("short") replaced any value over 100
characters with `interpreter0`, and older pytest escapes a non-ASCII path, so the probe's node id
matched nothing and the child exited 4 ("no tests ran") from a venv at a long or non-ASCII path
(found by planning in the merged FULL of apuq #100, 2026-11-30).

Each case runs the probe's own WRITER, computed by an interpreter reached through the named path,
in a child `pytest --collect-only` and asserts it collects exactly one item.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the case reaches the interpreter through a POSIX symlink")

_COLLECT = (
    "import sys, pytest; sys.path.insert(0, 'tests'); "
    "import test_suite_never_writes_home_pip_cache as probe; "
    "node = sys.argv[1] or probe.WRITER; "
    "sys.exit(pytest.main(['--collect-only', '-q', '-p', 'no:cacheprovider', node]))"
)


def _interpreter_via(link: Path) -> str:
    """An interpreter reached through `link`, keeping the current venv's site-packages."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.prefix != sys.base_prefix:  # a venv: link its root so pyvenv.cfg is still found
        link.symlink_to(sys.prefix, target_is_directory=True)
        return str(link / "bin" / Path(sys.executable).name)
    link.symlink_to(sys.executable)
    return str(link)


def _collect(python: str, node: str = "") -> subprocess.CompletedProcess:
    env = QuietEnv(os.environ)
    env.pop("PYTEST_PLUGINS", None)
    with quiet_start():
        return quiet(subprocess.run(
            [python, "-c", _COLLECT, node],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
        ))


def _items(proc: subprocess.CompletedProcess) -> list[str]:
    return [l for l in proc.stdout.splitlines() if "::test_wheel_installs_http_runtime_in_empty_venv[" in l]


@pytest.mark.parametrize("shape", ["short", "long", "non-ascii"])
def test_the_probe_selects_the_clean_install_test_from_any_interpreter_path(tmp_path, shape):
    if shape == "short":
        link = tmp_path / "v"
    elif shape == "long":
        link = tmp_path / ("d" * 120) / "v"
    else:
        link = tmp_path / "été" / "v"
    python = _interpreter_via(link)
    if shape == "long":
        assert len(python) > 100, "the long case must exceed pytest's 100-character id limit"
    proc = _collect(python)
    assert proc.returncode == 0, f"the probe's node id matched no test from a {shape} interpreter path (rc {proc.returncode})"
    assert len(_items(proc)) == 1, f"the probe's node id did not select exactly one test from a {shape} interpreter path"


def test_known_negative_a_node_id_that_names_no_case_collects_nothing(tmp_path):
    python = _interpreter_via(tmp_path / "v")
    proc = _collect(python, "tests/test_install_clean.py::test_wheel_installs_http_runtime_in_empty_venv[no-such-case]")
    refused = proc.returncode == 4
    selected = len(_items(proc))
    assert refused, "a node id naming no case was not refused: the collect check measures nothing"
    assert selected == 0, "a node id naming no case selected a test"
