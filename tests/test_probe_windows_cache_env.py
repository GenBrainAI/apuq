"""The HOME probe must also empty the Windows cache roots (apuq #99 CSO NIT 1, #102 CSO B1, 2026-11-29/30).

tests/test_suite_never_writes_home_pip_cache.py runs the clean-install test in a child pytest with HOME set
to an empty dir. On Windows pip's vendored platformdirs takes its cache root from SHGetKnownFolderPath and
reads %LOCALAPPDATA% only as a fallback, so the child must get WIN_PD_OVERRIDE_LOCAL_APPDATA (and, for the
fallback and Python's home lookup, LOCALAPPDATA and USERPROFILE) pointed at the same empty home. These tests
read the env the probe hands its child, and ask pip itself (`pip cache dir`) under that env, on every OS.

Every assert compares a local bound from the env, never the env itself: pytest's assertion rewriting renders
the names in a failing assert, and an env carries tokens (#102 CSO r2 B1). The env is always the probe's
_RedactedEnv, whose repr is constant, because the long traceback also prints each frame's arguments and a helper
that takes the env would show it (#102 CSO r3 B1); the pip helper returns None rather than asserting. See
tests/test_probe_windows_cache_env_no_leak.py.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from quiet_env import quiet_start

PROBE = Path(__file__).resolve().parent / "test_suite_never_writes_home_pip_cache.py"


def _probe():
    spec = importlib.util.spec_from_file_location("_home_pip_cache_probe", PROBE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_Env = _probe()._RedactedEnv


_REAL_RUN = subprocess.run


def _child_env(tmp_path, monkeypatch) -> tuple[dict[str, str], Path]:
    seen = _Env()

    def fake_run(argv, **kw):
        seen.update(kw["env"])
        # The probe requires its one WRITER case to have passed, by name (apuq #104 CSO N2).
        out = f"PASSED {_probe().WRITER}\n1 passed in 0.01s\n"
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    home = _probe()._child(tmp_path, "w", {})
    return seen, home


def test_the_child_gets_localappdata_and_userprofile_in_the_empty_home(tmp_path, monkeypatch):
    real = tmp_path / "real-profile"
    monkeypatch.setenv("LOCALAPPDATA", str(real / "AppData" / "Local"))
    monkeypatch.setenv("USERPROFILE", str(real))
    env, home = _child_env(tmp_path, monkeypatch)
    for name in ("LOCALAPPDATA", "USERPROFILE"):
        got = env.get(name)
        has = got is not None
        assert has, "the probe's child gets no Windows cache root"
        in_home = Path(got) == home
        assert in_home, "the probe's child keeps the real Windows profile"


def test_the_child_gets_them_even_when_the_parent_has_none(tmp_path, monkeypatch):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("USERPROFILE", raising=False)
    env, home = _child_env(tmp_path, monkeypatch)
    lad_ok = env.get("LOCALAPPDATA") == str(home)
    assert lad_ok, "LOCALAPPDATA is not set to the empty home"
    up_ok = env.get("USERPROFILE") == str(home)
    assert up_ok, "USERPROFILE is not set to the empty home"


def test_control_the_capture_sees_home(tmp_path, monkeypatch):
    # Passes before and after the fix: the fake run does capture the child's env, so the two reds above
    # fail on the probe's env, not on this harness.
    env, home = _child_env(tmp_path, monkeypatch)
    home_ok = env.get("HOME") == str(home)
    assert home_ok, "the capture did not see the child's HOME"


# apuq #102 CSO B1 (2026-11-30): on Windows pip's vendored platformdirs resolves the user cache dir through
# SHGetKnownFolderPath (ctypes) and reads %LOCALAPPDATA% only when ctypes and winreg are both missing, so
# LOCALAPPDATA alone does not move pip's cache. platformdirs honours WIN_PD_OVERRIDE_LOCAL_APPDATA first.


def test_the_child_gets_the_platformdirs_local_appdata_override(tmp_path, monkeypatch):
    monkeypatch.delenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", raising=False)
    env, home = _child_env(tmp_path, monkeypatch)
    override_ok = env.get("WIN_PD_OVERRIDE_LOCAL_APPDATA") == str(home)
    assert override_ok, "pip's Windows cache root is not overridden"


def _pip_cache_dir(env: _Env) -> Path | None:
    # No assert here: the caller asserts, so a failure's frame is the test's, whose arguments hold no env.
    # Inside quiet_start(): a failed start otherwise renders stdlib's env_list under -l (apuq #110 CSO NIT 1).
    with quiet_start():
        proc = _REAL_RUN([sys.executable, "-m", "pip", "cache", "dir"], env=env, stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=120)
    lines = proc.stdout.strip().splitlines() if proc.returncode == 0 else []
    return Path(lines[-1]).resolve() if lines else None


PIP_FAILED = "pip cache dir failed (a pip config with no-cache-dir, or a pip without `cache`?)"


def test_pip_resolves_its_cache_inside_the_probe_home(tmp_path, monkeypatch):
    env, home = _child_env(tmp_path, monkeypatch)
    cache = _pip_cache_dir(env)
    ran = cache is not None
    assert ran, PIP_FAILED
    inside = cache.is_relative_to(home.resolve())
    # On Windows the likely cause is a pip older than WIN_PD_OVERRIDE_* in its vendored platformdirs.
    assert inside, "pip's cache is outside the probe's empty home (on Windows check `pip --version`)"


def test_known_negative_without_this_os_pin_pip_caches_outside_the_home(tmp_path, monkeypatch):
    # The behaviour check above must be able to fail on this OS: take away the one pin that moves pip's cache
    # here (Windows: drop the platformdirs override, leaving only LOCALAPPDATA; POSIX: point HOME at another
    # writable dir). POSIX does not drop HOME: pip would fall back to the passwd home, which under a
    # root-mapped user namespace is an unwritable /root, so pip disables its cache and `pip cache dir`
    # fails, and the check reads as unable to run (bagent-first, apuq sweep at 9b270415, 2026-11-30).
    env, home = _child_env(tmp_path, monkeypatch)
    env = _Env(env)
    other = tmp_path / "other-home"
    other.mkdir()
    if os.name == "nt":
        env.pop("WIN_PD_OVERRIDE_LOCAL_APPDATA", None)
    else:
        env["HOME"] = str(other)
    cache = _pip_cache_dir(env)
    ran = cache is not None
    assert ran, PIP_FAILED
    outside = not cache.is_relative_to(home.resolve())
    assert outside, "the pip cache check cannot fail here"
    # POSIX: the cache followed HOME to the other dir, so the pin, not an accident, put it in the probe home.
    followed = os.name == "nt" or cache.is_relative_to(other.resolve())
    assert followed, "pip's cache did not follow HOME"
