"""Off Linux, _ancestors reads the process table once (#159 r3 NIT-1).

It ran ``ps -o ppid= -p <pid>`` once per level: up to 64 processes and 64 x 5 s of timeout on one `worker stop`.
It now runs one ``ps -A -o pid=,ppid=`` and walks that map, keeping the 64-step bound and the parent-always rule.
The fake ps here answers both shapes, so the old code is measured by its call count, not by a crash.
"""
import subprocess
import sys

import pytest

from apuq.cli import local

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX process tree')

START = 1000


def _fake_ps(monkeypatch, parents, fail=False):
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        if fail:
            raise OSError('ps is not there')
        if argv[:2] == ['ps', '-A']:
            out = ''.join(f'{p:>6} {pp:>6}\n' for p, pp in parents.items())
        else:
            out = f'{parents[int(argv[-1])]:>6}\n' if int(argv[-1]) in parents else ''
        return subprocess.CompletedProcess(argv, 0, out, '')

    monkeypatch.setattr(local.sys, 'platform', 'darwin')
    monkeypatch.setattr(local.subprocess, 'run', run)
    monkeypatch.setattr(local.os, 'getppid', lambda: START)
    return calls


def _chain(n):
    """START -> START+1 -> ... -> START+n-1 -> 1, plus unrelated processes."""
    parents = {START + i: START + i + 1 for i in range(n - 1)}
    parents[START + n - 1] = 1
    parents.update({1: 0, 5000: 1, 5001: 5000})
    return parents


def test_ten_ancestors_take_one_ps_read(monkeypatch):
    calls = _fake_ps(monkeypatch, _chain(10))
    assert local._ancestors() == set(range(START, START + 10))
    assert len(calls) == 1, calls  # was 10: one ps per level


def test_the_64_step_bound_holds_with_one_read(monkeypatch):
    calls = _fake_ps(monkeypatch, _chain(100))
    assert local._ancestors() == set(range(START, START + local._ANCESTOR_DEPTH))
    assert len(calls) == 1, calls  # was 64


def test_known_negative_ps_failing_still_refuses_the_parent(monkeypatch):
    # KN: no table read means only the direct parent is known, and it is still refused (parent always).
    calls = _fake_ps(monkeypatch, {}, fail=True)
    assert local._ancestors() == {START}
    assert len(calls) == 1, calls


def test_known_negative_a_cycle_stops(monkeypatch):
    calls = _fake_ps(monkeypatch, {START: START + 1, START + 1: START})
    assert local._ancestors() == {START, START + 1}
    assert len(calls) <= 2, calls


def test_known_negative_a_malformed_line_is_skipped_not_fatal(monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        out = '  PID  PPID\nnot a row\n  1000  1001\n  1001  1\n 77\n'
        if argv[:2] != ['ps', '-A']:
            out = {'1000': '1001\n', '1001': '1\n'}.get(argv[-1], '')
        return subprocess.CompletedProcess(argv, 0, out, '')

    monkeypatch.setattr(local.sys, 'platform', 'darwin')
    monkeypatch.setattr(local.subprocess, 'run', run)
    monkeypatch.setattr(local.os, 'getppid', lambda: START)
    assert local._ancestors() == {START, START + 1}


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='the Linux path reads /proc')
def test_known_negative_linux_reads_proc_and_never_runs_ps(monkeypatch):
    calls = []
    monkeypatch.setattr(local.subprocess, 'run', lambda argv, **kw: calls.append(argv))
    assert len(local._ancestors()) >= 1
    assert calls == []
