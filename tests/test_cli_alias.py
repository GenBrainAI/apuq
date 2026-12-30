"""Common aliases retain the exact full-form command object and options."""
import argparse
import json
from conftest import acc
import pytest
from apuq.cli import tree
from test_cli_result import api, result_env, answered
from apuq import cli
from apuq.cli.help import configure_root


def apu_parser():
    """The shortcuts are apu-only (PRD §3): mount the tree as apu does, shortcuts included."""
    p=cli._Parser(prog='apu'); tree.mount(p.add_subparsers(dest='command',required=True),'apu')
    configure_root(p,tree.ALIASES)
    return p


def run(*args):
    try: return tree.dispatch(apu_parser().parse_args(list(args)))
    except SystemExit as e: return e.code


def test_apuq_mounts_no_shortcuts():
    choices=[a.choices for a in cli.build_parser()._actions if isinstance(a,argparse._SubParsersAction)][0]
    assert not set(choices)&{'add','watch','result','export'}

@pytest.mark.parametrize('verb',['add','watch','result','export'])
def test_alias_same_handler_and_usage(verb,capsys):
    p=argparse.ArgumentParser(prog='apuq'); tree.mount(p.add_subparsers(required=True),'apuq')
    arg='stocks:1' if verb=='result' else 'stocks'
    full=p.parse_args(['goal',verb,arg]); short=p.parse_args([verb,arg])
    assert full._command is short._command
    for prefix in (['goal',verb],[verb]):
        with pytest.raises(SystemExit) as error: p.parse_args(prefix+['--help'])
        assert error.value.code==0
        help_=capsys.readouterr().out
        assert 'apuq goal '+verb in help_ and 'apuq '+verb in help_

@pytest.mark.parametrize('verb,tail',[('watch',['stocks','--until-done']),('result',['stocks:1']),('export',['stocks'])])
def test_alias_output_matches(result_env,capsys,verb,tail):
    answered(result_env[0])
    a=run('goal',verb,*tail); full=capsys.readouterr()
    b=run(verb,*tail); short=capsys.readouterr()
    assert a==b==0 and full==short

@pytest.mark.parametrize('prefix',[['goal','add'],['add']])
def test_add_alias_real_batch_matches(result_env,capsys,prefix,tmp_path):
    checks=tmp_path/'checks.json'; checks.write_text(json.dumps(acc()))
    assert run(*prefix,'stocks','same request','--acceptance',str(checks),'-q')==0
    out=capsys.readouterr(); assert out.out=='stocks:1\n' and not out.err
    assert result_env[0].get('stocks:1').goal=='same request'
    assert len(result_env[0].goals('stocks'))==1
