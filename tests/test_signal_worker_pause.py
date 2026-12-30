"""J15 GAP-5: `apu worker pause/resume NAME` stops and continues ONE checked worker pid through local.signal_worker.

signal_worker takes an optional signal from {SIGTERM, SIGSTOP, SIGCONT} (default SIGTERM, so `worker stop` is
unchanged) and sends it only after the record, the lock owner and the process start time agree, as stop does. Any
other signal is refused before any check or kill, so this cannot become a general kill path. Red at 313b3783:
signal_worker takes no signal argument.
"""
import os
import signal
import subprocess
import sys

import pytest

from apuq.cli import local
from apuq.cli.out import CliError
from test_presence_lock import worker  # noqa: F401 - the real locked child fixture

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX signals and locks')


def test_stop_then_continue_the_one_checked_pid(worker):
    proc, directory, record = worker
    assert local.signal_worker('stocks', 'stocks-w1', signal.SIGSTOP)
    _, status = os.waitpid(proc.pid, os.WUNTRACED)
    assert os.WIFSTOPPED(status) and os.WSTOPSIG(status) == signal.SIGSTOP
    assert local.worker_running('stocks', 'stocks-w1')  # a paused worker keeps its lock
    assert local.signal_worker('stocks', 'stocks-w1', signal.SIGCONT)
    _, status = os.waitpid(proc.pid, os.WCONTINUED)
    assert os.WIFCONTINUED(status)
    assert proc.poll() is None and local.worker_running('stocks', 'stocks-w1')


def test_default_is_still_sigterm(worker):
    proc, directory, record = worker
    assert local.signal_worker('stocks', 'stocks-w1')  # KN for the new argument: stop's behaviour is unchanged
    assert proc.wait(timeout=10) == -signal.SIGTERM


@pytest.mark.parametrize('sig', [signal.SIGKILL, signal.SIGINT, signal.SIGHUP, 0, -1, 9999, 'SIGSTOP', 19.0, True])
def test_other_signals_are_refused_before_any_kill(worker, sig, monkeypatch):
    proc, directory, record = worker
    # Refused before the record is read, so before any check or kill (os.kill is not patched: the fixture's
    # teardown needs the real one).
    monkeypatch.setattr(local, 'read_presence', lambda *a: pytest.fail('read the record for a refused signal'))
    with pytest.raises(ValueError):
        local.signal_worker('stocks', 'stocks-w1', sig)
    assert proc.poll() is None


def test_pause_refuses_a_changed_record_and_stops_nothing(worker):
    proc, directory, record = worker
    other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    try:
        local.write_presence('stocks', 'stocks-w1', {**record, 'pid': other.pid,
                                                     'started_at': local.process_start(other.pid)})
        with pytest.raises(CliError):
            local.signal_worker('stocks', 'stocks-w1', signal.SIGSTOP)
        pid, _ = os.waitpid(other.pid, os.WUNTRACED | os.WNOHANG)
        assert pid == 0 and other.poll() is None  # not stopped, not ended
    finally:
        other.kill()
        other.wait(timeout=10)


def test_pause_of_an_absent_worker_is_false(tmp_path, monkeypatch):
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    local.worker_dir('stocks', create=True)
    assert local.signal_worker('stocks', 'stocks-w9', signal.SIGSTOP) is False
