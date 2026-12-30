"""Controls for deployment, historical parsing and top-level compatibility."""
import ast
from pathlib import Path
import subprocess
import traceback

import pytest
import release_snapshot
from test_response_bodies import queue_compat_body

MARKER = 'synthetic-snapshot-output-' + 'Y' * 64


def test_kind_missing_queue_check_accepts_served_refusal():
    path = Path(__file__).resolve().parents[1] / 'tools/kind-aws-check.py'
    tree = ast.parse(path.read_text())
    predicate = next(n.args[0] for n in ast.walk(tree) if isinstance(n, ast.Call)
                     and isinstance(n.func, ast.Name) and n.func.id == 'require'
                     and "known missing queue accepted" in ast.unparse(n))
    def accepts(status, error="MissingGrant"):
        return eval(compile(ast.Expression(predicate), str(path), 'eval'),
                    {'missing_status': status, 'missing_body': {'error': error}})
    assert accepts(403)
    assert not accepts(404)
    assert not accepts(200)
    assert not accepts(403, "RoleRefused")


def test_top_level_protocol_span_preserves_nested_protocol():
    body = '{"name":"q", "protocol" : "goals","nested":{"protocol":"goals"}}'
    assert queue_compat_body({'name': 'get queue', 'body': body}) == '{"name":"q","nested":{"protocol":"goals"}}'


@pytest.mark.parametrize('mode', ['parse', 'launch', 'archive-launch'])
def test_snapshot_failures_suppress_child_output_and_frames(mode, tmp_path, monkeypatch):
    def run(*args, **kwargs):
        child_output = MARKER
        if mode.endswith('launch'):
            raise OSError(child_output)
        return subprocess.CompletedProcess(args, 0, child_output, '')
    monkeypatch.setattr(release_snapshot.subprocess, 'run', run)
    try:
        if mode == 'archive-launch':
            release_snapshot.archive_release(tmp_path, 'revision', tmp_path / 'release.tar')
        else:
            release_snapshot.snapshot_versions(tmp_path, tmp_path)
    except Exception as error:
        report = ''.join(traceback.TracebackException(type(error), error,
            error.__traceback__.tb_next, capture_locals=True).format())
    else:
        raise AssertionError('forced snapshot failure was swallowed')
    assert MARKER not in report, 'snapshot failure printed synthetic child output'
