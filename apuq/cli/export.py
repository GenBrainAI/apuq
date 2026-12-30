"""Read authorized answers and export one counted goal snapshot without silent loss."""
from __future__ import annotations

import csv
import io
import json
import re
import sys
from urllib.parse import quote

from ..names import queue_problem, shown
from . import client, goal, watch
from .out import AUTH, LIMIT, NO, USAGE, CliError, _cell, note

RESERVED = {'ref', 'state', 'answer'}
# CWE-1236: a spreadsheet runs a CSV cell that starts with one of these as a formula.
FORMULA_START = ('=', '+', '-', '@', '\t', '\r')
# Some import paths trim leading whitespace first, so these count after it too.
FORMULA_SIGN = ('=', '+', '-', '@')
# Zero-width characters a reader may drop too; str.isspace is False for them.
ZERO_WIDTH = '\u200b\ufeff\u2060\u180e'
LEADING_SPACE = re.compile('^[\\s' + ZERO_WIDTH + ']+')
# A plain signed decimal is data, not a formula, and stays a number in the sheet.
PLAIN_NUMBER = re.compile(r'[+-]?[0-9]+(?:\.[0-9]+)?')


def _write(text):
    # Same printable-character policy as _cell, preserving answer layout.
    # Pipes carry the original data (including token-shaped answer text).
    if sys.stdout.isatty():
        text = ''.join(ch if ch.isprintable() or ch in '\n\t' else '?' for ch in text)
    sys.stdout.write(text)


def result_args(parser):
    parser.add_argument('ref', metavar='REF')


def export_args(parser):
    parser.add_argument('queue', metavar='Q')
    parser.add_argument('--state', choices=('answered', 'done', 'all'), default='answered')
    parser.add_argument('--format', choices=('csv', 'jsonl', 'md'), default='csv',
                        help="csv (default) puts ' before a cell that starts with = + - @ tab or CR,\n"
                             "or with = + - @ after leading spaces,\n"
                             "so a spreadsheet shows it as text, not a formula; -5 stays a number.\n"
                             "Every csv cell is in double quotes, so a ; or tab import cannot split it.\n"
                             "jsonl and md keep the exact text")


def _queue(directory, token, name):
    value = client.call_owner(directory, '/queues/' + quote(name, safe=''), token=token)
    if (not isinstance(value, dict) or value.get('protocol') not in ('goals', 'conversation', 'mixed')
            or not isinstance(value.get('my_rights'), list)):
        watch.invalid_response('the queue has no protocol or rights')
    if value['protocol'] in ('conversation', 'mixed') and not {'write', 'verify'}.intersection(value['my_rights']):
        raise CliError(AUTH, 'the queue cannot be read', f'missing grant: write or verify on {shown(_cell(name), False)}')
    return value['protocol']


def _conversation(g, protocol):
    return protocol == 'conversation' or protocol == 'mixed' and bool(g.get('conversation'))


def _has_commit(g):
    evidence = g.get('evidence')
    return isinstance(evidence, dict) and isinstance(evidence.get('commit_id'), str) and bool(evidence['commit_id'])


def _answer(g, protocol, directory, token):
    # The queue protocol decides the field. Only a migrated mixed queue selects per goal.
    return watch._answer({**g, 'conversation': _conversation(g, protocol)}, directory, token)


def _rows(payload, name):
    if not isinstance(payload, dict) or not isinstance(payload.get('goals'), list):
        watch.invalid_response('the full goal list is missing')
    projected = []
    for g in payload['goals']:
        if not isinstance(g, dict) or not watch.SUMMARY_FIELDS <= g.keys():
            watch.invalid_response('the full goal list has an invalid goal')
        projected.append({k: g[k] for k in watch.SUMMARY_FIELDS})
    watch._summary({**payload, 'goals': projected}, name)
    return payload['goals']


def result(args):
    name, colon, ident = args.ref.rpartition(':')
    if not colon or queue_problem(name) or not re.fullmatch(r'[1-9][0-9]{0,18}', ident) or int(ident) > 2**63 - 1:
        raise CliError(USAGE, 'goal reference is invalid', 'use QUEUE:ID')
    directory, token = goal._selected(args)
    protocol = _queue(directory, token, name)
    g = client.call_owner(directory, '/goals/' + quote(args.ref, safe=''), token=token)
    _rows({'queue': name, 'hidden': 0, 'goals': [g]}, name)
    if g['ref'] != args.ref:
        watch.invalid_response('the goal reference does not match')
    if g['state'] not in ('testing', 'done'):
        raise CliError(NO, 'goal has no answer',
                       'not answered yet' if g['state'] in ('todo', 'in_progress') else shown(g['state'], False),
                       ('goal', 'watch', name))
    answer = _answer(g, protocol, directory, token)
    _write(answer)
    if not answer.endswith('\n'):
        sys.stdout.write('\n')
    return 0


def _excluded(g, directory, token):
    label = 'running' if g['state'] == 'in_progress' else g['state']
    code = NO
    if g['state'] == 'todo':
        response = client.call_owner(directory, '/goals/' + quote(g['ref'], safe='') + '/log', token=token) \
            if g['claim_generation'] else {'log': []}
        if not isinstance(response, dict):
            watch.invalid_response('the goal log is invalid')
        reason, detail = watch.last_reason(g, response.get('log'))
        label += ' ' + _cell(reason)
        if reason == 'limit':
            code = LIMIT
        if detail.get('retry_after'):
            label += ' retry_after=' + _cell(detail['retry_after'])
    return code, _cell(g['ref']) + ' ' + label


def _csv_cell(value):
    # CSV only: a leading quote makes the spreadsheet show the text instead of running it.
    if not isinstance(value, str):
        return value
    lead = LEADING_SPACE.sub('', value)
    if ((value.startswith(FORMULA_START) and not PLAIN_NUMBER.fullmatch(value))
            or (lead.startswith(FORMULA_SIGN) and not PLAIN_NUMBER.fullmatch(lead))):
        return "'" + value
    return value


def _render(rows, columns, fmt):
    out = io.StringIO(newline='')
    if fmt == 'csv':
        # Every cell in double quotes: a ';' locale or a tab import cannot split "x;=cmd" so "=cmd" runs.
        writer = csv.writer(out, lineterminator='\n', quoting=csv.QUOTE_ALL)
        writer.writerow([_csv_cell(key) for key in columns])
        for row in rows:
            writer.writerow([_csv_cell(row[key]) for key in columns])
    elif fmt == 'jsonl':
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')
    else:
        for row in rows:
            out.write('## ' + row['ref'] + '\n\n')
            for key in columns[1:-1]:
                # JSON-quoted metadata keeps embedded newlines and delimiters explicit.
                out.write('- ' + json.dumps(key, ensure_ascii=False) + ': ' + json.dumps(row[key], ensure_ascii=False) + '\n')
            fence = '`' * max(3, 1 + max((len(run) for run in re.findall(r'`+', row['answer'])), default=0))
            out.write('\n' + fence + '\n' + row['answer'] + '\n' + fence + '\n\n')
    return out.getvalue()


def export(args):
    if queue_problem(args.queue):
        raise CliError(USAGE, 'queue name is invalid', 'use a queue name, not a path')
    directory, token = goal._selected(args)
    protocol = _queue(directory, token, args.queue)
    payload = client.call_owner(directory, '/queues/' + quote(args.queue, safe='') + '/goals?view=full', token=token)
    goals = _rows(payload, args.queue)
    source_keys, records, omissions, status = [], [], [], 0
    for g in goals:
        selected = args.state == 'all' or g['state'] == 'done' or args.state == 'answered' and g['state'] == 'testing'
        if not selected:
            code, line = _excluded(g, directory, token)
            status = max(status, code)
            omissions.append(line)
            continue
        answer = ''
        if g['state'] in ('testing', 'done'):
            if _conversation(g, protocol) and not _has_commit(g):
                omissions.append(_cell(g['ref']) + ' no conversation commit')
                status = max(status, NO)
                continue
            answer = _answer(g, protocol, directory, token)
        source = g.get('source')
        if source is None:
            source = {}
        if not isinstance(source, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in source.items()):
            watch.invalid_response('the goal source is not a string mapping')
        if RESERVED.intersection(source):
            raise CliError(USAGE, 'source columns collide with export fields', 'rename source columns ref, state or answer before export')
        for key in source:
            if key not in source_keys:
                source_keys.append(key)
        records.append((g, source, answer))
    columns = ['ref', 'state', *source_keys, 'answer']
    rows = [{'ref': g['ref'], 'state': g['state'], **{k: source.get(k, '') for k in source_keys}, 'answer': answer}
            for g, source, answer in records]
    # Complete all reads and validation before publishing even a header.
    output = _render(rows, columns, args.format)
    _write(output)
    for line in omissions:
        note(line)
    return status
