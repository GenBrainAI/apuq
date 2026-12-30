"""Read the immutable pre-protocol 1.1.0 release without importing current APUQ."""
import json
import os
import sys
import subprocess
from quiet_env import QuietEnv, quiet, quiet_start
import tarfile
from pathlib import Path

import pytest

RELEASE_1_1_0 = '26f74fec87ef686b10c11c75ce5f15cf8e1f673d'
REPO = Path(__file__).resolve().parents[1]


def archive_release(repo, revision, archive):
    env = QuietEnv({**os.environ, 'GIT_NO_LAZY_FETCH': '1'})
    try:
        with quiet_start():
            result = quiet(subprocess.run(['git', '--no-replace-objects', '-C', str(repo),
                                          'archive', '--format=tar', '-o', str(archive),
                                          revision, '--', 'apuq', 'pyproject.toml', 'README.md',
                                          'CHANGELOG.md', 'docs/api/openapi.yaml',
                                          'tools/check-release.py'], env=env, capture_output=True))
    except RuntimeError:
        raise RuntimeError('pinned release archive failed to start or finish') from None
    passed = result.returncode == 0
    assert passed, 'pinned 1.1.0 objects must be available locally without replacements or fetching'


@pytest.fixture(scope='module')
def release_1_1_0(tmp_path_factory):
    root = tmp_path_factory.mktemp('release-1.1.0')
    archive = root / 'source.tar'
    archive_release(REPO, RELEASE_1_1_0, archive)
    with tarfile.open(archive) as source:
        source.extractall(root, filter='data')
    archive.unlink()
    return root


def snapshot_versions(root, tmp_path):
    code = """
import hashlib, json, sys
from pathlib import Path
import apuq
from apuq.http import create_app
from fastapi.testclient import TestClient
assert Path(apuq.__file__).resolve().parent == Path.cwd() / 'apuq'
app = create_app(sys.argv[1], {hashlib.sha256(b't').hexdigest(): 'o'})
with TestClient(app) as client:
    print(json.dumps({'package': apuq.__version__, 'served': client.get('/openapi.json').json()['info']['version']}))
"""
    try:
        with quiet_start():
            result = quiet(subprocess.run([sys.executable, '-c', code, str(tmp_path / 'historic.db')],
                                         cwd=root, capture_output=True, text=True))
    except RuntimeError:
        # contextlib.__exit__ keeps the original exception in a local even when
        # its chain is suppressed; discard those frames at this boundary too.
        raise RuntimeError('pinned release probe failed to start or finish') from None
    passed = result.returncode == 0
    assert passed, 'pinned release import and served OpenAPI probe failed'
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError):
        raise AssertionError('pinned release probe returned invalid JSON') from None
