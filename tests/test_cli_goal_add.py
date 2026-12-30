"""Q-T3 G01-G08 through the real CLI and owner socket; reader-store controls."""
import json
import sqlite3

import pytest
# Distinguish this argv helper from subprocess.run positional environment arguments.
from cli_harness import local_dir, run as run_cli
from test_cli_queue import server
from test_goal_source_batch import ok


@pytest.fixture
def inputs(tmp_path, server):
    ok(run_cli(server, 'queue', 'create', 'stocks').returncode == 0)
    checks = tmp_path / 'checks.yaml'
    checks.write_text('- check: positive\n- check: negative\n  known_negative: true\n')
    rows = [{'ticker': f'T{i}', 'name': f'Name{i}'} for i in range(5)]
    data = tmp_path / 'rows.data'
    data.write_text('ticker,name\n' + ''.join(f'{r["ticker"]},{r["name"]}\n' for r in rows))
    return server, checks, data, rows


def stored(tmp_path):
    with sqlite3.connect(f'file:{local_dir(tmp_path) / "apuq.db"}?mode=ro', uri=True) as db:
        return db.execute('SELECT id,goal FROM goals WHERE queue="stocks" ORDER BY id').fetchall()


def add(inputs, *extra):
    env, checks, data, _ = inputs
    return run_cli(env, 'goal', 'add', 'stocks', '--from', str(data), '--template', 'Summarize {ticker} ({name})',
               '--acceptance', str(checks), *extra)


def test_csv_template_five_refs(tmp_path, inputs):
    response = add(inputs)
    ok(response.returncode == 0 and len(response.stdout.splitlines()) == 5)
    ok('added 5 goals to stocks' in response.stderr)
    ok(stored(tmp_path) == [(i+1, f'Summarize T{i} (Name{i})') for i in range(5)])
    ok(all('\tSummarize ' in line for line in response.stdout.splitlines()))


def test_q_refs_only(tmp_path, inputs):
    response = add(inputs, '-q')
    ok(response.returncode == 0 and response.stdout.splitlines() == [f'stocks:{i+1}' for i in range(5)])
    ok(len(stored(tmp_path)) == 5)


def test_empty_cell_exit_2_unchanged(tmp_path, inputs):
    inputs[2].write_text('ticker,name\nT1,One\nT2,Two\n,Three\n')
    response = add(inputs)
    ok(response.returncode == 2 and 'row 3' in response.stderr and 'ticker' in response.stderr)
    ok(stored(tmp_path) == [])


def test_unknown_placeholder_exit_2(tmp_path, inputs):
    response = add(inputs, '--template', 'about {sym}')
    ok(response.returncode == 2 and 'template names {sym}' in response.stderr and 'ticker, name' in response.stderr)
    ok(stored(tmp_path) == [])


@pytest.mark.parametrize('template', ['{ticker.__class__}', '{ticker[0]}', '{ticker!r}', '{ticker:>10}', '{}'])
def test_attribute_placeholder_exit_2(tmp_path, inputs, template):
    response = add(inputs, '--template', template)
    ok(response.returncode == 2 and template in response.stderr)
    ok(stored(tmp_path) == [])


def test_jsonl_stdin_five_goals(tmp_path, inputs):
    env, checks, _, rows = inputs
    response = run_cli(env, 'goal', 'add', 'stocks', '--from', '-', '--template', '{ticker}',
                   '--acceptance', str(checks), input_text='\n'.join(map(json.dumps, rows)))
    ok(response.returncode == 0 and len(stored(tmp_path)) == 5)
    ok([row[1] for row in stored(tmp_path)] == [r['ticker'] for r in rows])


def test_no_known_negative_names_file(tmp_path, inputs):
    inputs[1].write_text('- check: positive\n')
    response = add(inputs)
    ok(response.returncode == 2 and 'checks.yaml' in response.stderr and 'known_negative' in response.stderr)
    ok(stored(tmp_path) == [])


def test_missing_acceptance_names_flag(tmp_path, inputs):
    response = run_cli(inputs[0], 'goal', 'add', 'stocks', 'x')
    ok(response.returncode == 2 and '--acceptance' in response.stderr)
    ok(stored(tmp_path) == [])


def test_from_without_template_names_flag(tmp_path, inputs):
    response = run_cli(inputs[0], 'goal', 'add', 'stocks', '--from', str(inputs[2]), '--acceptance', str(inputs[1]))
    ok(response.returncode == 2 and '--template' in response.stderr)
    ok(stored(tmp_path) == [])


def test_conversation_queue_exit_2(tmp_path, inputs):
    ok(run_cli(inputs[0], 'queue', 'create', 'notes', '--protocol', 'conversation').returncode == 0)
    response = run_cli(inputs[0], 'goal', 'add', 'notes', 'x', '--acceptance', str(inputs[1]))
    ok(response.returncode == 2 and 'protocol conversation' in response.stderr)
    # The refusal points to the CLI that adds a turn, and to start for a new conversation (J15 review).
    lines = response.stderr.splitlines()
    ok('try: apuq conversation say notes ID TEXT --acceptance FILE' in lines)
    ok('conversation start notes TEXT' in response.stderr)
    ok('mcp --help' not in response.stderr)  # known-negative: the old pointer before the conversation CLI existed
    ok(stored(tmp_path) == [])


def test_mixed_queue_exit_2(tmp_path, inputs):
    with sqlite3.connect(local_dir(tmp_path) / 'apuq.db') as db:
        db.execute('UPDATE queues SET protocol="mixed" WHERE name="stocks"')
    response = add(inputs)
    ok(response.returncode == 2 and 'mixed' in response.stderr and '--protocol goals' in response.stderr)
    ok(stored(tmp_path) == [])


def test_body_over_cap_exit_2_before_send(tmp_path, inputs):
    inputs[2].write_text('ticker,name\n' + ('T,' + 'x'*9000 + '\n') * 950)
    response = add(inputs)
    ok(response.returncode == 2 and 'split' in response.stderr)
    ok(stored(tmp_path) == [])


def test_over_1000_rows_exit_2(tmp_path, inputs):
    inputs[2].write_text('ticker,name\n' + 'T,Name\n' * 1001)
    response = add(inputs)
    ok(response.returncode == 2 and 'got 1001' in response.stderr)
    ok(stored(tmp_path) == [])


def test_goal_list_state_todo_q(tmp_path, inputs):
    ok(add(inputs).returncode == 0)
    response = run_cli(inputs[0], 'goal', 'list', 'stocks', '--state', 'todo', '-q')
    ok(response.returncode == 0 and response.stdout.splitlines() == [f'stocks:{i+1}' for i in range(5)])
    other = run_cli(inputs[0], 'goal', 'list', 'stocks', '--state', 'done', '-q')
    ok(other.returncode == 0 and other.stdout == '')


def test_goal_list_bogus_state_exit_2(tmp_path, inputs):
    response = run_cli(inputs[0], 'goal', 'list', 'stocks', '--state', 'bogus')
    ok(response.returncode == 2 and 'bogus' in response.stderr)
    ok(stored(tmp_path) == [])
