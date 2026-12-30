"""G101 T1 G07: the wheel carries `apuq/cli/`, and a clean venv outside the tree runs it (HLD §1 Packaging).

On e3720eeb the wheel packages only `apuq` (`packages = ["apuq"]`), so `import apuq.cli.tree` fails."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]


def run(command, cwd, env):
    with quiet_start():
        result = quiet(subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=600,
                                      stdin=subprocess.DEVNULL))
    if result.returncode:
        pytest.fail('a wheel-content command failed')
    return result


def test_wheel_carries_cli_and_runs_from_a_clean_venv(tmp_path):
    env = QuietEnv(os.environ)
    for key in ('PYTHONPATH', 'PYTHONHOME', 'PIP_TARGET', 'PIP_PREFIX', 'PIP_USER', 'APU_TOKEN_FILE'):
        env.pop(key, None)
    source = tmp_path / 'source'
    source.mkdir()
    for name in ('pyproject.toml', 'README.md', 'LICENSE', 'NOTICE'):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / 'apuq', source / 'apuq', ignore=shutil.ignore_patterns('__pycache__'))
    wheels = tmp_path / 'wheels'
    run([sys.executable, '-m', 'pip', 'wheel', '--disable-pip-version-check', '--no-deps',
         '--wheel-dir', str(wheels), str(source)], tmp_path, env)
    wheel, = wheels.glob('apuq-*.whl')
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        metadata = next(archive.read(n).decode() for n in names if n.endswith('.dist-info/METADATA'))
    tree = {f'apuq/cli/{p.name}' for p in (ROOT / 'apuq' / 'cli').glob('*.py')}
    assert tree and tree <= names, 'an apuq/cli/*.py file of the tree is missing from the wheel'
    assert 'Requires-Dist: keyring>=24' in metadata.splitlines(), 'the wheel does not require keyring>=24'
    venv = tmp_path / 'venv'
    run([sys.executable, '-m', 'venv', str(venv)], tmp_path, env)
    python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    cli = venv / ('Scripts/apuq.exe' if os.name == 'nt' else 'bin/apuq')
    run([str(python), '-I', '-m', 'pip', 'install', '--disable-pip-version-check', str(wheel)], tmp_path, env)
    help_lists_server = 'server' in run([str(cli), '--help'], tmp_path, env).stdout
    assert help_lists_server, 'installed apuq --help does not list server'
    run([str(python), '-I', '-c', 'import apuq.cli.tree, pathlib, sys; '
         'assert pathlib.Path(apuq.cli.tree.__file__).is_relative_to(sys.prefix)'], tmp_path, env)
