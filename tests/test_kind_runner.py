"""Failure controls for kind orchestration; no container or cloud execution."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def runner(tmp_path):
    spec = importlib.util.spec_from_file_location('kind_runner', ROOT / 'tools/m5-kind-check.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = tmp_path
    (tmp_path / 'tools').mkdir()
    (tmp_path / 'tools/kind-aws-check.py').write_text('def main(): return {"token": 200}\n')
    return module


def fresh_image_check(tmp_path):
    """Mock subprocess.run: the image check writes THIS attempt's result, as the real runner does."""
    def run(args, **kwargs):
        if args[-1].endswith('m5-image-check.py'):
            (tmp_path / '.m5-image-result.json').write_text(json.dumps({'image_id': 'sha256:' + 'a' * 64}))
    return run


def test_build_failure_stops_before_kind_creation(tmp_path, monkeypatch):
    module = runner(tmp_path)
    calls = []
    monkeypatch.setattr(module, 'run', lambda *args: calls.append(args) or '')
    def fail(args, **kwargs):
        if args[-1].endswith('m5-image-check.py'):
            raise subprocess.CalledProcessError(37, args)
    monkeypatch.setattr(module.subprocess, 'run', fail)
    with pytest.raises(subprocess.CalledProcessError):
        module.main()
    assert calls == [('kind', 'get', 'clusters')]
    assert not (tmp_path / '.m5-kind-result.json').exists()


@pytest.mark.parametrize('failure', ['delete-command', 'leftover'])
def test_cleanup_failure_never_publishes_a_kind_pass(tmp_path, monkeypatch, capsys, failure):
    module = runner(tmp_path)
    monkeypatch.setattr(module.subprocess, 'run', fresh_image_check(tmp_path))
    calls = []
    def run(*args):
        calls.append(args)
        if args[:3] == ('kind', 'delete', 'cluster') and failure == 'delete-command':
            raise subprocess.CalledProcessError(1, args)
        if args == ('kind', 'get', 'clusters') and len(calls) > 1 and failure == 'leftover':
            return 'apuq-review'
        return ''
    monkeypatch.setattr(module, 'run', run)
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        module.main()
    assert not (tmp_path / '.m5-kind-result.json').exists()
    assert 'cluster_cleanup' not in capsys.readouterr().out

@pytest.mark.parametrize('phase', ['create', 'load'])
def test_failed_kind_setup_still_cleans_owned_cluster(tmp_path, monkeypatch, phase):
    module = runner(tmp_path)
    monkeypatch.setattr(module.subprocess, 'run', fresh_image_check(tmp_path))
    calls = []
    def run(*args):
        calls.append(args)
        if args[:2] == ('kind', phase):
            raise subprocess.CalledProcessError(1, args)
        return ''
    monkeypatch.setattr(module, 'run', run)
    with pytest.raises(subprocess.CalledProcessError):
        module.main()
    assert ('kind', 'delete', 'cluster', '--name', 'apuq-review') in calls
    assert not (tmp_path / '.m5-kind-result.json').exists()


def test_existing_cluster_is_never_reused_or_deleted(tmp_path, monkeypatch):
    module = runner(tmp_path)
    calls = []
    monkeypatch.setattr(module, 'run', lambda *args: calls.append(args) or 'apuq-review')
    with pytest.raises(RuntimeError, match='refuse'):
        module.main()
    assert calls == [('kind', 'get', 'clusters')]


STALE = json.dumps({'image_id': 'sha256:' + 'b' * 64, 'note': 'from an earlier attempt'})


def test_existing_cluster_refusal_leaves_no_stale_image_result(tmp_path, monkeypatch):
    module = runner(tmp_path)
    (tmp_path / '.m5-image-result.json').write_text(STALE)
    monkeypatch.setattr(module, 'run', lambda *args: 'apuq-review')
    with pytest.raises(RuntimeError, match='refuse'):
        module.main()
    assert not (tmp_path / '.m5-image-result.json').exists()
    assert not (tmp_path / '.m5-kind-result.json').exists()


def test_check_aws_failure_leaves_no_stale_image_result(tmp_path, monkeypatch):
    module = runner(tmp_path)
    (tmp_path / '.m5-image-result.json').write_text(STALE)
    monkeypatch.setattr(module, 'run', lambda *args: '')
    def fail(args, **kwargs):
        if args[-1].endswith('check-aws.py'):
            raise subprocess.CalledProcessError(1, args)
    monkeypatch.setattr(module.subprocess, 'run', fail)
    with pytest.raises(subprocess.CalledProcessError):
        module.main()
    assert not (tmp_path / '.m5-image-result.json').exists()


def test_missing_jsonschema_refuses_before_any_kind_or_docker_call(tmp_path, monkeypatch):
    module = runner(tmp_path)
    (tmp_path / '.m5-image-result.json').write_text(STALE)
    calls = []
    monkeypatch.setattr(module, 'run', lambda *args: calls.append(args) or '')
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: calls.append(a))
    real = module.importlib.util.find_spec
    monkeypatch.setattr(module.importlib.util, 'find_spec', lambda name, *a: None if name == 'jsonschema' else real(name, *a))
    with pytest.raises(RuntimeError, match='missing prerequisite: jsonschema'):
        module.main()
    assert calls == []
    assert not (tmp_path / '.m5-image-result.json').exists()
