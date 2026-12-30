"""Execute the documented initializer against synthetic hash documents only."""
import json
from pathlib import Path
import stat

import pytest

ROOT = Path(__file__).resolve().parents[1]


def initialize(tmp_path, monkeypatch, document):
    example = json.loads((ROOT / 'docs/examples/aws/ecs-task-definition.json').read_text())
    code = example['Properties']['ContainerDefinitions'][0]['Command'][0]
    code = code.replace("'/data'", repr(str(tmp_path))).replace("'/data/tokens.json'", repr(str(tmp_path / 'tokens.json')))
    monkeypatch.setenv('APUQ_TOKEN_DOCUMENT', document)
    exec(compile(code, '<documented-ecs-initializer>', 'exec'), {})


def test_existing_world_readable_pending_file_cannot_set_published_permissions(tmp_path, monkeypatch):
    pending = tmp_path / '.tokens.pending'
    pending.write_text('synthetic old fixture')
    pending.chmod(0o644)
    document = json.dumps({'version': 1, 'identities': {'synthetic': '0' * 64}})
    initialize(tmp_path, monkeypatch, document)
    final = tmp_path / 'tokens.json'
    assert final.read_text() == document
    assert stat.S_IMODE(final.stat().st_mode) == 0o600
    assert pending.read_text() == 'synthetic old fixture'
    assert not list(tmp_path.glob('.tokens-*'))


def test_invalid_document_keeps_existing_file_and_removes_new_temp(tmp_path, monkeypatch):
    final = tmp_path / 'tokens.json'
    final.write_text('previous fixture')
    with pytest.raises(ValueError):
        initialize(tmp_path, monkeypatch, '{"version": 99}')
    assert final.read_text() == 'previous fixture'
    assert not list(tmp_path.glob('.tokens-*'))


def test_original_initializer_reproduces_the_permission_bug(tmp_path, monkeypatch):
    pending = tmp_path / '.tokens.pending'
    pending.write_text('synthetic old fixture')
    pending.chmod(0o644)
    document = json.dumps({'version': 1, 'identities': {'synthetic': '0' * 64}})
    monkeypatch.setenv('APUQ_TOKEN_DOCUMENT', document)
    # Original 7bc08b3 initializer, isolated to the test directory.
    code = "import os,pathlib; from apuq.http import load_tokens; p=pathlib.Path('/data/.tokens.pending'); os.umask(0o077); p.write_text(os.environ.pop('APUQ_TOKEN_DOCUMENT')); load_tokens(str(p)); p.replace('/data/tokens.json')"
    code = code.replace('/data/', str(tmp_path) + '/')
    import os
    old_mask = os.umask(0o077)
    try:
        exec(compile(code, '<original-initializer-control>', 'exec'), {})
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE((tmp_path / 'tokens.json').stat().st_mode) == 0o644
