"""The static env-start scan that tools/env_render_sweep.py's census cross-checks.

The class "a test's failure report renders the env" (apuq #102 r2-r5, #104 CSO N1, #108 CSO N2, #110
CSO NIT 1) is checked by tools/env_render_sweep.py, which runs the whole suite and forces each test's
k-th env-passing start to fail exec and every child pytest to print its env and exit 3, with two
canaries in the env (tests/test_env_render_sweep.py holds its known-negatives). It keeps no site list:
the hand-kept SITES, EXEC_SITES and OUTSIDE lists that ran here missed 15 cases (#110 CSO NIT 1).

env_passing_starts (tests/test_child_pytest_env.py) stays as a cross-check: the sweep prints a scanned
start in a file the suite never executes. These are its known-negatives.
"""

from __future__ import annotations

from test_child_pytest_env import env_passing_starts


def test_known_negative_the_env_start_scan_names_a_new_start_and_skips_a_child_pytest(tmp_path):
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_fake_starts.py').write_text(
        'import os, subprocess, sys\n'
        'def helper(env):\n'
        "    return subprocess.check_output(['git', 'status'], env=env)\n"
        'def test_a():\n'
        "    subprocess.Popen(['x'], env={**os.environ})\n"
        'def test_b():\n'
        "    subprocess.run(['x'])\n"
        'def test_c():\n'
        '    env = dict(os.environ)\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([sys.executable, '-m', 'py' 'test', 'x'], env=env)\n")  # 'py' 'test': this text names no start
    assert env_passing_starts(tmp_path) == {'tests/test_fake_starts.py::helper', 'tests/test_fake_starts.py::test_a'}


def test_known_negative_the_env_start_scan_sees_an_env_by_position_or_a_literal_unpack(tmp_path):
    # apuq #109 CSO N3: an env handed to os.execve/execle/spawnve by position, to Popen as its
    # eleventh positional argument, or through a `**{'env': ...}` literal, is an env-passing start,
    # and so is one handed to os.posix_spawn/posix_spawnp as their third (#109 r2 CSO N4);
    # os.execv and a run with no env are not.
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_fake_positional.py').write_text(
        'import os, subprocess\n'
        'def test_a(env):\n'
        "    os.execve('/bin/true', ['true'], env)\n"
        'def test_b(env):\n'
        "    os.spawnve(os.P_WAIT, '/bin/true', ['true'], env)\n"
        'def test_c(env):\n'
        "    os.execle('/bin/true', 'true', env)\n"
        'def test_d(env):\n'
        "    subprocess.Popen(['true'], -1, None, None, None, None, None, True, False, None, env)\n"
        'def test_e(env):\n'
        "    subprocess.run(['true'], **{'env': env})\n"
        'def test_g(env):\n'
        "    os.posix_spawn('/bin/true', ['true'], env)\n"
        'def test_h(env):\n'
        "    os.posix_spawnp('true', ['true'], env)\n"
        'def test_f():\n'
        "    os.execv('/bin/true', ['true'])\n"
        "    subprocess.run(['true'], **{'cwd': '/'})\n")
    assert env_passing_starts(tmp_path) == {
        f'tests/test_fake_positional.py::test_{c}' for c in 'abcdegh'}
