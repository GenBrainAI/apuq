"""signal_worker never signals pid 0 or 1, a pid outside pid_t, or its own parent (ks NIT-3; #156 CSO NIT-1/2).

os.kill(0, sig) signals this process's own group, and os.kill(1, sig) targets init. read_presence already refuses a
record with pid <= 1, but the kill site did not check it again: on macOS ``ps -o lstart= -p 0`` answers for
kernel_task, so process_start(0) is not None and only the record reader stood between a pid-0 record and a group
kill. The kill site now refuses pid <= 1 itself. os.kill is a spy in every test here: nothing is ever signalled.
"""
import json
import os
import signal
import sys

import pytest

from apuq.cli import local
from apuq.cli.out import CliError

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX signals and locks')

STARTED = 'Mon_Dec_15_10:00:00_2026'  # the shape macOS ps gives, as for kernel_task
NO_PID = 'has no signallable pid (a worker pid is 2..2147483647)'
PARENT = 'names a parent of this apuq process (the shell or a runner above it)'


def _parent(pid):
    """The test's own reading of a parent pid (Linux /proc, else ps), independent of the code under test."""
    if sys.platform.startswith('linux'):
        try:
            with open(f'/proc/{pid}/stat', encoding='ascii') as f:
                return int(f.read().rsplit(')', 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            return None
    import subprocess
    out = subprocess.run(['ps', '-o', 'ppid=', '-p', str(pid)], capture_output=True, text=True, timeout=5)
    return int(out.stdout.strip()) if out.stdout.strip().isdigit() else None


def _ancestry():
    seen, pid = set(), os.getppid()
    while pid and pid > 1 and pid not in seen:
        seen.add(pid)
        pid = _parent(pid)
    return seen


@pytest.fixture
def kill_spy(monkeypatch):
    calls = []
    monkeypatch.setattr(local.os, 'kill', lambda pid, sig: calls.append((pid, sig)))
    return calls


@pytest.mark.parametrize('pid', [0, 1, -1, True])
@pytest.mark.parametrize('sig', [signal.SIGTERM, signal.SIGSTOP, signal.SIGCONT])
def test_kill_site_refuses_pid_0_and_1_even_when_every_other_check_agrees(pid, sig, kill_spy, tmp_path, monkeypatch):
    # The record, the lock owner and the process start all agree on pid 0/1, as they can on macOS where ps answers
    # for pid 0 (kernel_task) and pid 1 (launchd). Only the kill site's own floor stops the signal. Also pinned:
    # pid -1 (os.kill(-1) signals every process we may signal) and True (a bool is an int equal to 1).
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    local.worker_dir('stocks', create=True)
    record = {'identity': 'stocks-w1', 'queue': 'stocks', 'pid': pid, 'started_at': STARTED,
              'state': 'running', 'last_error': None, 'exit_code': None}
    monkeypatch.setattr(local, 'read_presence', lambda queue, identity: dict(record))
    monkeypatch.setattr(local, 'lock_held', lambda path, **kw: True)
    monkeypatch.setattr(local, 'read_lock_owner', lambda path, **kw: (pid, STARTED))
    monkeypatch.setattr(local, 'process_start', lambda p: STARTED)
    with pytest.raises(CliError, match='not signalled') as caught:
        local.signal_worker('stocks', 'stocks-w1', sig)
    assert kill_spy == []
    assert caught.value.because == f"'stocks-w1' {NO_PID}", caught.value.because  # #157 NIT-2: the real reason


@pytest.mark.parametrize('pid', [0, 1])
def test_a_pid_0_or_1_record_on_disk_is_refused_before_any_kill(pid, kill_spy, tmp_path, monkeypatch):
    # The real record path: a private presence file naming pid 0/1 (written past write_presence's own check).
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    path = local.worker_dir('stocks', create=True) / 'stocks-w1.json'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump({'identity': 'stocks-w1', 'queue': 'stocks', 'pid': pid, 'started_at': STARTED,
                   'state': 'running', 'last_error': None, 'exit_code': None}, f)
    with pytest.raises(CliError):
        local.signal_worker('stocks', 'stocks-w1')
    assert kill_spy == []


def test_known_negative_pid_2_with_agreeing_checks_is_signalled(kill_spy, tmp_path, monkeypatch):
    # KN: the floor is pid <= 1 only; a pid > 1 whose record, lock and start agree still reaches os.kill (the spy).
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    local.worker_dir('stocks', create=True)
    pid = next(p for p in range(2, 99) if p != os.getpid() and p not in _ancestry())
    record = {'identity': 'stocks-w1', 'queue': 'stocks', 'pid': pid, 'started_at': STARTED,
              'state': 'running', 'last_error': None, 'exit_code': None}
    monkeypatch.setattr(local, 'read_presence', lambda queue, identity: dict(record))
    monkeypatch.setattr(local, 'lock_held', lambda path, **kw: True)
    monkeypatch.setattr(local, 'read_lock_owner', lambda path, **kw: (pid, STARTED))
    monkeypatch.setattr(local, 'process_start', lambda p: STARTED)
    assert local.signal_worker('stocks', 'stocks-w1') is True
    assert kill_spy == [(pid, signal.SIGTERM)]


@pytest.fixture
def overflow_kill(monkeypatch):
    # The real os.kill raises OverflowError for a pid outside a C pid_t; this spy does the same and records the call.
    calls = []

    def kill(pid, sig):
        calls.append((pid, sig))
        if not -2**31 <= pid < 2**31:
            raise OverflowError('signed integer is greater than maximum')
    monkeypatch.setattr(local.os, 'kill', kill)
    return calls


def _agreeing(monkeypatch, tmp_path, pid):
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    local.worker_dir('stocks', create=True)
    record = {'identity': 'stocks-w1', 'queue': 'stocks', 'pid': pid, 'started_at': STARTED,
              'state': 'running', 'last_error': None, 'exit_code': None}
    monkeypatch.setattr(local, 'read_presence', lambda queue, identity: dict(record))
    monkeypatch.setattr(local, 'lock_held', lambda path, **kw: True)
    monkeypatch.setattr(local, 'read_lock_owner', lambda path, **kw: (pid, STARTED))
    monkeypatch.setattr(local, 'process_start', lambda p: STARTED)


@pytest.mark.parametrize('pid', [2**31, 2**40, 2**63])
def test_kill_site_refuses_a_pid_outside_pid_t_with_a_cli_error(pid, overflow_kill, tmp_path, monkeypatch):
    # CSO NIT-1 (apuq #156): a pid above any pid_t passed the floor, and os.kill raised OverflowError, not CliError.
    _agreeing(monkeypatch, tmp_path, pid)
    with pytest.raises(CliError, match='not signalled') as caught:
        local.signal_worker('stocks', 'stocks-w1')
    assert overflow_kill == []
    assert caught.value.because == f"'stocks-w1' {NO_PID}", caught.value.because


def test_kill_site_refuses_the_parent_process(kill_spy, tmp_path, monkeypatch):
    # CSO NIT-2 (apuq #156): a record naming our parent (the shell that ran `apuq worker stop`) is refused by name,
    # even when record, lock and start agree. #157 NIT-3: under a parent that is pid 1 the floor already refuses it,
    # so this would not be red-first there; it is skipped, not silently passed.
    if os.getppid() <= 1:
        pytest.skip('the test runner is a child of pid 1: the pid floor covers it, the parent check is not reached')
    _agreeing(monkeypatch, tmp_path, os.getppid())
    with pytest.raises(CliError, match='not signalled') as caught:
        local.signal_worker('stocks', 'stocks-w1')
    assert kill_spy == []
    assert caught.value.because == f"'stocks-w1' {PARENT}", caught.value.because


def test_kill_site_refuses_every_ancestor_not_only_the_parent(kill_spy, tmp_path, monkeypatch):
    # #157 CSO NIT-1: worker -> harness -> shell -> apu: the grandparent and above are refused too.
    above = sorted(_ancestry() - {os.getppid()})
    if not above:
        pytest.skip('the test runner has no ancestor above its parent except pid 1')
    for pid in above:
        _agreeing(monkeypatch, tmp_path, pid)
        with pytest.raises(CliError, match='not signalled') as caught:
            local.signal_worker('stocks', 'stocks-w1')
        assert caught.value.because == f"'stocks-w1' {PARENT}", (pid, caught.value.because)
    assert kill_spy == []


def test_known_negative_a_child_of_this_process_still_reaches_os_kill(kill_spy, tmp_path, monkeypatch):
    # KN: the ancestor walk goes up only; our own child (a real live process) agreeing on every check is signalled.
    import subprocess
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        _agreeing(monkeypatch, tmp_path, child.pid)
        assert local.signal_worker('stocks', 'stocks-w1') is True
        assert kill_spy == [(child.pid, signal.SIGTERM)]
    finally:
        child.kill()
        child.wait()


def test_a_lock_mismatch_keeps_the_lock_reason(kill_spy, tmp_path, monkeypatch):
    # KN for the reasons: a valid non-ancestor pid whose lock owner differs still says the lock does not match.
    pid = next(p for p in range(2, 99) if p != os.getpid() and p not in _ancestry())
    _agreeing(monkeypatch, tmp_path, pid)
    monkeypatch.setattr(local, 'read_lock_owner', lambda path, **kw: (pid, 'other'))
    with pytest.raises(CliError) as caught:
        local.signal_worker('stocks', 'stocks-w1')
    assert caught.value.because == "'stocks-w1' process identity does not match its lock", caught.value.because
    assert kill_spy == []


def test_known_negative_the_largest_pid_t_still_reaches_os_kill(overflow_kill, tmp_path, monkeypatch):
    # KN: the new bound is the pid_t range only; 2**31 - 1 agreeing on every check still reaches os.kill (the spy).
    _agreeing(monkeypatch, tmp_path, 2**31 - 1)
    assert local.signal_worker('stocks', 'stocks-w1') is True
    assert overflow_kill == [(2**31 - 1, signal.SIGTERM)]


def test_the_no_pid_reason_names_pid_t_max_so_the_literal_cannot_drift(kill_spy, tmp_path, monkeypatch):
    # #159 r3 NIT-2: the NO_PID reason is a literal at its raise (the raw-echo guard), so 2147483647 is typed twice.
    # The reason must name str(_PID_T_MAX): a change to the constant without the literal (or back) fails here.
    _agreeing(monkeypatch, tmp_path, local._PID_T_MAX + 1)
    with pytest.raises(CliError, match='not signalled') as caught:
        local.signal_worker('stocks', 'stocks-w1')
    assert kill_spy == []
    assert caught.value.because == f"'stocks-w1' has no signallable pid (a worker pid is 2..{local._PID_T_MAX})", \
        caught.value.because
    assert NO_PID.endswith(f'2..{local._PID_T_MAX})'), NO_PID
