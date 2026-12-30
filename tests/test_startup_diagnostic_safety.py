"""Failed startup must never copy captured server output into an exception."""
import io
import subprocess
from types import SimpleNamespace

import pytest
import conftest


@pytest.mark.parametrize('output', [b'SYNTHETIC_STARTUP_BEARER_MARKER', b''])
def test_failed_startup_has_a_fixed_diagnostic(monkeypatch, tmp_path, output):
    class ExitedProcess:
        stdout = io.BytesIO(output)
        def poll(self):
            return 7
        def terminate(self):
            pass
        def kill(self):
            pass
        def wait(self, timeout):
            return 7
    monkeypatch.setattr(subprocess, 'Popen', lambda *args, **kwargs: ExitedProcess())
    monkeypatch.setattr(conftest, '_free_port', lambda: 12345)
    fixture = conftest.server.__wrapped__(SimpleNamespace(mktemp=lambda name: tmp_path))
    with pytest.raises(RuntimeError) as caught:
        next(fixture)
    marker_absent = 'SYNTHETIC_STARTUP_BEARER_MARKER' not in str(caught.value)
    assert marker_absent, 'startup diagnostic exposed captured output'
    fixed_reason = str(caught.value) == 'apuq serve exited before readiness'
    assert fixed_reason, 'startup diagnostic must use the fixed reason'
