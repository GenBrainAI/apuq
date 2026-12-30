"""The suite must never write pip's cache under the user's real HOME.

tests/test_install_clean.py builds the wheel with `pip wheel` and installs it into a fresh venv with
`pip install`, passing the inherited environment. pip keeps its cache in $PIP_CACHE_DIR, else ~/.cache/pip
(or $XDG_CACHE_HOME/pip), so every run of that test wrote entries under the real HOME (found by planning in
the apuq #97 FULL with HOME set to an empty dir, 2026-11-29; the same class as apu #138).

The probe runs that test in a child pytest with HOME set to an empty dir and, for Windows, the same dir in
WIN_PD_OVERRIDE_LOCAL_APPDATA (pip's platformdirs reads the cache root from SHGetKnownFolderPath, not from
%LOCALAPPDATA%, unless overridden; apuq #102 CSO B1), LOCALAPPDATA and USERPROFILE. The child loads the suite's own
conftest, so this passes for a fixture fix that points PIP_CACHE_DIR (or HOME) at a temp dir.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from quiet_env import quiet_start

ROOT = Path(__file__).resolve().parents[1]
WRITER = "tests/test_install_clean.py::test_wheel_installs_http_runtime_in_empty_venv[current]"


def _entries(d: Path) -> list[str]:
    return sorted(str(p.relative_to(d)) for p in d.rglob("*")) if d.exists() else []


class _RedactedEnv(dict):
    """An env whose repr is constant. pytest's long traceback prints each frame's arguments (a timeout inside
    subprocess.run shows its kwargs, env included), and `-l` prints locals, so the env never renders its values
    (#102 CSO r3 B1)."""

    def __repr__(self) -> str:
        return "<env: values not shown>"

    __str__ = __repr__


def _child(tmp_path: Path, name: str, extra: dict[str, str]) -> Path:
    home = tmp_path / name / "home"
    home.mkdir(parents=True)
    drop = ("PIP_CACHE_DIR", "PIP_NO_CACHE_DIR", "XDG_CACHE_HOME", "PYTEST_PLUGINS", "PYTEST_ADDOPTS")
    env = _RedactedEnv((k, v) for k, v in os.environ.items() if k not in drop)
    # Windows: pip's platformdirs takes the cache root from SHGetKnownFolderPath, so only its
    # WIN_PD_OVERRIDE_LOCAL_APPDATA moves it (#102 CSO B1); LOCALAPPDATA is its fallback and USERPROFILE is
    # Python's home lookup (#99 CSO NIT 1).
    env.update(HOME=str(home), WIN_PD_OVERRIDE_LOCAL_APPDATA=str(home), LOCALAPPDATA=str(home),
               USERPROFILE=str(home), **extra)
    env.pop("PYTEST_PLUGINS", None)  # extra may not bring the outer plugin list back
    with quiet_start():
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "--basetemp",
             str(tmp_path / name / "bt"), WRITER],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
        )
    # Only booleans reach the asserts, and proc is gone: the child's output is never echoed into the
    # report, not even by assertion rewriting or `-l` (apuq #104 N1). Exactly one test, the WRITER case,
    # must have passed: "11 passed" of something else is not it (N2).
    succeeded = proc.returncode == 0
    ran_writer = (re.search(r"(?m)^1 passed\b", proc.stdout) is not None
                  and re.search(rf"(?m)^PASSED {re.escape(WRITER)}$", proc.stdout) is not None)
    del proc
    assert succeeded, "the child pytest of the clean-install test failed"
    assert ran_writer, "the clean-install test did not run, so the probe measures nothing"
    return home


def test_the_clean_install_test_leaves_home_empty(tmp_path):
    home = _child(tmp_path, "plain", {})
    assert _entries(home / ".cache" / "pip") == [], "the clean-install test wrote pip's cache under HOME"
    assert _entries(home) == [], "the clean-install test wrote under HOME"


def test_known_negative_a_patched_pip_cache_keeps_home_clean_and_pip_still_writes_a_cache(tmp_path):
    cache = tmp_path / "kn-pip-cache"
    home = _child(tmp_path, "kn", {"PIP_CACHE_DIR": str(cache)})
    assert _entries(home) == [], "HOME was written even with PIP_CACHE_DIR patched"
    # pip writes its cache in the patched dir, or (once the suite's conftest pins it) in the child's basetemp.
    reached = _entries(cache) + [p for p in _entries(tmp_path / "kn" / "bt") if "pip-cache" in p]
    assert reached, "pip wrote no cache at all: the probe measures nothing"
