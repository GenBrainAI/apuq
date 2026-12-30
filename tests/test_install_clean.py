"""G031: the built wheel must bring its HTTP runtime into a genuinely empty venv.

Requires package-index access for build/runtime dependencies. No system-site-packages or
checkout imports are allowed in the installed smoke test.
"""
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from quiet_env import quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
# Explicit ids: an id built from the path changes with it (pytest 9.2 replaces one over 100
# characters with `interpreter0`, and a non-ASCII path is escaped), and the HOME pip-cache probe
# selects the `current` case by node id.
INTERPRETERS = [pytest.param(sys.executable, id='current')]
python312 = shutil.which('python3.12')
if python312 and Path(python312).resolve() != Path(sys.executable).resolve():
    INTERPRETERS.append(pytest.param(python312, id='python3.12'))


class QuietEnv(dict):
    """The child environment; its repr never shows the values, so a failing assertion, or `-l`, cannot
    print a credential the outer environment holds (apuq #104 CSO N1)."""

    def __repr__(self):
        return f'<environment: {len(self)} variables>'


def run(command, cwd, env):
    with quiet_start():
        result = quiet(subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                                      timeout=180))
    if result.returncode:
        pytest.fail("clean-install command failed")
    return result


@pytest.mark.parametrize('interpreter', INTERPRETERS)
def test_wheel_installs_http_runtime_in_empty_venv(tmp_path, interpreter):
    env = QuietEnv(os.environ)
    for key in ('PYTHONPATH', 'PYTHONHOME', 'PIP_TARGET', 'PIP_PREFIX', 'PIP_USER'):
        env.pop(key, None)
    source = tmp_path / 'source'
    source.mkdir()
    for name in ('pyproject.toml', 'README.md'):
        shutil.copy2(ROOT / name, source / name)
    shutil.copytree(ROOT / 'apuq', source / 'apuq', ignore=shutil.ignore_patterns('__pycache__'))
    wheels = tmp_path / 'wheels'
    run([sys.executable, '-m', 'pip', 'wheel', '--disable-pip-version-check', '--no-deps',
         '--wheel-dir', str(wheels), str(source)], tmp_path, env)
    wheel, = wheels.glob('apuq-*.whl')
    venv = tmp_path / 'venv'
    run([interpreter, '-m', 'venv', str(venv)], tmp_path, env)
    python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    cli = venv / ('Scripts/apuq.exe' if os.name == 'nt' else 'bin/apuq')
    run([str(python), '-I', '-c',
         "import importlib.util; assert importlib.util.find_spec('fastapi') is None"], tmp_path, env)
    run([str(python), '-I', '-m', 'pip', 'install', '--disable-pip-version-check', str(wheel)], tmp_path, env)
    # The requested known-negative: current main installs its wheel, but this import fails.
    run([str(python), '-I', '-c',
         'import apuq.http, uvicorn, pathlib, sys; '
         'assert pathlib.Path(apuq.http.__file__).is_relative_to(sys.prefix)'], tmp_path, env)
    run([str(python), '-I', '-m', 'pip', 'check'], tmp_path, env)
    lists_serve = 'serve' in run([str(cli), '--help'], tmp_path, env).stdout
    assert lists_serve, 'installed apuq --help does not list serve'
    lists_tokens = '--tokens' in run([str(cli), 'serve', '--help'], tmp_path, env).stdout
    assert lists_tokens, 'installed apuq serve --help does not list --tokens'

    token = secrets.token_urlsafe(48)
    token_file = tmp_path / 'tokens.json'
    token_file.write_text(json.dumps({
        'version': 1,
        'identities': {'install-check': hashlib.sha256(token.encode('ascii')).hexdigest()},
    }))
    credential_absent = token not in token_file.read_text()
    assert credential_absent, 'credential found in output or store'
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    with quiet_start():
        process = subprocess.Popen([str(cli), 'serve', '--db', str(tmp_path / 'queue.db'),
                                    '--tokens', str(token_file), '--port', str(port)],
                                   cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + float(os.environ.get('APUQ_TEST_SERVE_TIMEOUT', '120'))
        while True:
            assert process.poll() is None, 'installed apuq serve exited before readiness'
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=1) as response:
                    assert response.status == 200
                    assert json.load(response) == {'status': 'ok'}
                break
            except (urllib.error.URLError, TimeoutError):
                assert time.monotonic() < deadline, 'installed server did not become ready'
                time.sleep(0.1)
        url = f'http://127.0.0.1:{port}/whoami'
        request = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}'})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert json.load(response) == {'identity': 'install-check'}
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(url, timeout=5)
        assert error.value.code == 401
    finally:
        process.terminate()
        try:
            output, _ = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate(timeout=10)
        credential_absent = token.encode() not in output
        assert credential_absent, 'credential found in output or store'
