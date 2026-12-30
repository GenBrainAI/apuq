"""Force live subprocess assertions to fail without running their subprocesses."""
import ast
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest

import pytest
from _pytest.assertion.rewrite import rewrite_asserts

ROOT = Path(__file__).resolve().parents[1]
SITES = [
    ('test_fix_g085_d4_m5_check_routes.py', 'test_m5_image_check_passes_against_a_real_apuq_serve', 'result.returncode == 0'),
    ('test_check_release.py', 'test_prepare_passes_on_this_tree', 'r.returncode == 0 and out["result"] == "pass"'),
]


def live_check(filename, function, predicate):
    tree = ast.parse((ROOT / 'tests' / filename).read_text())
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function]
    assert len(functions) == 1, 'audited function missing or ambiguous'
    wanted = ast.dump(ast.parse(predicate, mode='eval').body)
    matches = []
    for parent in ast.walk(functions[0]):
        for field in ('body', 'orelse', 'finalbody'):
            statements = getattr(parent, field, [])
            if not isinstance(statements, list):
                continue
            for index, node in enumerate(statements):
                value = node.test if isinstance(node, ast.Assert) else node.value if isinstance(node, ast.Assign) else None
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                    call = node.value
                    if isinstance(call.func, ast.Attribute) and call.func.attr == 'assertEqual':
                        value = ast.Compare(left=call.args[0], ops=[ast.Eq()], comparators=[call.args[1]])
                if value is not None and ast.dump(value) == wanted:
                    selected = [node]
                    if isinstance(node, ast.Assign):
                        following = statements[index + 1]
                        name = node.targets[0].id
                        if isinstance(following, ast.Assert):
                            assert isinstance(following.test, ast.Name) and following.test.id == name
                        else:
                            assert isinstance(following, ast.Expr) and isinstance(following.value, ast.Call)
                            assert following.value.func.attr == 'assertTrue'
                            assert following.value.args[0].id == name
                        selected.append(following)
                    matches.append('\n'.join(ast.unparse(s) for s in selected))
    assert len(matches) == 1, 'audited predicate missing or ambiguous'
    return matches[0]


@pytest.mark.parametrize('site', SITES, ids=[f'{s[0]}:{s[1]}:{i}' for i, s in enumerate(SITES)])
def test_failure_message_does_not_echo_subprocess_output(site):
    source = live_check(*site).encode()
    tree = ast.parse(source)
    rewrite_asserts(tree, source, '<subprocess-diagnostic-probe>')
    code = compile(tree, '<subprocess-diagnostic-probe>', 'exec')
    marker = 'SYNTHETIC-SUBPROCESS-' + os.urandom(16).hex()
    for dirty in (False, True):
        rc = 9 if dirty else (1 if 'rc == 1' in site[2] else 0)
        out = {'result': marker if dirty else 'pass', 'version': marker if dirty else '1.1.0',
               'checks': {'release_notes': marker if dirty else False}}
        result = SimpleNamespace(returncode=rc, stdout=json.dumps(out), stderr=marker if dirty else '')
        env = {'result': result, 'first': result, 'r': result, 'rc': rc, 'out': out,
               'VERSION': '1.1.0', 'self': unittest.TestCase()}
        try:
            exec(code, env)
        except AssertionError as error:
            assert dirty, 'clean control must pass'
            exposed = marker in str(error)
            assert not exposed, 'failure diagnostic exposed synthetic subprocess output'
        else:
            assert not dirty, 'regressed output must still fail its predicate'
