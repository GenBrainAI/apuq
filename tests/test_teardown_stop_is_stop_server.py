"""task-1406d24e: a test's teardown stop is stop_server(), never a bare `server stop` run.

stop_server (tests/cli_harness.py) starts `server stop` once more when its first start fails. The env-render sweep's
exec pass k fails exactly one start per node, and when that start is the teardown stop, a bare run(env, 'server',
'stop') raises and the detached daemon (start_new_session) outlives the test with ppid 1. At 313b3783,
tests/test_cli_queue.py's 5 teardown stops did this: about 27 serverproc daemons per sweep.

The check is static, over tests/*.py: a call whose positional string constants contain 'server', 'stop' in a row,
inside a `finally:` body or after a `yield` in a function, is refused unless the call is stop_server(...).

Limits: it checks teardown positions only. A stop in a test body (asserting its own result) is
not checked; such a test must also stop in a finally. Teardown registered with request.addfinalizer, an ExitStack /
contextlib callback or a context manager's __exit__ is not seen, nor is a stop built from a variable or made in a
helper that another module calls from a finally."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _is_server_stop(call: ast.Call) -> bool:
    words = [a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    return any(words[i:i + 2] == ['server', 'stop'] for i in range(len(words) - 1))


def _name(call: ast.Call) -> str:
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ''


def bare_teardown_stops(source: str) -> list[int]:
    """Lines of `server stop` calls in teardown position that are not stop_server(...)."""
    tree = ast.parse(source)
    teardown: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            teardown.update(id(n) for stmt in node.finalbody for n in ast.walk(stmt))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            after = False
            for stmt in node.body:
                if after:
                    teardown.update(id(n) for n in ast.walk(stmt))
                after = after or any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(stmt))
    return sorted(n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and id(n) in teardown
                  and _is_server_stop(n) and _name(n) != 'stop_server')


def test_every_teardown_stop_is_stop_server():
    found = [f'{p.relative_to(ROOT).as_posix()}:{line}' for p in sorted((ROOT / 'tests').glob('*.py'))
             for line in bare_teardown_stops(p.read_text(encoding='utf-8'))]
    assert found == [], 'teardown stops that are not stop_server(...): ' + ', '.join(found)


def test_known_negatives_and_positives():
    flagged = '''
def t(env):
    try:
        pass
    finally:
        run(env, 'server', 'stop')

@pytest.fixture
def f(env):
    yield env
    run_cli(env, 'server', 'stop', timeout=5)
'''
    clean = '''
def t(env):
    try:
        assert run(env, 'server', 'stop').returncode == 0
    finally:
        stop_server(env)

@pytest.fixture
def f(env):
    run(env, 'server', 'stop')
    yield env
    stop_server(env)
'''
    assert bare_teardown_stops(flagged) == [6, 11]
    assert bare_teardown_stops(clean) == []
