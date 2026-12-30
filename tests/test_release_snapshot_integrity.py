"""A pinned archive must use only local, unreplaced Git objects."""
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from quiet_env import quiet
from release_snapshot import archive_release


def git(repo, *args, input=None, check=True):
    result = quiet(subprocess.run(['git', '-C', str(repo), *args], input=input,
                                 capture_output=True, text=True))
    if check:
        passed = result.returncode == 0
        assert passed, 'disposable Git fixture command failed'
    return result.stdout.strip()


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    (repo / 'apuq').mkdir()
    (repo / 'apuq' / '__init__.py').write_text('ORIGINAL\n')
    for name in ('pyproject.toml', 'README.md', 'CHANGELOG.md',
                 'docs/api/openapi.yaml', 'tools/check-release.py'):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('snapshot fixture\n')
    git(repo, 'add', '.')
    git(repo, '-c', 'user.name=Snapshot', '-c', 'user.email=snapshot@example.invalid', 'commit', '-qm', 'snapshot')
    return repo, git(repo, 'rev-parse', 'HEAD'), git(repo, 'rev-parse', 'HEAD:apuq/__init__.py')


def test_archive_ignores_replacement_blob(source, tmp_path, monkeypatch):
    monkeypatch.delenv('GIT_NO_REPLACE_OBJECTS', raising=False)
    monkeypatch.delenv('GIT_REPLACE_REF_BASE', raising=False)
    repo, revision, original = source
    replacement = git(repo, 'hash-object', '-w', '--stdin', input='REPLACED\n')
    git(repo, 'replace', original, replacement)
    assert git(repo, 'show', revision + ':apuq/__init__.py') == 'REPLACED'
    archive = tmp_path / 'snapshot.tar'
    archive_release(repo, revision, archive)
    with tarfile.open(archive) as result:
        assert result.extractfile('apuq/__init__.py').read() == b'ORIGINAL\n'


def test_missing_promisor_object_fails_without_fetch(source, tmp_path, monkeypatch):
    monkeypatch.delenv('GIT_NO_LAZY_FETCH', raising=False)
    repo, revision, blob = source
    marker = tmp_path / 'fetch-attempted'
    probe = tmp_path / 'upload-pack-probe'
    probe.write_text('#!' + sys.executable + '\nfrom pathlib import Path\n'
                     + f'Path({str(marker)!r}).write_text("fetch attempted")\nraise SystemExit(1)\n')
    probe.chmod(0o700)
    git(repo, 'config', 'remote.origin.url', repo.as_uri())
    git(repo, 'config', 'remote.origin.uploadpack', str(probe))
    git(repo, 'config', 'protocol.file.allow', 'always')
    git(repo, 'config', 'remote.origin.promisor', 'true')
    git(repo, 'config', 'extensions.partialClone', 'origin')
    # Prove the local-only fetch instrument runs, then clear its receipt.
    git(repo, 'fetch', 'origin', check=False)
    assert marker.read_text() == 'fetch attempted'
    marker.unlink()
    (repo / '.git' / 'objects' / blob[:2] / blob[2:]).unlink()
    with pytest.raises(AssertionError, match='pinned'):
        archive_release(repo, revision, tmp_path / 'missing.tar')
    assert not marker.exists(), 'archive attempted a promisor fetch'
