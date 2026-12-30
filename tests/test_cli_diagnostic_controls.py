"""Refusal fields cannot control a terminal or forge extra diagnostic lines."""
import csv
import io
import json

import pytest

from apuq.cli.out import CliError, emit
from cli_harness import run, user_env
from test_goal_source_batch import ok


@pytest.mark.parametrize('format_', ['csv', 'jsonl'])
@pytest.mark.parametrize('column,safe', [
    ('ti\x1b[31mck\x07er', 'ti?[31mck?er'),
    ('na\x1b]0;pwn\x07me', 'na?]0;pwn?me'),
    ('name\nerror: forged\r\t\x7f', 'name?error: forged???'),
    ('printable café', 'printable café'),
])
def test_cli_input_column_controls(tmp_path, format_, column, safe):
    checks = tmp_path / 'checks.yaml'
    checks.write_text('- check: positive\n- check: negative\n  known_negative: true\n')
    if format_ == 'csv':
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow([column])
        writer.writerow(['value'])
        data = stream.getvalue()
    else:
        data = json.dumps({column: 'value'}) + '\n'
    result = run(user_env(tmp_path), 'goal', 'add', 'stocks', '--from', '-',
                 '--template', '{zzz}', '--acceptance', str(checks), input_text=data)
    ok(result.returncode == 2 and result.stdout == '')
    # Count bytes, permitting only the renderer's line separators.
    raw_controls = sum(byte < 32 and byte != 10 or byte == 127
                       for byte in result.stderr.encode('utf-8'))
    ok(raw_controls == 0)
    ok(result.stderr == 'error: goal input is invalid\n'
       'because: template names {zzz}; the input has columns ' + safe + '\n')
    ok(not (tmp_path / 'apuq').exists())


@pytest.mark.parametrize('field', ['what', 'because', 'try_sentence', 'try_tuple', 'prog'])
@pytest.mark.parametrize('value,safe', [
    ('bad\x1b]0;x\x07\nerror: forged\r\t\x7f\x85\u2028',
     'bad?]0;x??error: forged?????'),
    ('printable café /path --flag', 'printable café /path --flag'),
])
def test_shared_refusal_renderer_controls(field, value, safe):
    what, because, suggestion, prog = 'refused', 'reason', 'retry', 'apuq'
    expected = ['error: refused', 'because: reason', 'try: retry']
    if field == 'what':
        what = value
        expected[0] = 'error: ' + safe
    elif field == 'because':
        because = value
        expected[1] = 'because: ' + safe
    elif field == 'try_sentence':
        suggestion = value
        expected[2] = 'try: ' + safe
    elif field == 'try_tuple':
        suggestion = ('goal', 'show', value)
        expected[2] = 'try: apuq goal show ' + safe
    else:
        prog, suggestion = value, ('goal', 'show')
        expected[2] = 'try: ' + safe + ' goal show'
    error = CliError(2, what, because, suggestion)
    ok(error.lines(prog) == expected)
    stream = io.StringIO()
    emit(error, prog, stream)
    ok(stream.getvalue() == '\n'.join(expected) + '\n')


def test_refusal_redaction_and_optional_hint_are_preserved():
    marker = 'SYNTHETIC_' * 8
    error = CliError(4, 'refused', marker + '\x1b\x07')
    ok(error.lines('apuq') == ['error: refused', 'because: [redacted]??'])
    ok(error.code == 4)
