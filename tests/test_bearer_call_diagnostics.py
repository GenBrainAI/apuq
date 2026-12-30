"""Planted synthetic bearer probes for live call-bearing assertion diagnostics."""
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET

import pytest
from test_raw_diagnostic_safety import live_check
from quiet_env import QuietEnv, quiet, quiet_start

SITES = [('test_fix_g085_d4_m5_check_routes.py',
  'test_the_stand_in_container_is_a_real_apuq_serve',
  "(get(url + '/whoami'), get(url + '/whoami', 'deliberately-invalid'), get(url + '/whoami', "
  'token)) == (401, 401, 200)',
  0),
 ('test_fix_g085_d4_m5_check_routes.py',
  'test_the_stand_in_container_is_a_real_apuq_serve',
  "get(url + '/queues/m5-missing', token, with_error=True) == (403, 'MissingGrant')",
  0),
 ('test_fix_g085_d4_m5_check_routes.py',
  'test_the_stand_in_container_is_a_real_apuq_serve',
  "(get(url + '/queues'), get(url + '/queues', token)) == (401, 200)",
  0),
 ('test_http_goal_existence.py',
  'test_owner_can_read_canonical_ref_without_accepting_aliases',
  "client.get('/goals/' + ref, headers=headers).status_code == 404",
  0),
 ('test_mcp_work_cycle_served.py',
  'compacted_served_cycle',
  "call(url, token, 'receipt', {'ref': claimed['goal']['ref'], 'commit_id': "
  "'compact-1'})['receipt'] == receipt",
  0),
 ('test_hashed_tokens.py',
  'test_stdin_cli_extends_and_rotates_hash_only_file',
  "load_tokens(str(path)) == {hashlib.sha256(first.encode()).hexdigest(): 'alice'}",
  0),
 ('test_hashed_tokens.py',
  'test_stdin_cli_extends_and_rotates_hash_only_file',
  "load_tokens(str(path)) == {hashlib.sha256(replacement.encode()).hexdigest(): 'alice', "
  "hashlib.sha256(second.encode()).hexdigest(): 'bob'}",
  0),
 ('test_changelog_schema.py',
  'served',
  "c.post('/queues', json={'name': 'Q'}, headers=h).status_code == 201",
  0),
 ('test_changelog_schema.py',
  'served',
  "c.post('/queues/Q/goals', json={'goal': 'g', 'acceptance': [{'check': 'c', 'known_negative': "
  'True}]}, headers=h).status_code == 201',
  0),
 ('test_claim_fencing.py',
  'test_15_headline_on_an_ordinary_goal_over_http',
  "client.post(f'/goals/{ref}/claim', headers=W).json()['claim_generation'] == 1",
  0),
 ('test_claim_fencing.py',
  'test_15_headline_on_an_ordinary_goal_over_http',
  "client.post(f'/goals/{ref}/claim', headers=W).json()['claim_generation'] == 2",
  0),
 ('test_claim_fencing.py',
  'test_15_headline_on_an_ordinary_goal_over_http',
  "client.get(f'/goals/{ref}', headers=W).json() == before",
  0),
 ('test_claim_fencing.py',
  'test_16_query_claim_generation_is_canonical_decimal',
  "client.get(f'/goals/{ref}/input', params={'claim_generation': '1'}, headers=worker).status_code "
  '== 200',
  0),
 ('test_result_field.py',
  'test_3_serve_flag_sets_the_limit_and_http_answers_422',
  "c.get(f'/goals/{ref}', headers=auth(OWNER)).json()['state'] == 'in_progress'",
  0)]

PRELUDE = """
import hashlib
import os
from types import SimpleNamespace as NS

def inputs(dirty, predicate):
    marker = os.environ['APUQ_ASSERT_MARKER']
    token = first = second = replacement = marker
    headers = {'Authorization': 'Bearer ' + token}
    before = receipt = {'value': 'expected'}
    generation = 2 if "claim_generation'] == 2" in predicate else 1
    data = {'claim_generation': generation, 'state': 'in_progress'}
    if '.json() == before' in predicate:
        data = before
    if dirty:
        data = {'claim_generation': 0, 'state': 'wrong', 'value': 'wrong'}
    status = 201 if '== 201' in predicate else 404 if '== 404' in predicate else 200
    response = NS(status_code=500 if dirty else status, json=lambda: data)
    client = NS(get=lambda *a, **kw: response, post=lambda *a, **kw: response)
    def get(url, bearer=None, with_error=False):
        if dirty: return (403, 'RoleRefused') if with_error else 500
        if url.endswith('/whoami'): return 200 if bearer == token else 401
        if url.endswith('/queues/m5-missing'): return (403, 'MissingGrant') if with_error else 403
        if url.endswith('/queues'): return 200 if bearer == token else 401
        return 405
    hashes = {hashlib.sha256(first.encode()).hexdigest(): 'alice'}
    if 'replacement' in predicate:
        hashes = {hashlib.sha256(replacement.encode()).hexdigest(): 'alice',
                  hashlib.sha256(second.encode()).hexdigest(): 'bob'}
    return dict(token=token, first=first, second=second, replacement=replacement,
                headers=headers, h=headers, W=headers, worker=headers, OWNER='owner',
                auth=lambda actor: headers, client=client, c=client,
                before=before, receipt=receipt, claimed={'goal': {'ref': 'Q:1'}},
                call=lambda *args: {'receipt': {'value': 'wrong'} if dirty else receipt},
                get=get, url='http://synthetic.invalid', ref='Q:1', path='fixture-path',
                load_tokens=lambda path: {} if dirty else hashes)
"""


@pytest.fixture(scope='module')
def reports(tmp_path_factory):
    directory = tmp_path_factory.mktemp('bearer-diagnostics')
    source = PRELUDE
    for index, site in enumerate(SITES):
        check = live_check(*site)
        for dirty in (False, True):
            source += f'\ndef test_site_{index}_{int(dirty)}():\n'
            source += f'    globals().update(inputs({dirty!r}, {site[2]!r}))\n'
            source += textwrap.indent(check, '    ') + '\n'
    (directory / 'test_probes.py').write_text(source)
    marker = 'SYNTHETIC-ASSERT-BEARER-' + os.urandom(16).hex()
    env = QuietEnv({**os.environ, 'APUQ_ASSERT_MARKER': marker, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})
    env.pop('PYTEST_ADDOPTS', None)
    env.pop('PYTEST_PLUGINS', None)  # outer pytest owns the slot; child rewrites assertions only
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-m', 'pytest', '-q', '--color=no',
                                 '--junitxml=results.xml', 'test_probes.py'], cwd=directory,
                                env=env, capture_output=True, text=True, timeout=60))
    assert result.returncode == 1, 'forced mismatches must fail'
    cases = ET.parse(directory / 'results.xml').findall('.//testcase')
    assert len(cases) == 2 * len(SITES), 'all clean and mismatch controls must execute'
    return {c.attrib['name']: c for c in cases}, marker, result.stdout + result.stderr


@pytest.mark.parametrize('index,site', list(enumerate(SITES)),
                         ids=[f'{s[0]}:{i}' for i,s in enumerate(SITES)])
def test_assertion_failure_hides_synthetic_bearer(reports, index, site):
    cases, marker, _ = reports
    clean, dirty = (cases[f'test_site_{index}_{i}'] for i in (0, 1))
    assert clean.find('failure') is None and clean.find('error') is None, 'clean control must pass'
    failure = dirty.find('failure')
    assert failure is not None and dirty.find('error') is None, 'mismatch must fail its assertion'
    exposed = marker in ET.tostring(failure, encoding='unicode')
    assert not exposed, 'synthetic bearer exposed by assertion diagnostic'


def test_console_output_hides_synthetic_bearer(reports):
    _, marker, output = reports
    exposed = marker in output
    assert not exposed, 'synthetic bearer exposed in pytest output'
