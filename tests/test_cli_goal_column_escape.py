"""Untrusted column labels cannot forge diagnostic lines or terminal commands."""
import csv
import io
import json

import pytest

from cli_harness import run as run_cli, user_env
from test_goal_source_batch import ok


@pytest.mark.parametrize('format_', ['csv', 'jsonl'])
@pytest.mark.parametrize('column', ['name\nerror: forged\x1b]0;x\x07', 'name'])
def test_missing_template_column_is_terminal_safe(tmp_path, format_, column):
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
    response = run_cli(user_env(tmp_path), 'goal', 'add', 'stocks', '--from', '-',
                       '--template', '{missing}', '--acceptance', str(checks), input_text=data)
    ok(response.returncode == 2 and response.stdout == '')
    # The established error/because form has two lines, one error and one reason.
    lines = response.stderr.splitlines()
    ok(len(lines) == 2 and lines[0] == 'error: goal input is invalid')
    ok(lines[1].startswith('because: template names {missing}; the input has columns '))
    ok(all(ch.isprintable() or ch == '\n' for ch in response.stderr))
    safe_column = 'name?error: forged?]0;x?' if column != 'name' else 'name'
    ok(lines[1].endswith(safe_column))
    ok(not (tmp_path / 'apuq').exists())
