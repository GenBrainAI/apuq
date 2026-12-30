"""T4: real cross-process presence locks and single-pid stop refusal."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from apuq.cli import local
from apuq.cli.out import CliError

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX locks')


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    directory = local.worker_dir('stocks', create=True)
    script = '''import os, sys, time
from pathlib import Path
from apuq.cli import local
fd = local.take_lock(Path(sys.argv[1]), 'stocks-w1')
print('ready', flush=True)
time.sleep(120)
'''
    proc = subprocess.Popen([sys.executable, '-c', script, str(directory / 'stocks-w1.lock')], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == 'ready'
    record = dict(identity='stocks-w1', queue='stocks', pid=proc.pid,
                  started_at=local.process_start(proc.pid), state='running', last_error=None, exit_code=None)
    local.write_presence('stocks', 'stocks-w1', record)
    try:
        yield proc, directory, record
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        proc.stdout.close()


def test_presence_running_then_killed(worker):
    proc, directory, record = worker
    assert local.read_presence('stocks', 'stocks-w1') == record
    assert (directory / 'stocks-w1.json').stat().st_mode & 0o777 == 0o600
    assert local.worker_running('stocks', 'stocks-w1')
    proc.kill()
    proc.wait(timeout=10)
    assert not local.worker_running('stocks', 'stocks-w1')


def test_signal_only_matching_live_pid(worker):
    proc, directory, record = worker
    assert local.signal_worker('stocks', 'stocks-w1')
    assert proc.wait(timeout=10) == -signal.SIGTERM
    assert not local.signal_worker('stocks', 'stocks-w1')


def test_changed_record_pid_refused(worker):
    proc, directory, record = worker
    other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    try:
        local.write_presence('stocks', 'stocks-w1', {**record, 'pid': other.pid, 'started_at': local.process_start(other.pid)})
        with pytest.raises(CliError):
            local.signal_worker('stocks', 'stocks-w1')
        assert other.poll() is None
        assert proc.poll() is None
    finally:
        other.kill()
        other.wait(timeout=10)


@pytest.mark.parametrize('pid', [0, 1, -1])
def test_never_signal_nonpositive_or_init(worker, pid):
    proc, directory, record = worker
    (directory / 'stocks-w1.json').write_text(json.dumps({**record, 'pid': pid}))
    with pytest.raises(CliError):
        local.signal_worker('stocks', 'stocks-w1')
    assert proc.poll() is None


def test_missing_lock_is_error(tmp_path, monkeypatch):
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    with pytest.raises(CliError) as caught:
        local.worker_running('stocks', 'stocks-w1')
    assert caught.value.code == 1
    assert 'stocks-w1.lock' in str(caught.value.because)
    assert not (tmp_path / 'home').exists()


def test_missing_lock_long_home_names_lock(tmp_path, monkeypatch):
    home = tmp_path.joinpath(*(['nested-directory'] * 14), 'home')
    assert len(str(home)) > 200
    monkeypatch.setenv('APUQ_HOME', str(home))
    with pytest.raises(CliError) as caught:
        local.worker_running('stocks', 'stocks-w1')
    assert caught.value.code == 1
    assert 'stocks-w1.lock' in str(caught.value.because)
    assert not home.exists()


@pytest.mark.parametrize('name', ['../escape', '/tmp/escape', '.', '..', 'a/b'])
def test_presence_path_names_refused(tmp_path, monkeypatch, name):
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    with pytest.raises(CliError):
        local.worker_dir(name, create=True)


def test_symlink_worker_directory_refused(tmp_path, monkeypatch):
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    local.local_dir(create=True)
    (tmp_path / 'home' / 'workers').symlink_to(tmp_path)
    with pytest.raises(CliError):
        local.worker_dir('stocks', create=True)


def test_linux_start_is_field_22():
    if not sys.platform.startswith('linux'):
        pytest.skip('Linux field 22')
    fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split()
    assert local.process_start(os.getpid()) == fields[19]


def test_probe_refuses_nonprivate_file(tmp_path):
    path = tmp_path / 'worker.lock'
    path.write_text('')
    path.chmod(0o666)
    with pytest.raises(CliError):
        local.lock_held(path)


def test_presence_redacts_error_token(worker):
    proc, directory, record = worker
    token = 'canary_' * 10
    local.write_presence('stocks', 'stocks-w1', {**record, 'state': 'failed', 'last_error': {
        'reason_code': 'harness_error', 'message': token, 'retry_after': None}})
    assert token not in (directory / 'stocks-w1.json').read_text()
    control = directory / 'canary-control'
    control.write_text(token)
    assert token in control.read_text()
    control.unlink()


def test_record_symlink_refused(worker):
    proc, directory, record = worker
    path = directory / 'stocks-w1.json'
    path.rename(directory / 'other.json')
    path.symlink_to(directory / 'other.json')
    with pytest.raises(CliError):
        local.read_presence('stocks', 'stocks-w1')


def test_changed_start_time_refused(worker):
    proc, directory, record = worker
    local.write_presence('stocks', 'stocks-w1', {**record, 'started_at': 'wrong'})
    with pytest.raises(CliError):
        local.signal_worker('stocks', 'stocks-w1')
    assert proc.poll() is None
