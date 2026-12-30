"""Q-T8: public help is complete, parseable and independent of credentials/state."""
import argparse
import shlex
import pytest
from apuq import cli
from apuq.cli import tree
from apuq.cli.out import EXIT_CODES, INTERRUPTED


def invoke_help(argv,capsys):
    try: code=cli.main(argv)
    except SystemExit as e: code=e.code
    out=capsys.readouterr()
    assert code==0 and not out.err
    return out.out


@pytest.mark.parametrize('command',tree.COMMANDS,ids=lambda c:c.noun+'-'+c.verb)
def test_every_p0_help_has_ordered_sections_and_real_examples(command,capsys):
    assert command.phase=='P0'
    purpose=getattr(command,'purpose','')
    examples=getattr(command,'examples',())
    assert purpose and getattr(command,'usage','') and getattr(command,'see_also',())
    assert 2 <= len(examples) <= 4
    words=[word for word in (command.noun,command.verb) if word]
    out=invoke_help([*words,'--help'],capsys)
    assert purpose in out
    positions=[out.index(section) for section in ('USAGE','EXAMPLES','FLAGS','SEE ALSO')]
    assert out.index(purpose)<positions[0] and positions==sorted(positions)
    for example in examples:
        assert 'apuq '+example in out
        parsed=cli.build_parser().parse_args(shlex.split(example))
        assert parsed._command.handler is not None
    for related in command.see_also:
        assert 'apuq '+related in out


def apu_parser():
    """The shortcuts are apu-only (PRD §3); apu mounts the tree with them and calls configure_root."""
    from apuq.cli.help import configure_root
    p=cli._Parser(prog='apu',description='APU purpose'); tree.mount(p.add_subparsers(dest='command',required=True),'apu')
    configure_root(p,tree.ALIASES)
    return p


def apu_help(argv,capsys):
    with pytest.raises(SystemExit) as error: apu_parser().parse_args(argv)
    out=capsys.readouterr()
    assert error.value.code==0 and not out.err
    return out.out


@pytest.mark.parametrize('alias',['add','watch','result','export'])
def test_alias_help_names_both_forms_and_preserves_identity(alias,capsys):
    out=apu_help([alias,'--help'],capsys)
    assert 'apu '+alias in out and 'apu goal '+alias in out
    assert '--identity' in out
    assert out.index('EXAMPLES')<out.index('FLAGS')<out.index('SEE ALSO')


def test_apuq_help_lists_no_common_commands(capsys):
    out=invoke_help(['--help'],capsys)
    assert 'COMMON COMMANDS' not in out


def test_top_level_common_commands_are_first(capsys):
    out=apu_help(['--help'],capsys)
    start=out.index('COMMON COMMANDS')
    end=out.index('COMMANDS',start+len('COMMON COMMANDS'))
    section=out[start:end]
    positions=[section.index('\n  '+word+' ') for word in ('add','watch','result','export')]
    assert positions==sorted(positions)
    assert end>start


def test_exit_codes_topic_generated_from_output_contract(capsys,monkeypatch):
    monkeypatch.setitem(EXIT_CODES,0,'known generated success')
    out=invoke_help(['help','exit-codes'],capsys)
    for code in range(8): assert f'{code}  {EXIT_CODES[code]}' in out
    assert f'{INTERRUPTED}  ' in out and 'signal convention' in out
    assert 'known generated success' in out


def test_unknown_topic_is_usage_refusal_not_execution(capsys,tmp_path):
    marker=tmp_path/'do-not-create'
    try: code=cli.main(['help',str(marker)])
    except SystemExit as e: code=e.code
    out=capsys.readouterr()
    assert code==2 and not marker.exists() and not out.out
    assert 'unknown help topic' in out.err


def test_help_lists_topics_and_never_reads_credentials(capsys,monkeypatch):
    from apuq.cli import client,secrets
    def forbidden(*a,**k): raise AssertionError('help tried to read credentials or contact the server')
    monkeypatch.setattr(client,'call_owner',forbidden)
    monkeypatch.setattr(secrets,'read_token',forbidden)
    out=invoke_help(['help'],capsys)
    assert 'exit-codes' in out
    assert 'EXAMPLES' in invoke_help(['goal','result','--help'],capsys)


def test_mount_allows_apu_owned_topic_without_global_registration(capsys):
    p=argparse.ArgumentParser(prog='apu')
    tree.mount(p.add_subparsers(required=True),'apu',topics={'agent-yaml':lambda prog:'SCHEMA FIELDS: fixture\n'})
    args=p.parse_args(['help','agent-yaml'])
    assert tree.dispatch(args)==0
    assert capsys.readouterr().out=='SCHEMA FIELDS: fixture\n'
    try: code=cli.main(['help','agent-yaml'])
    except SystemExit as e: code=e.code
    assert code==2
    capsys.readouterr()


def test_alias_and_full_use_same_command_after_help_configuration():
    p=apu_parser()
    for alias in ('add','watch','result','export'):
        arg='stocks:1' if alias=='result' else 'stocks'
        assert p.parse_args([alias,arg])._command is p.parse_args(['goal',alias,arg])._command


def test_parse_error_stays_usage_only_and_never_echoes_token(capsys):
    canary='misplaced-token-'+'x'*80
    with pytest.raises(SystemExit) as error:
        cli.main(['goal','result','stocks:1','--not-a-real-flag',canary])
    out=capsys.readouterr()
    assert error.value.code==2 and not out.out and canary not in out.err
    # T9 (HLD §6): the refusal names its values with token-shaped runs replaced, then try: <cmd> --help.
    tried='try: apuq goal result --help' in out.err.splitlines()
    assert tried and '[redacted]' in out.err and 'EXAMPLES' not in out.err


def test_unknown_topic_redacts_token_shaped_input(capsys):
    canary='topic-token-'+'x'*80
    assert cli.main(['help',canary])==2
    out=capsys.readouterr()
    assert not out.out and canary not in out.err and 'topic-token' not in out.err


def test_unknown_topic_never_echoes_the_caller_topic(capsys):
    # Stack fix (task-7f1becc8): the topic is raw argv, so the refusal is a fixed text, not a redacted echo.
    topic='nosuchtopic-marker'
    assert cli.main(['help',topic])==2
    out=capsys.readouterr()
    echoed=topic in out.err
    assert not echoed, 'the unknown-topic refusal echoes the caller topic'
    assert 'because: no static topic by that name' in out.err


def test_topic_registry_cannot_override_generated_exit_codes():
    parser=argparse.ArgumentParser(prog='apu')
    with pytest.raises(ValueError,match='exit-codes'):
        tree.mount(parser.add_subparsers(),'apu',topics={'exit-codes':lambda _: 'wrong'})


def test_root_formatter_supports_apu_consumer(capsys):
    from apuq.cli.help import configure_root
    p=argparse.ArgumentParser(prog='apu',description='APU purpose')
    tree.mount(p.add_subparsers(required=True),'apu')
    configure_root(p,tree.ALIASES)
    with pytest.raises(SystemExit): p.parse_args(['--help'])
    out=capsys.readouterr().out
    assert out.startswith('APU purpose') and 'COMMON COMMANDS' in out
    with pytest.raises(SystemExit): p.parse_args(['result','--help'])
    out=capsys.readouterr().out
    assert 'apu goal result' in out and 'apuq' not in out
