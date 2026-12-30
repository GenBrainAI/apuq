"""Controlled startup/exit observations for the shared real-server fixture."""
import io
import subprocess
from types import SimpleNamespace

import httpx
import pytest
import conftest


@pytest.mark.parametrize('mode', ['timeout', 'exited', 'ready'])
def test_server_observes_exit_and_closes_pipe_on_every_path(monkeypatch, tmp_path, mode):
    events = []
    class Process:
        stdout = io.BytesIO(b'controlled server diagnostic')
        def poll(self):
            return 7 if mode == 'exited' else None
        def terminate(self):
            events.append('terminate')
        def kill(self):
            events.append('kill')
        def wait(self, timeout):
            events.append('wait')
            if mode == 'timeout' and events.count('wait') == 1:
                raise subprocess.TimeoutExpired('synthetic', timeout)
            events.append('exit observed')
            return 0
    process = Process()
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: process)
    monkeypatch.setattr(conftest, '_free_port', lambda: 12345)
    monkeypatch.setenv('APUQ_TEST_SERVE_TIMEOUT', '120')
    clock = iter([0, 121])
    monkeypatch.setattr('time.monotonic', lambda: next(clock))
    monkeypatch.setattr('time.sleep', lambda delay: pytest.fail('model must not sleep'))
    monkeypatch.setattr(httpx, 'get', lambda *a, **k: SimpleNamespace(status_code=200 if mode == 'ready' else 503))
    fixture = conftest.server.__wrapped__(SimpleNamespace(mktemp=lambda name: tmp_path))
    if mode == 'ready':
        assert next(fixture).url == 'http://127.0.0.1:12345'
        fixture.close()
    else:
        reason = 'did not answer /healthz within 120 s' if mode == 'timeout' else 'apuq serve exited'
        with pytest.raises(RuntimeError, match=reason):
            next(fixture)
    assert 'exit observed' in events, 'fixture must observe child exit before returning'
    assert process.stdout.closed, 'fixture must close its owned output pipe'
    if mode == 'timeout':
        assert events == ['terminate', 'wait', 'kill', 'wait', 'exit observed']
