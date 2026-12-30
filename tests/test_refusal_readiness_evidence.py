"""Scheduling gaps are not evidence that the refusal-test server is unready."""
from types import SimpleNamespace

import pytest
import test_refusal_records as subject


@pytest.mark.parametrize('mode', ['before-first-probe', 'between-probes', 'ready', 'never-ready', 'exited'])
def test_refusal_fixture_uses_readiness_evidence(monkeypatch, tmp_path, mode):
    state = {'now': 0, 'clock_reads': 0, 'probes': 0, 'cleanup': []}

    def monotonic():
        state['clock_reads'] += 1
        if mode in {'before-first-probe', 'never-ready'} and state['clock_reads'] > 1:
            state['now'] = 61
        return state['now']

    def pause(_delay):
        state['now'] += 61  # deterministic scheduler gap, no real sleep

    def health(*args, **kwargs):
        state['probes'] += 1
        if mode == 'before-first-probe':
            state['now'] = 61
        pending = mode == 'never-ready' or (mode == 'between-probes' and state['probes'] == 1)
        return SimpleNamespace(status_code=503 if pending else 200)

    class Process:
        def poll(self):
            return 7 if mode == 'exited' else None
        def terminate(self):
            state['cleanup'].append('terminate')
        def wait(self, *args, **kwargs):
            state['cleanup'].append('exit observed')
            return 0
        def kill(self):
            state['cleanup'].append('kill')

    # Replace only this fixture module's clock, not pytest's or a watchdog thread's.
    monkeypatch.setattr(subject, 'time', SimpleNamespace(monotonic=monotonic, sleep=pause))
    monkeypatch.setattr(subject.httpx, 'get', health)
    monkeypatch.setattr(subject.subprocess, 'Popen', lambda *args, **kwargs: Process())
    monkeypatch.setattr(subject, '_free_port', lambda: 12345)

    if mode in {'never-ready', 'exited'}:
        reason = 'server did not become ready' if mode == 'never-ready' else None
        with pytest.raises(AssertionError, match=reason):
            with subject.server(tmp_path / 'data'):
                pytest.fail('fixture yielded without readiness evidence')
    else:
        with subject.server(tmp_path / 'data') as (url, *_):
            assert url == 'http://127.0.0.1:12345'
            assert state['probes'] > 0, 'fixture yielded without a health response'
        if mode in {'before-first-probe', 'between-probes'}:
            assert state['now'] > 60, 'control did not cross the original readiness deadline'
    if mode == 'exited':
        assert state['probes'] == 0, 'exited child must be refused before a health query'
    assert 'exit observed' in state['cleanup'], 'fixture did not finish child cleanup'
