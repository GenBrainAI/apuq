"""Force audited assertions to fail under real pytest assertion rewriting.

Extract the live predicate (and its reporting statement), not a copied replacement.
Only synthetic data enters the isolated pytest process. Its output is inspected but
never forwarded: even a regression in this test must not echo a credential.
"""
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
# Original audit locations remain stable IDs even when the fix moves lines.
DIRECT = [
    ('test_hashed_tokens.py', 24, 'first not in result.stdout', ''),
    ('test_hashed_tokens.py', 29, 'first not in result.stdout and second not in result.stdout', ''),
    ('test_hashed_tokens.py', 40, 'second not in refused.stderr', ''),
    ('test_hashed_tokens.py', 49, 'token not in result.stderr', ''),
    ('test_hashed_tokens.py', 58, 'result.returncode == 2 and marker not in result.stderr', ''),
    ('test_hashed_tokens.py', 70, 'token not in result.stdout + result.stderr', ''),
    ('test_hashed_tokens.py', 100, 'marker not in str(error.value)', ''),
    ('test_hashed_tokens.py', 116, 'server.token[identity] not in response.text', ''),
    ('test_hashed_tokens.py', 125, 'value not in response.text', ''),
    ('test_install_clean.py', 70, 'token not in token_file.read_text()', ''),
    ('test_install_clean.py', 103, 'token.encode() not in output', ''),
    ('test_mcp_goal_read.py', 40, 'secret not in text', ''),
    ('test_mcp_refusals.py', 70, 'secret not in values', ''),
    ('test_mcp_served.py', 54, 'owner not in log.read()', ''),
    ('test_mcp_served.py', 133, 'token.encode() not in path.read_bytes()', ''),
    ('test_mcp_stdio.py', 59, 'local[-1] not in errors.read()', ''),
    ('test_mcp_stdio.py', 101, 'token.encode() not in path.read_bytes()', ''),
    ('test_mcp_stdio.py', 122, "bad['status'] == 422 and token not in json.dumps(bad)", ''),
    ('test_mcp_stdio.py', 167, 'unknown not in proc.stderr', ''),
    ('test_refusal_records.py', 112, "c.returncode == 2 and tokens['stranger'] not in c.stdout+c.stderr", ''),
    ('test_refusal_records.py', 133, 'token not in json.dumps(rows(db))', ''),
]
STRUCTURED = [
    ('test_mcp_stdio.py', 65, 'json.loads(result.content[0].text) == result.structuredContent',
     "result = NS(content=[NS(text=json.dumps({'value': payload}))], structuredContent={'value': ''})"),
    ('test_refusal_records.py', 79, 'snapshot(db)==before',
     "before=[]; snapshot=lambda db: [payload] if dirty else []"),
    ('test_refusal_records.py', 81, "recorded[-1]['queue']=='A' and recorded[-1]['op']==op and recorded[-1]['code']==status",
     "op='claim'; status=403; recorded=[{'queue': payload if dirty else 'A', 'op':op,'code':status}]"),
    ('test_refusal_records.py', 97, "r['identity']=='[unauthenticated]' and r['reason']=='unauthenticated'",
     "r={'identity':payload if dirty else '[unauthenticated]', 'reason':'unauthenticated'}"),
    ('test_refusal_records.py', 99, "{r['code'] for r in expected}=={401,403,409}",
     "expected=[{'code':code} for code in ([payload] if dirty else [401,403,409])]"),
    ('test_refusal_records.py', 102, "owner.get('/queues/A/refusals').json()['refusals']==expected",
     "expected=[]; owner=NS(get=lambda *a,**kw:NS(json=lambda:{'refusals':[payload] if dirty else []}))"),
    ('test_refusal_records.py', 103, "owner.get('/queues/B/refusals').json()['refusals']==[]",
     "owner=NS(get=lambda *a,**kw:NS(json=lambda:{'refusals':[payload] if dirty else []}))"),
    ('test_refusal_records.py', 106, "owner.get('/queues/A/refusals',params={'after':expected[0]['seq'],'limit':2}).json()['refusals']==expected[1:3]",
     "expected=[{'seq':0}]; owner=NS(get=lambda *a,**kw:NS(json=lambda:{'refusals':[payload] if dirty else []}))"),
    ('test_refusal_records.py', 109, "c.returncode==0 and json.loads(c.stdout)['refusals']==expected",
     "expected=[]; c=NS(returncode=0,stdout=json.dumps({'refusals':[payload] if dirty else []}))"),
    ('test_refusal_records.py', 113, 'rows(db)==expected and snapshot(db)==before',
     "expected=[]; before=[]; rows=lambda db:[payload] if dirty else []; snapshot=lambda db:[]"),
    ('test_refusal_records.py', 132, "rows(db)[0]['identity']=='[redacted]'",
     "rows=lambda db:[{'identity':payload if dirty else '[redacted]'}]"),
]
SITES = DIRECT + STRUCTURED


def live_check(filename, predicate):
    tree = ast.parse((ROOT / 'tests' / filename).read_text())
    wanted = ast.dump(ast.parse(predicate, mode='eval').body)
    matches = []
    for parent in ast.walk(tree):
        for field in ('body', 'orelse', 'finalbody'):
            statements = getattr(parent, field, None)
            if not isinstance(statements, list):
                continue
            for i, stmt in enumerate(statements):
                value = stmt.test if isinstance(stmt, ast.Assert) else stmt.value if isinstance(stmt, ast.Assign) else None
                if value is not None and ast.dump(value) == wanted:
                    selected = [stmt]
                    if isinstance(stmt, ast.Assign):
                        # Include the assertion that consumes the precomputed boolean.
                        following = statements[i + 1]
                        assert isinstance(following, ast.Assert)
                        assert isinstance(following.test, ast.Name)
                        assert following.test.id == stmt.targets[0].id
                        selected.append(following)
                    matches.append('\n'.join(ast.unparse(s) for s in selected))
    assert len(matches) == 1, f'audited predicate missing or duplicated in {filename}'
    return matches[0]


PRELUDE = '''
import json
import os
from types import SimpleNamespace as NS
import pytest

def inputs(dirty):
    marker = os.environ['APUQ_DIAGNOSTIC_MARKER']
    payload = marker if dirty else ''
    result = refused = proc = c = NS(stdout=payload, stderr=payload, returncode=2)
    token_file = path = NS(read_text=lambda:payload, read_bytes=lambda:payload.encode())
    errors = log = NS(read=lambda:payload)
    return dict(marker=marker, token=marker, first=marker, second=marker,
        secret=marker, unknown=marker, value=marker, owner=marker,
        result=result, refused=refused, proc=proc, c=c, token_file=token_file,
        path=path, errors=errors, log=log, output=payload.encode(), text=payload,
        values=payload, error=NS(value=ValueError(payload)),
        server=NS(token={'actor':marker}), identity='actor', response=NS(text=payload),
        local=[marker], bad={'status':422,'detail':payload}, tokens={'stranger':marker},
        rows=lambda db:[payload], db=None, payload=payload)
'''


@pytest.fixture(scope='module')
def reports(tmp_path_factory):
    directory = tmp_path_factory.mktemp('diagnostic-checks')
    source = PRELUDE
    for index, (filename, _, predicate, setup) in enumerate(SITES):
        check = live_check(filename, predicate)
        # Each test gets its own global namespace; source lines contain no marker.
        for dirty in (False, True):
            source += f'\ndef test_site_{index}_{int(dirty)}():\n'
            source += f'    dirty = {dirty!r}\n    globals().update(inputs(dirty))\n'
            if setup:
                source += textwrap.indent(setup, '    ') + '\n'
            source += textwrap.indent(check, '    ') + '\n'
    (directory / 'test_probes.py').write_text(source)
    marker = 'SYNTHETIC-DIAGNOSTIC-' + os.urandom(16).hex()
    env = QuietEnv({**os.environ, 'APUQ_DIAGNOSTIC_MARKER': marker, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'})
    env.pop('PYTEST_ADDOPTS', None)
    env.pop('PYTEST_PLUGINS', None)
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-m', 'pytest', '-q', '--color=no',
                                 '--junitxml=results.xml', 'test_probes.py'],
                                cwd=directory, env=env, capture_output=True, text=True, timeout=60))
    assert result.returncode == 1, 'forced mismatches must produce pytest failures'
    cases = ET.parse(directory / 'results.xml').findall('.//testcase')
    assert len(cases) == 2 * len(SITES), 'every audited site must execute both controls'
    return {case.attrib['name']: case for case in cases}, marker


@pytest.mark.parametrize('index,site', list(enumerate(SITES)),
                         ids=[f'{s[0]}:{s[1]}' for s in SITES])
def test_failure_diagnostic_contains_no_credential(reports, index, site):
    cases, marker = reports
    clean = cases[f'test_site_{index}_0']
    dirty = cases[f'test_site_{index}_1']
    assert clean.find('failure') is None and clean.find('error') is None, 'clean control must pass'
    failure = dirty.find('failure')
    assert failure is not None and dirty.find('error') is None, 'leak or mismatch must still fail'
    diagnostic = ET.tostring(failure, encoding='unicode')
    exposed = marker in diagnostic
    assert not exposed, 'credential exposed by audited failure diagnostic'
