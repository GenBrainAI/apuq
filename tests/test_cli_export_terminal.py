"""Untrusted answers are data in pipes and inert text on terminals."""
import csv
import io
import json
import sys

import pytest
from test_cli_result import api, result_env, run, add

ANSWER = '雪\tvalue\n\x1b]52;c;payload\x07\x1b[2J\x9b31m\u202e\u2066\r\x00\n'


@pytest.mark.parametrize('tty', [True, False])
@pytest.mark.parametrize('fmt', ['result', 'csv', 'jsonl', 'md'])
def test_answer_terminal_or_pipe(result_env, monkeypatch, tty, fmt):
    q = result_env[0]
    g = add(q)
    q.claim('w/1', g.ref)
    q.evidence('w/1', g.ref, {'answer': ANSWER})
    stream = io.StringIO()
    monkeypatch.setattr(stream, 'isatty', lambda: tty)
    monkeypatch.setattr(sys, 'stdout', stream)
    args = ('goal', 'result', g.ref) if fmt == 'result' else ('goal', 'export', 'stocks', '--format', fmt)
    assert run(*args) == 0
    text = stream.getvalue()
    if tty:
        assert all(c.isprintable() or c in '\n\t' for c in text)
        assert '\n' in text and '雪' in text
        if fmt != 'jsonl':
            assert '\t' in text
    elif fmt == 'result':
        assert text.encode() == ANSWER.encode()
    elif fmt == 'csv':
        assert list(csv.DictReader(io.StringIO(text)))[0]['answer'].encode() == ANSWER.encode()
    elif fmt == 'jsonl':
        assert json.loads(text)['answer'].encode() == ANSWER.encode()
    else:
        assert ANSWER in text


@pytest.mark.parametrize('run_length', [3, 9])
def test_markdown_answer_cannot_close_fence(result_env, monkeypatch, run_length):
    q = result_env[0]
    answer = 'before\n' + '`' * run_length + '\n## stocks:forged\n\nend'
    g = add(q)
    q.claim('w/1', g.ref)
    q.evidence('w/1', g.ref, {'answer': answer})
    stream = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', stream)
    assert run('goal', 'export', 'stocks', '--format', 'md') == 0
    fence = '`' * (run_length + 1)
    assert '\n' + fence + '\n' + answer + '\n' + fence + '\n' in stream.getvalue()
