"""Goal add/list: validate the complete input before sending one atomic batch."""
from __future__ import annotations

import csv
import io
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

import yaml

from ..errors import InvalidGoal
from ..core import answer_record
from ..model import STATES
from ..names import shown
from ..source import validate_source
from . import client
from .queue import _owner
from .out import AUTH, USAGE, UNREACHABLE, CliError, note, render, _cell, redact

BATCH_MAX_BYTES = 8 * 1024 * 1024
# Permit a complete encoded batch plus CSV/JSONL overhead, while bounding file reads.
INPUT_MAX_BYTES = 16 * 1024 * 1024
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')


def add_args(parser):
    parser.add_argument('queue', metavar='Q')
    parser.add_argument('text', nargs='?', metavar='TEXT')
    parser.add_argument('--from', dest='from_file', metavar='FILE')
    parser.add_argument('--template')
    parser.add_argument('--acceptance', metavar='FILE')
    parser.add_argument('-q', '--quiet', action='store_true')


def list_args(parser):
    parser.add_argument('queue', metavar='Q')
    parser.add_argument('--state')
    parser.add_argument('-q', '--quiet', action='store_true')


def logs_args(parser):
    parser.add_argument('ref', metavar='REF')


def _bad_log():
    return CliError(UNREACHABLE, 'server returned an invalid goal log',
                    'GET log returned invalid event data', ('server', 'status'))


def _log_line(event):
    if (not isinstance(event, dict) or any(not isinstance(event.get(k), str) for k in ('at', 'actor', 'event'))
            or not isinstance(event.get('detail'), dict)):
        raise _bad_log()
    # Build a new detail map: rendering never mutates the server response or store.
    detail = dict(event['detail'])
    marker = detail.pop('evidence_answer_digest', False)
    answer = None
    evidence = detail.get('evidence')
    if event['event'] == 'evidence' and isinstance(evidence, dict) and 'answer' in evidence:
        evidence = dict(evidence)
        value = evidence.pop('answer')
        if marker is True:
            if (not isinstance(value, dict) or set(value) != {'bytes', 'sha256'}
                    or type(value['bytes']) is not int or value['bytes'] < 0
                    or not isinstance(value['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', value['sha256'])):
                raise _bad_log()
            answer = value
        else:
            try:
                answer = answer_record(value)
            except InvalidGoal:
                raise _bad_log() from None
        if evidence:
            detail['evidence'] = evidence
        else:
            detail.pop('evidence')
    if event['event'] == 'release' and detail.get('reason_code') is None:
        detail['reason_code'] = 'none (older worker)'
    fields = [redact(_cell(event[k])) for k in ('at', 'actor', 'event')]
    for key, value in detail.items():
        try:
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True,
                                                                 allow_nan=False, separators=(',', ':'))
        except (TypeError, ValueError, RecursionError):
            raise _bad_log() from None
        fields.append(redact(_cell(key) + '=' + _cell(text)))
    if answer is not None:
        # A computed/validated digest is deliberately displayed: generic bearer
        # redaction would erase the 64 hex characters required by this command.
        fields.append(f"answer=<{answer['bytes']} bytes, sha256 {answer['sha256']}>")
    return ' '.join(fields)


def logs(args):
    directory, token = _selected(args)
    result = client.call_owner(directory, '/goals/' + quote(args.ref, safe='') + '/log', token=token)
    rows = result.get('log') if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise _bad_log()
    # Validate every row before printing any output, including older raw events.
    lines = [_log_line(event) for event in rows]
    for line in lines:
        print(line)
    return 0


def invalid(reason, try_=None):
    raise CliError(USAGE, 'goal input is invalid', reason, try_)


def read_file(path, limit, *, stdin=False):
    failed = False
    try:
        if stdin and path == '-':
            data = sys.stdin.buffer.read(limit + 1)
        else:
            with Path(path).open('rb') as stream:
                data = stream.read(limit + 1)
        if len(data) > limit:
            invalid('input exceeds the size limit', 'split FILE')
        return data.decode('utf-8-sig')
    except (OSError, UnicodeError, ValueError):
        failed = True
    if failed:
        invalid(f'cannot read UTF-8 input {shown(path, False)}')


def acceptance(path):
    if not path:
        invalid('--acceptance FILE is required')
    raw = read_file(path, 1024 * 1024)
    value = None
    try:
        value = yaml.safe_load(raw)
    except (yaml.YAMLError, RecursionError, ValueError):
        pass
    if not isinstance(value, list) or not value:
        invalid(f'{shown(path, False)}: acceptance must be a non-empty list of checks')
    for i, item in enumerate(value):
        if (not isinstance(item, dict) or set(item) - {'check', 'known_negative'}
                or not isinstance(item.get('check'), str) or not item['check'].strip()
                or type(item.get('known_negative', False)) is not bool):
            invalid(f'{shown(path, False)}: acceptance item {i+1} requires check text and optional known_negative boolean')
    if not any(item.get('known_negative', False) for item in value):
        invalid(f'{shown(path, False)}: at least one check must have known_negative: true')
    return value


def template_parts(template):
    """Parse only names and escaped braces; never delegate to Python formatting."""
    parts, literal, index = [], [], 0
    while index < len(template):
        ch = template[index]
        if template[index:index+2] in ('{{', '}}'):
            literal.append(ch)
            index += 2
            continue
        if ch == '{':
            end = template.find('}', index+1)
            field = template[index+1:end] if end >= 0 else ''
            if end < 0 or not _NAME.fullmatch(field):
                invalid(f'invalid template placeholder {shown(template[index:end+1] if end >= 0 else template[index:], False)}')
            parts.append((False, ''.join(literal)))
            literal = []
            parts.append((True, field))
            index = end+1
            continue
        if ch == '}':
            invalid('invalid template placeholder }')
        literal.append(ch)
        index += 1
    parts.append((False, ''.join(literal)))
    return parts


def rows_from(raw):
    if raw.lstrip().startswith('{'):
        rows = []
        for line_number, line in enumerate(raw.splitlines(), 1):
            if not line.strip():
                continue
            row = None
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                pass
            if not isinstance(row, dict) or any(not isinstance(v, str) for v in row.values()):
                invalid(f'JSONL line {line_number} must be an object of string values')
            rows.append(row)
    else:
        rows = None
        try:
            reader = csv.DictReader(io.StringIO(raw), strict=True)
            columns = reader.fieldnames
            if not columns or len(columns) != len(set(columns)) or any(not c for c in columns):
                invalid('CSV needs non-empty unique column names')
            rows = list(reader)
        except csv.Error:
            pass
        if rows is None:
            invalid('invalid CSV input')
    if not rows:
        invalid('input has no data rows')
    if len(rows) > 1000:
        invalid(f'goal add sends at most 1000 goals in one all-or-none batch (got {len(rows)})', 'split FILE')
    return rows


def prepare(args):
    checks = acceptance(args.acceptance)
    if args.from_file is not None:
        if args.text is not None:
            invalid('use TEXT or --from, not both')
        if args.template is None:
            invalid('--from requires --template')
        parts = template_parts(args.template)
        rows = rows_from(read_file(args.from_file, INPUT_MAX_BYTES, stdin=True))
        goals = []
        for number, row in enumerate(rows, 1):
            for is_field, field in parts:
                if not is_field:
                    continue
                if field not in row:
                    invalid(f"template names {{{field}}}; the input has columns {shown(', '.join(c for c in row if c is not None), False)}")
                if row[field] in ('', None):
                    invalid(f'row {number} column {field} is empty or missing')
            failure = None
            try:
                validate_source(row)
            except InvalidGoal as error:
                failure = str(error)
            if failure:
                invalid(f'row {number}: {failure}')
            text = ''.join(row[value] if is_field else value for is_field, value in parts)
            if not text.strip():
                invalid(f'row {number}: goal text is empty')
            goals.append({'goal': text, 'acceptance': checks, 'source': row})
    else:
        if args.template is not None:
            invalid('--template requires --from')
        if not args.text or not args.text.strip():
            invalid('TEXT or --from FILE is required')
        goals = [{'goal': args.text, 'acceptance': checks}]
    body = {'goals': goals}
    # Same encoding as call_owner: the wire bytes, not a smaller alternative encoding.
    if len(json.dumps(body).encode()) > BATCH_MAX_BYTES:
        invalid('encoded batch exceeds 8 MiB', 'split FILE')
    return body


def add(args):
    body = prepare(args)  # no credential read or request until every row is valid
    directory, token = _selected(args)
    path = '/queues/' + quote(args.queue, safe='')
    queue = client.call_owner(directory, path, token=token)
    protocol = queue.get('protocol') if isinstance(queue, dict) else None
    if protocol != 'goals':
        if protocol == 'conversation':
            invalid(f'queue {shown(args.queue, False)} uses protocol conversation; add a turn with conversation say, '
                    f'or start a new one with conversation start {shown(args.queue, False)} TEXT',
                    ('conversation', 'say', args.queue, 'ID', 'TEXT', '--acceptance', 'FILE'))
        if protocol == 'mixed':
            invalid(f'queue {shown(args.queue, False)} uses protocol mixed', ('queue', 'create', 'NEW', '--protocol', 'goals'))
        invalid('queue returned an unsupported protocol')
    try:
        result = client.call_owner(directory, path + '/goals/batch', token=token, method='POST', body=body)
    except CliError as error:
        # Render the server's actual refusal after the single enqueue attempt, never pre-empt its audit.
        if (error.code == AUTH and error.because.startswith('missing grant: write on ')
                and set(queue.get('my_rights', [])) == {'view', 'run'}):
            identity = client.call_owner(directory, '/whoami', token=token).get('identity')
            raise CliError(AUTH, 'the server refused adding a goal',
                           f'{shown(identity, False)} has role worker (view, run); adding a goal needs write') from None
        raise
    goals = result.get('goals') if isinstance(result, dict) else None
    if (not isinstance(goals, list) or len(goals) != len(body['goals'])
            or any(not isinstance(g, dict) or not isinstance(g.get('ref'), str) for g in goals)):
        raise CliError(UNREACHABLE, 'server returned an invalid batch receipt', 'inspect the queue before retrying', ('goal', 'list', args.queue))
    for goal, sent in zip(goals, body['goals']):
        print(redact(_cell(goal['ref']) if args.quiet else _cell(goal['ref']) + '\t' + _cell(sent['goal'])))
    if not args.quiet:
        note(f'added {len(goals)} goals to {shown(args.queue, False)}')
    return 0


def list_(args):
    if args.state is not None and args.state not in STATES:
        invalid(f'unknown state {shown(args.state, False)}')
    directory, token = _selected(args)
    path = '/queues/' + quote(args.queue, safe='') + '/goals'
    if args.state is not None:
        path += '?state=' + quote(args.state, safe='')
    result = client.call_owner(directory, path, token=token)
    goals = result.get('goals') if isinstance(result, dict) else None
    if not isinstance(goals, list) or any(not isinstance(g, dict) or not isinstance(g.get('ref'), str) for g in goals):
        raise CliError(UNREACHABLE, 'server returned an invalid goal list', 'GET goals returned no valid list', ('server', 'status'))
    render(goals, ('ref', 'state', 'goal'), 'ids' if args.quiet else 'table')
    return 0


def _selected(args):
    if getattr(args, 'identity', 'owner') == 'owner':
        return _owner()
    return client.selected_identity(args.identity)
