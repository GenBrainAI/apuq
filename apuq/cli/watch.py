"""Watch authorized summary snapshots, fetching content only when versions change."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
from urllib.parse import quote

from ..model import STATES
from ..names import queue_problem, shown
from . import client, goal, local
from .out import AUTH, LIMIT, NO, UNREACHABLE, USAGE, CliError, _cell, emit, note, redact

SETTLED = {'testing', 'done', 'declined', 'cancelled', 'blocked', 'proposed'}
SUMMARY_FIELDS = {'ref', 'state', 'worker', 'version', 'claim_generation'}


class WorkerPresence:
    """Local P0 liveness: a record alone is not proof of a running worker."""

    def running(self, queue: str) -> bool:
        directory = local.worker_dir(queue)
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            return False
        except OSError:
            raise CliError(NO, 'worker presence cannot be read', 'cannot list the worker directory') from None
        for name in sorted(names):
            if name.endswith('.json'):
                identity = name[:-5]
                record = local.read_presence(queue, identity)
                if record is not None and local.worker_running(queue, identity):
                    return True
        return False


def _lines(value):
    try:
        n = int(value)
        if n >= 0:
            return n
    except ValueError:
        pass
    raise ValueError('--lines must be a nonnegative integer')


def add_args(parser):
    parser.add_argument('queue', metavar='Q')
    parser.add_argument('--until-done', action='store_true')
    parser.add_argument('--lines', type=_lines, default=10, metavar='N')
    parser.add_argument('--save', metavar='DIR')


def invalid_response(what):
    raise CliError(UNREACHABLE, 'server returned invalid watch data', what, ('server', 'status'))


def _summary(payload, queue):
    if (not isinstance(payload, dict) or payload.get('queue') != queue
            or type(payload.get('hidden')) is not int or payload['hidden'] < 0
            or not isinstance(payload.get('goals'), list)):
        invalid_response('the goal list needs goals and a hidden count')
    if payload['hidden']:
        raise CliError(AUTH, 'the goal list is incomplete',
                       f"{shown(str(payload['hidden']), False)} goals on {shown(_cell(queue), False)} read other queues this identity cannot read")
    rows, refs = payload['goals'], set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != SUMMARY_FIELDS
                or not isinstance(row['ref'], str)
                or not re.fullmatch(re.escape(queue) + r':[1-9][0-9]*', row['ref'])
                or row['ref'] in refs or not isinstance(row['state'], str) or row['state'] not in STATES
                or (row['worker'] is not None and not isinstance(row['worker'], str))
                or any(type(row[k]) is not int or row[k] < 0 for k in ('version', 'claim_generation'))):
            invalid_response('the summary has an invalid goal')
        refs.add(row['ref'])
    return rows


def last_reason(g, events):
    """An older release cannot outlive a later move to todo (HLD §7)."""
    if g['claim_generation'] == 0:
        return 'never claimed', {}
    if not isinstance(events, list):
        invalid_response('the goal log is missing')
    for event in reversed(events):
        if not isinstance(event, dict) or not isinstance(event.get('detail'), dict):
            invalid_response('the goal log has an invalid event')
        name, detail = event.get('event'), event['detail']
        if name == 'release':
            return detail.get('reason_code') or 'none (older worker)', detail
        if name == 'lease_expired':
            return 'lease_expired', detail
        if name in ('fail', 'unblock') and detail.get('to') == 'todo':
            return ('verify_failed' if name == 'fail' else 'unblocked'), detail
        if detail.get('to') == 'todo' or name == 'accept':
            return 'none (older worker)', detail
    return 'none (older worker)', {}


def _answer(g, directory, token):
    evidence = g.get('evidence')
    if g.get('conversation'):
        cid = evidence.get('commit_id') if isinstance(evidence, dict) else None
        if not isinstance(cid, str) or not cid:
            raise CliError(NO, 'goal has no answer', f"goal {shown(_cell(g['ref']), False)} has no conversation commit")
        receipt = client.call_owner(directory, '/goals/' + quote(g['ref'], safe='') + '/commits/' + quote(cid, safe=''), token=token)
        if not isinstance(receipt, dict) or not isinstance(receipt.get('response'), str):
            invalid_response('the conversation commit has no response')
        return receipt['response']
    value = evidence.get('answer', '') if isinstance(evidence, dict) else ''
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _save_directory(value, queue):
    if value is None:
        return None
    directory = Path(value)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Refuse all matching files before any poll, even dangling symlinks.
        for path in directory.iterdir():
            if re.fullmatch(re.escape(queue) + r'-[1-9][0-9]*\.txt', path.name):
                raise CliError(USAGE, 'answer file already exists', shown(str(path), False))
    except OSError:
        raise CliError(USAGE, 'cannot save answers', shown(str(directory), False)) from None
    return directory


def _save(directory, ref, answer):
    if directory is None:
        return
    path = directory / (ref.replace(':', '-') + '.txt')
    try:
        # O_EXCL refuses existing files and symlinks even after preflight.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(answer)
    except OSError:
        raise CliError(USAGE, 'cannot save answer exclusively', shown(str(path), False)) from None


def _exit(rows, cache, prog, queue):
    result = 0
    for row in rows:
        ref, state = row['ref'], row['state']
        if state in ('testing', 'done'):
            continue
        reason, detail = cache[ref][1]
        code = LIMIT if state == 'todo' and reason == 'limit' else NO
        result = max(result, code)
        label = reason if state == 'todo' else state
        because = f'{_cell(ref)} {_cell(label)}'
        if detail.get('note'):
            because += ': ' + shown(_cell(detail['note']), False)  # the free-text server note is capped (Q-T9 CSO N2)
        if detail.get('retry_after'):
            because += ' retry_after=' + _cell(detail['retry_after'])
        if code == LIMIT:
            because += '; run this after then'
        emit(CliError(code, 'goals are not all answered', because, ('goal', 'watch', queue, '--until-done')), prog)
    return result


def watch(args):
    if queue_problem(args.queue):
        raise CliError(USAGE, 'queue name is invalid', 'use a queue name, not a path')
    save = _save_directory(args.save, args.queue)
    directory, token = goal._selected(args)
    path = '/queues/' + quote(args.queue, safe='')
    cache, saved = {}, {}
    presence = WorkerPresence()
    while True:
        # Repeat rights check on polls: a revoked right cannot leave stale authorized content.
        queue = client.call_owner(directory, path, token=token)
        if (not isinstance(queue, dict) or queue.get('protocol') not in ('goals', 'conversation', 'mixed')
                or not isinstance(queue.get('my_rights'), list)):
            invalid_response('the queue has no protocol or rights')
        if queue['protocol'] in ('conversation', 'mixed') and not {'write', 'verify'}.intersection(queue['my_rights']):
            raise CliError(AUTH, 'the queue cannot be read', f'missing grant: write or verify on {shown(_cell(args.queue), False)}')
        rows = _summary(client.call_owner(directory, path + '/goals?view=summary', token=token), args.queue)
        for row in rows:
            ref = row['ref']
            if ref in cache and cache[ref][0] == row['version']:
                continue
            gpath = '/goals/' + quote(ref, safe='')
            g = client.call_owner(directory, gpath, token=token)
            if (not isinstance(g, dict) or g.get('ref') != ref or not isinstance(g.get('state'), str) or g.get('state') not in STATES
                    or any(type(g.get(k)) is not int for k in ('version', 'claim_generation'))):
                invalid_response('the goal detail is invalid')
            # A concurrent move means this snapshot is stale. Retry instead of concluding from it.
            if any(g.get(k) != row[k] for k in SUMMARY_FIELDS):
                break
            reason = ('', {})
            if g['state'] == 'todo':
                events = client.call_owner(directory, gpath + '/log', token=token) if g['claim_generation'] else {'log': []}
                if not isinstance(events, dict):
                    invalid_response('the goal log is invalid')
                reason = last_reason(g, events.get('log'))
            answer = _answer(g, directory, token) if g['state'] in ('testing', 'done') else None
            state = 'answered' if g['state'] == 'testing' else g['state']
            worker = ' ' + _cell(g['worker']) if g['state'] == 'in_progress' and g.get('worker') else ''
            print(redact(f'{_cell(ref)} {state}{worker}'), flush=True)
            if answer is not None:
                if args.lines:
                    for line in answer.splitlines()[-args.lines:]:
                        print(redact(_cell(line)) if line else '', flush=True)
                if ref not in saved or saved[ref] != answer:
                    _save(save, ref, answer)
                    saved[ref] = answer
            cache[ref] = (g['version'], reason)
        else:
            if args.until_done and all(r['state'] in SETTLED or r['state'] == 'todo' for r in rows):
                if not any(r['state'] == 'todo' for r in rows) or not presence.running(args.queue):
                    if not rows:
                        note(f'queue {_cell(args.queue)} is empty')
                    return _exit(rows, cache, args._prog, args.queue)
        time.sleep(2)
