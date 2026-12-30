"""Exercise raw diagnostic sinks with synthetic regressed outputs under pytest."""
import ast
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET

import pytest
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
# Predicate and occurrence identify each live check, including repeated CLI calls.
SITES = [('test_hashed_tokens.py',
  'test_stdin_cli_extends_and_rotates_hash_only_file',
  "result.returncode == 0 and result.stderr == ''",
  0),
 ('test_hashed_tokens.py',
  'test_stdin_cli_extends_and_rotates_hash_only_file',
  "result.returncode == 0 and result.stderr == ''",
  1),
 ('test_hashed_tokens.py',
  'test_stdin_cli_extends_and_rotates_hash_only_file',
  "result.returncode == 0 and result.stderr == ''",
  2),
 ('test_hashed_tokens.py',
  'test_stdin_cli_extends_and_rotates_hash_only_file',
  "refused.returncode == 2 and refused.stdout == ''",
  0),
 ('test_hashed_tokens.py',
  'test_stdin_cli_extends_and_rotates_hash_only_file',
  "'another identity' in refused.stderr",
  0),
 ('test_hashed_tokens.py',
  'test_bad_stdin_is_refused_without_echo',
  "result.returncode == 2 and result.stdout == ''",
  0),
 ('test_hashed_tokens.py',
  'test_bad_stdin_is_refused_without_echo',
  "'token must contain' in result.stderr",
  0),
 ('test_hashed_tokens.py',
  'test_argument_errors_do_not_echo_misplaced_input',
  "result.stdout == ''",
  0),
 ('test_hashed_tokens.py',
  'test_plaintext_file_refused_by_serve_without_disclosure',
  "'plaintext maps are refused' in result.stderr",
  0),
 ('test_hashed_tokens.py',
  'test_invalid_encoding_and_json_errors_are_sanitized',
  "str(error.value) == 'invalid tokens file: expected UTF-8 JSON'",
  0),
 ('test_hashed_tokens.py',
  'test_real_server_accepts_each_token_refuses_file_and_digests',
  "response.json() == {'identity': identity}",
  0),
 ('test_hashed_tokens.py',
  'test_real_server_accepts_each_token_refuses_file_and_digests',
  "response.json()['detail'] == 'unknown bearer token'",
  0),
 ('test_import_goals.py',
  'test_dry_run_offline_writes_nothing_and_prints_every_file',
  'r.returncode == 0',
  0),
 ('test_import_goals.py', 'test_dry_run_against_server_writes_nothing', 'r.returncode == 0', 0),
 ('test_import_goals.py',
  'test_apply_creates_goals_then_each_ceo_claims_and_the_other_closes',
  'r.returncode == 0',
  0),
 ('test_goal_http.py',
  'test_import_preserves_blocked_goal_and_rejects_claim',
  'result.returncode == 0',
  0),
 ('test_goal_http.py',
  'test_import_preserves_blocked_goal_and_rejects_claim',
  'rerun.returncode == 0',
  0)]


def live_check(filename, function, predicate, occurrence):
    tree = ast.parse((ROOT / 'tests' / filename).read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function)
    wanted = ast.dump(ast.parse(predicate, mode='eval').body)
    matches = []
    for parent in ast.walk(fn):
        for field in ('body', 'orelse', 'finalbody'):
            statements = getattr(parent, field, [])
            if not isinstance(statements, list):
                continue
            for i, stmt in enumerate(statements):
                value = stmt.test if isinstance(stmt, ast.Assert) else stmt.value if isinstance(stmt, ast.Assign) else None
                if value is not None and ast.dump(value) == wanted:
                    selected = [stmt]
                    if isinstance(stmt, ast.Assign):
                        following = statements[i + 1]
                        assert isinstance(following, ast.Assert)
                        assert isinstance(following.test, ast.Name)
                        assert following.test.id == stmt.targets[0].id
                        selected.append(following)
                    matches.append((stmt.lineno, '\n'.join(ast.unparse(s) for s in selected)))
    assert len(matches) > occurrence, 'audited check missing'
    return sorted(matches)[occurrence][1]


@pytest.fixture(scope='module')
def reports(tmp_path_factory):
    directory = tmp_path_factory.mktemp('raw-diagnostics')
    source = 'import os\nfrom types import SimpleNamespace as NS\n'
    for index, site in enumerate(SITES):
        predicate = site[2]
        for dirty in (False, True):
            # Each clean input satisfies the original predicate; each dirty input
            # both violates it and carries a synthetic credential in the raw body.
            code = 2 if '== 2' in predicate else 0
            expected = next((s for s in ('another identity', 'token must contain',
                            'plaintext maps are refused', 'invalid tokens file: expected UTF-8 JSON')
                            if repr(s) in predicate), '')
            source += f'\ndef test_site_{index}_{int(dirty)}():\n'
            source += f'''    dirty = {dirty!r}
    payload = os.environ['APUQ_DIAGNOSTIC_MARKER'] if dirty else ''
    result = refused = r = rerun = NS(returncode={code if 'stdout ==' in predicate or 'stderr ==' in predicate else 1 if dirty else code}, stdout=payload, stderr=payload or {expected!r})
    output = payload
    identity = 'actor'
    response = NS(json=lambda: {{'detail': payload or 'unknown bearer token'}} if "['detail']" in {predicate!r} else {{'identity': payload or identity}})
    error = NS(value=ValueError(payload or {expected!r}))
'''
            source += textwrap.indent(live_check(*site), '    ') + '\n'
    (directory / 'test_probes.py').write_text(source)
    marker = 'SYNTHETIC-RAW-' + os.urandom(16).hex()
    env = QuietEnv({**os.environ, 'APUQ_DIAGNOSTIC_MARKER': marker, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})
    env.pop('PYTEST_ADDOPTS', None)
    env.pop('PYTEST_PLUGINS', None)
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-m', 'pytest', '-q', '--color=no',
                                 '--junitxml=results.xml', 'test_probes.py'], cwd=directory,
                                env=env, capture_output=True, text=True, timeout=60))
    assert result.returncode == 1, 'forced mismatches must fail'
    cases = ET.parse(directory / 'results.xml').findall('.//testcase')
    assert len(cases) == 2 * len(SITES), 'every site must execute both controls'
    return {c.attrib['name']: c for c in cases}, marker


@pytest.mark.parametrize('index,site', list(enumerate(SITES)),
                         ids=[f'{s[0]}:{s[1]}:{s[3]}' for s in SITES])
def test_raw_failure_diagnostic_contains_no_credential(reports, index, site):
    cases, marker = reports
    clean, dirty = (cases[f'test_site_{index}_{n}'] for n in (0, 1))
    assert clean.find('failure') is None and clean.find('error') is None, 'clean control must pass'
    failure = dirty.find('failure')
    assert failure is not None and dirty.find('error') is None, 'regression must still fail'
    exposed = marker in ET.tostring(failure, encoding='unicode')
    assert not exposed, 'credential exposed by raw failure diagnostic'


def pytest_fail_raw_output_sites(source):
    """Direct captured stdout/stderr in pytest.fail, including imported aliases.

    This is a syntax guard, not general data-flow/alias analysis of captured values.
    """
    tree = ast.parse(source)
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == 'pytest')
        elif isinstance(node, ast.ImportFrom) and node.module == 'pytest':
            functions.update(alias.asname or alias.name for alias in node.names if alias.name == 'fail')
    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        is_fail = (isinstance(fn, ast.Name) and fn.id in functions) or (
            isinstance(fn, ast.Attribute) and fn.attr == 'fail' and
            isinstance(fn.value, ast.Name) and fn.value.id in modules)
        arguments = node.args + [kw.value for kw in node.keywords]
        raw = any((isinstance(value, ast.Attribute) and value.attr in {'stdout', 'stderr'}) or
                  (isinstance(value, ast.Name) and value.id in {'stdout', 'stderr'})
                  for arg in arguments for value in ast.walk(arg))
        if is_fail and raw:
            sites.append(node.lineno)
    return sorted(sites)


@pytest.mark.parametrize('source', [
    'import pytest\npytest.fail(result.stderr)',
    'import pytest\npytest.fail(f"failed: {result.stderr}")',
    'import pytest\npytest.fail("failed: " + result.stdout)',
    'import pytest\npytest.fail("{}".format(result.stderr))',
    'import pytest\npytest.fail(reason=result.stderr)',
    'import pytest as pt\npt.fail(stderr)',
    'from pytest import fail as refuse\nrefuse(result.stdout)',
])
def test_pytest_fail_guard_rejects_raw_capture(source):
    assert pytest_fail_raw_output_sites(source) == [2]


@pytest.mark.parametrize('source', [
    'import pytest\npytest.fail("clean-install command failed")',
    'import pytest\npytest.fail(f"command exit {result.returncode}")',
    'import pytest\npytest.fail("stderr was not empty")',
    'class Other: pass\nother.fail(result.stderr)',
])
def test_pytest_fail_guard_accepts_fixed_or_numeric_reason(source):
    assert pytest_fail_raw_output_sites(source) == []


def test_pytest_fail_guard_covers_repository():
    sites = [(path.relative_to(ROOT).as_posix(), line)
             for path in sorted((ROOT / 'tests').rglob('*.py'))
             for line in pytest_fail_raw_output_sites(path.read_text())]
    assert not sites, f'raw pytest.fail diagnostic sites: {sites}'


def test_install_clean_pytest_fail_does_not_echo(tmp_path):
    # Extract the actual helper, retaining its branch and reporting statement.
    # Build/install commands never execute; only synthetic subprocess results do.
    tree = ast.parse((ROOT / 'tests/test_install_clean.py').read_text())
    helper, = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'run']
    source = '''import os
from types import SimpleNamespace
import pytest
from quiet_env import quiet_start
MARKER = os.environ['APUQ_INSTALL_DIAGNOSTIC_MARKER']
subprocess = SimpleNamespace(run=lambda *args, **kwargs: RESULT)
quiet = lambda result: result  # this probe checks the branch; quiet's repr has its own check
'''
    source += ast.unparse(helper) + '''
@pytest.mark.parametrize('rc', [0, 7, -9])
def test_live_helper(rc):
    global RESULT
    RESULT = SimpleNamespace(returncode=rc, stdout=MARKER, stderr=MARKER)
    actual = run(['synthetic-command'], '.', {})
    assert actual is RESULT, 'success must return the original result'
'''
    (tmp_path / 'test_install_probe.py').write_text(source)
    marker = 'SYNTHETIC-INSTALL-' + os.urandom(16).hex()
    env = QuietEnv({**os.environ, 'APUQ_INSTALL_DIAGNOSTIC_MARKER': marker, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1',
                    'PYTHONPATH': os.pathsep.join([str(ROOT / 'tests')] + [p for p in [os.environ.get('PYTHONPATH')] if p])})
    env.pop('PYTEST_ADDOPTS', None)
    env.pop('PYTEST_PLUGINS', None)
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-m', 'pytest', '-q', '--tb=short', '--color=no',
                                       '--junitxml=results.xml', 'test_install_probe.py'], cwd=tmp_path,
                                      env=env, capture_output=True, text=True, timeout=60))
    assert result.returncode == 1, 'nonzero subprocess results must still fail'
    cases = ET.parse(tmp_path / 'results.xml').findall('.//testcase')
    assert len(cases) == 3, 'all returncode controls must execute'
    for case in cases:
        failure = case.find('failure')
        assert case.find('error') is None, 'probe must reach the actual helper'
        if case.attrib['name'] == 'test_live_helper[0]':
            assert failure is None, 'zero returncode must still return successfully'
        else:
            assert failure is not None, 'positive and negative nonzero returncodes must fail'
            fixed_reason = 'clean-install command failed' in ET.tostring(failure, encoding='unicode')
            assert fixed_reason, 'nonzero returncode must retain its failure classification'
    exposed = marker in result.stdout + result.stderr + (tmp_path / 'results.xml').read_text()
    assert not exposed, 'install helper exposed captured subprocess output'
