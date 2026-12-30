"""Exercise the live stand-in readiness block with a controlled host clock."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

SOURCE = Path(__file__).with_name('test_fix_g085_d4_m5_check_routes.py')


def readiness_model(ready_after, pending=503, watchdog=120, lose_health=False):
    tree = ast.parse(SOURCE.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
              and n.name == 'test_the_stand_in_container_is_a_real_apuq_serve')
    end = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.Assert)
               and ast.unparse(n.test) == "get(url + '/healthz') == 200")
    start = next(i for i, n in enumerate(fn.body[:end])
                 if isinstance(n, ast.For) or (isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == 'health_deadline' for t in n.targets)))
    state = SimpleNamespace(now=0.0, calls=0, pauses=[])
    def pause(seconds):
        state.pauses.append(seconds)
        state.now += seconds
    def get(url):
        assert url == 'http://synthetic.invalid/healthz'
        state.calls += 1
        if ready_after is not None and state.calls > ready_after:
            return 503 if lose_health and state.calls > ready_after + 1 else 200
        if pending is OSError:
            raise OSError('synthetic startup pending')
        return pending
    namespace = {'get': get, 'url': 'http://synthetic.invalid',
                 'time': SimpleNamespace(monotonic=lambda: state.now, sleep=pause),
                 'os': SimpleNamespace(environ={'APUQ_TEST_SERVE_TIMEOUT': str(watchdog)})}
    def run():
        exec(compile(ast.Module(body=fn.body[start:end + 1], type_ignores=[]),
                     '<live stand-in readiness>', 'exec'), namespace)
    return run, state


@pytest.mark.parametrize('pending', [503, OSError])
def test_delayed_health_is_observed_beyond_the_old_attempt_count(pending):
    run, state = readiness_model(300, pending)
    run()
    assert state.calls == 302, 'readiness and final health check must observe the server'
    assert state.pauses, 'pending responses must yield before probing again'


@pytest.mark.parametrize('pending', [503, OSError])
def test_never_ready_server_has_a_distinct_watchdog_failure(pending):
    run, state = readiness_model(None, pending, watchdog=2)
    with pytest.raises(AssertionError, match='stand-in health readiness watchdog expired'):
        run()
    assert state.now >= 2
    assert state.calls < 100, 'controlled clock must bound the model'


def test_already_ready_server_needs_no_pause():
    run, state = readiness_model(0)
    run()
    assert state.calls == 2
    assert state.pauses == []


def test_final_health_check_still_rejects_lost_readiness():
    run, state = readiness_model(0, lose_health=True)
    with pytest.raises(AssertionError):
        run()
    assert state.calls == 2
