"""Exercise the suite's startup diagnostic without collecting product tests."""
import os
from pathlib import Path
import subprocess
import sys

import pytest
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "APUQ tests require the test extra: python -m pip install -e '.[test]'"


@pytest.mark.parametrize('missing_yaml', [True, False])
def test_suite_names_missing_test_extra(tmp_path, missing_yaml):
    (tmp_path / 'conftest.py').write_text((ROOT / 'tests/conftest.py').read_text())
    (tmp_path / 'test_probe.py').write_text('import yaml\ndef test_probe():\n    assert yaml is not None\n')
    # No server fixtures run. Record any attempted signals in the child as well.
    bootstrap = '''import os, sys
signals = []
os.kill = lambda *args: signals.append(args)
os.killpg = lambda *args: signals.append(args)
if sys.argv[1] == 'missing':
    sys.modules['yaml'] = None
import pytest
result = pytest.main(['-q', 'test_probe.py'])
assert not signals, 'test startup attempted a signal'
raise SystemExit(result)
'''
    env = QuietEnv({**os.environ, 'PYTHONPATH': str(ROOT), 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})
    env.pop('PYTEST_ADDOPTS', None)
    env.pop('PYTEST_PLUGINS', None)  # the outer run's plugins may not be on this PYTHONPATH
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-c', bootstrap,
                                       'missing' if missing_yaml else 'present'],
                                      cwd=tmp_path, env=env, capture_output=True, text=True))
    # Booleans only: the child's output can hold the env (tests/test_child_failure_hides_env.py).
    code, output = result.returncode, result.stdout + result.stderr
    if missing_yaml:
        expected = (code == 4, f'ERROR: {MESSAGE}' in output, 'ModuleNotFoundError' not in output,
                    'ERROR collecting' not in output)
    else:
        expected = (code == 0, '1 passed' in output, MESSAGE not in output, True)
    del output
    exit_ok, named, no_traceback, no_collect_error = expected
    assert exit_ok, 'the child exited with the wrong status'
    assert named, 'the child did not report its expected line'
    assert no_traceback, 'the child showed a ModuleNotFoundError or the missing-extra message'
    assert no_collect_error, 'a missing test extra showed a collection error'


@pytest.mark.parametrize('yaml_source, probe, status, diagnostic', [
    ("raise ImportError('synthetic broken yaml installation')\n", 'import yaml\n',
     2, 'ImportError: synthetic broken yaml installation'),
    ('import apuq_missing_yaml_dependency_control\n', 'import yaml\n',
     2, "ModuleNotFoundError: No module named 'apuq_missing_yaml_dependency_control'"),
    ('', "import yaml\nraise RuntimeError('synthetic unrelated collection error')\n",
     2, 'RuntimeError: synthetic unrelated collection error'),
    ('', "import yaml\ndef test_failure():\n    assert False, 'synthetic ordinary test failure'\n",
     1, 'synthetic ordinary test failure'),
], ids=['broken-yaml', 'missing-nested-dependency', 'unrelated-collection-error', 'ordinary-failure'])
def test_preflight_preserves_real_errors(tmp_path, yaml_source, probe, status, diagnostic):
    (tmp_path / 'conftest.py').write_text((ROOT / 'tests/conftest.py').read_text())
    # All four cases have a discoverable yaml module: absence is not their cause.
    (tmp_path / 'yaml.py').write_text(yaml_source)
    (tmp_path / 'test_probe.py').write_text(probe)
    bootstrap = '''import os
signals = []
os.kill = lambda *args: signals.append(args)
os.killpg = lambda *args: signals.append(args)
import pytest
result = pytest.main(['-q', 'test_probe.py'])
assert not signals, 'test startup attempted a signal'
raise SystemExit(result)
'''
    env = QuietEnv({**os.environ, 'PYTHONPATH': str(ROOT), 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})
    env.pop('PYTEST_ADDOPTS', None)
    env.pop('PYTEST_PLUGINS', None)  # the outer run's plugins may not be on this PYTHONPATH
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-c', bootstrap], cwd=tmp_path,
                                      env=env, capture_output=True, text=True))
    output = result.stdout + result.stderr
    correct_status = result.returncode == status
    has_diagnostic = diagnostic in output
    misclassified = MESSAGE in output
    del output  # booleans only: the child's output can hold the env
    assert correct_status, 'preflight changed the real failure exit status'
    assert has_diagnostic, 'preflight lost the real failure diagnostic'
    assert not misclassified, 'preflight mislabeled a real error as a missing test extra'
