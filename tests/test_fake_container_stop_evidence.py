"""Deterministic slow/absent shutdown receipts for the actual embedded stop helper."""
import ast
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_fix_g085_d4_m5_check_routes import FAKE


def stop_model(tmp_path, publish_after):
    receipt = tmp_path / 'exited'
    ticks, signals = [], []
    def pause(seconds):
        ticks.append(seconds)
        if publish_after is not None and len(ticks) == publish_after:
            receipt.write_text('reaped')
    node = next(n for n in ast.parse(FAKE).body if isinstance(n, ast.FunctionDef) and n.name == 'stop')
    namespace = {
        'broker': lambda *request: signals.append(request),
        'os': SimpleNamespace(killpg=lambda *args: signals.append(('killpg', *args)),
                              kill=lambda *args: signals.append(('kill', *args))),
        'signal': signal, 'pathlib': __import__('pathlib'),
        'time': SimpleNamespace(monotonic=lambda: len(ticks) * .05, sleep=pause),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<actual fake docker stop>', 'exec'), namespace)
    return namespace['stop'], {'name': 'kp', 'exited': str(receipt)}, receipt, ticks, signals


def test_slow_shutdown_must_publish_before_stop_returns(tmp_path):
    stop, container, receipt, ticks, signals = stop_model(tmp_path, 101)
    stop(container)
    assert receipt.exists(), 'stop returned before the server was reaped'
    assert len(ticks) == 101, 'slow shutdown was not observed'
    assert signals == [('stop', 'kp')]  # through the broker that owns the server, never os.killpg


def test_missing_shutdown_receipt_is_a_watchdog_failure(tmp_path):
    stop, container, receipt, ticks, signals = stop_model(tmp_path, None)
    with pytest.raises(AssertionError, match='server shutdown watchdog expired'):
        stop(container)
    assert not receipt.exists()


def test_already_reaped_server_needs_no_signal(tmp_path):
    stop, container, receipt, ticks, signals = stop_model(tmp_path, None)
    receipt.write_text('reaped')
    stop(container)
    assert signals == [], 'already reaped server must not be signalled by a stale pid'
    assert ticks == []
