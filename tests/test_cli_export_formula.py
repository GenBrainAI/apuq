"""task-d591fec3: CSV export neutralises spreadsheet formula cells (CWE-1236); JSONL/MD keep exact text."""
import csv,io,json
import pytest
from conftest import acc
from test_cli_result import api, result_env, run

TRIGGERS=['=1+1','+1+1','-1+cmd|x','@SUM(1)','\tTAB','\rCR']
PLAIN=['-5','+5','3','-2.5','ok','5-3','a=b',"'already"]

def rows(text): return list(csv.DictReader(io.StringIO(text)))

def seed(q,source,answer):
    g=q.add_goal('owner','stocks','answer',acceptance=acc(),source=source)
    q.claim('w/1',g.ref); q.evidence('w/1',g.ref,{'answer':answer})
    return g

def test_hyperlink_answer_and_at_source_are_quoted(result_env,capsys):
    seed(result_env[0],{'ticker':'@SUM(1)'},'=HYPERLINK("http://x.invalid","click")')
    assert run('goal','export','stocks')==0
    out=capsys.readouterr(); [row]=rows(out.out)
    assert row['ticker']=="'@SUM(1)" and row['answer']=="'"+'=HYPERLINK("http://x.invalid","click")' and not out.err

@pytest.mark.parametrize('cell',TRIGGERS)
def test_each_trigger_in_answer_and_source(result_env,capsys,cell):
    seed(result_env[0],{'name':cell},cell)
    assert run('goal','export','stocks')==0
    [row]=rows(capsys.readouterr().out)
    assert row['name']=="'"+cell and row['answer']=="'"+cell

def test_formula_header_is_quoted(result_env,capsys):
    seed(result_env[0],{'=cmd':'v'},'ok')
    assert run('goal','export','stocks')==0
    assert next(csv.reader(io.StringIO(capsys.readouterr().out)))==['ref','state',"'=cmd",'answer']

@pytest.mark.parametrize('cell',PLAIN)
def test_known_negative_plain_numbers_and_text_unchanged(result_env,capsys,cell):
    # Documented choice: a plain signed decimal such as -5 stays a number, no quote.
    seed(result_env[0],{'n':cell},cell)
    assert run('goal','export','stocks')==0
    [row]=rows(capsys.readouterr().out)
    assert row['n']==cell and row['answer']==cell

def test_jsonl_and_md_keep_exact_text(result_env,capsys):
    q=result_env[0]; expected=[]
    for cell in TRIGGERS:
        g=seed(q,{'c':cell},cell); expected.append({'ref':g.ref,'state':'testing','c':cell,'answer':cell})
    assert run('goal','export','stocks','--format','jsonl')==0
    out=capsys.readouterr().out
    assert out==''.join(json.dumps(r,ensure_ascii=False,allow_nan=False)+'\n' for r in expected)
    assert run('goal','export','stocks','--format','md')==0
    md=capsys.readouterr().out
    assert "'=" not in md and "'@" not in md and '\n=1+1\n' in md and '- "c": "@SUM(1)"' in md

def test_help_documents_csv_quoting(capsys):
    assert run('goal','export','--help')==0
    out=capsys.readouterr().out
    assert 'not a formula' in out and '-5 stays a number' in out

# CSO NIT on #145 (42a6b83c): some import paths trim leading whitespace, so a sign after it is a trigger too.
LEADING=[' =1+1','  @SUM(1)',' +1+1',' -1+cmd|x','\n=1',' =1','\v@x','\f-1+x',' \t=1',' \xa0=1',
         # security-check NIT-1: zero-width characters that str.isspace does not count.
         '\u200b=1','\ufeff@x','\u2060+1+1','\u180e-1+x',' \u200b=1']
LEADING_PLAIN=[' -5','  +2.5',' 3',' ok',' a=b','   ','\u200bok','\ufeff']

@pytest.mark.parametrize('cell',LEADING)
def test_trigger_after_leading_whitespace_is_quoted(result_env,capsys,cell):
    seed(result_env[0],{'name':cell},cell)
    assert run('goal','export','stocks')==0
    [row]=rows(capsys.readouterr().out)
    assert row['name']=="'"+cell and row['answer']=="'"+cell

def test_header_with_leading_space_formula_is_quoted(result_env,capsys):
    seed(result_env[0],{' =cmd':'v'},'ok')
    assert run('goal','export','stocks')==0
    assert next(csv.reader(io.StringIO(capsys.readouterr().out)))==['ref','state',"' =cmd",'answer']

@pytest.mark.parametrize('cell',LEADING_PLAIN)
def test_known_negative_leading_whitespace_plain_unchanged(result_env,capsys,cell):
    # Documented choice: after leading whitespace a plain signed decimal still stays a number.
    seed(result_env[0],{'n':cell},cell)
    assert run('goal','export','stocks')==0
    [row]=rows(capsys.readouterr().out)
    assert row['n']==cell and row['answer']==cell

def test_jsonl_keeps_leading_whitespace_formula_exact(result_env,capsys):
    g=seed(result_env[0],{'c':' =1+1'},' =1+1')
    assert run('goal','export','stocks','--format','jsonl')==0
    assert json.loads(capsys.readouterr().out)=={'ref':g.ref,'state':'testing','c':' =1+1','answer':' =1+1'}

def test_help_names_leading_whitespace(capsys):
    assert run('goal','export','--help')==0
    assert 'leading spaces' in capsys.readouterr().out

# security-check BLOCKING-1: a ";" locale or a tab import splits an unquoted cell, so "=cmd" lands in its own cell and runs.
SPLIT=['x;=cmd','x\t=cmd','x;@SUM(1)','a\t+1+1']

@pytest.mark.parametrize('cell',SPLIT)
def test_split_delimiter_cell_is_double_quoted_in_raw_csv(result_env,capsys,cell):
    g=seed(result_env[0],{'c':cell},cell)
    assert run('goal','export','stocks')==0
    out=capsys.readouterr().out
    assert out.split('\n')[1]=='"%s","testing","%s","%s"'%(g.ref,cell,cell)
    [row]=rows(out)
    assert row['c']==cell and row['answer']==cell

def test_every_csv_cell_is_double_quoted(result_env,capsys):
    g=seed(result_env[0],{'n':'-5'},'ok')
    assert run('goal','export','stocks')==0
    assert capsys.readouterr().out=='"ref","state","n","answer"\n"%s","testing","-5","ok"\n'%g.ref

def test_jsonl_keeps_split_cell_exact(result_env,capsys):
    g=seed(result_env[0],{'c':'x;=cmd'},'x\t=cmd')
    assert run('goal','export','stocks','--format','jsonl')==0
    assert json.loads(capsys.readouterr().out)=={'ref':g.ref,'state':'testing','c':'x;=cmd','answer':'x\t=cmd'}

def test_help_names_double_quotes(capsys):
    assert run('goal','export','--help')==0
    assert 'double quotes' in capsys.readouterr().out
