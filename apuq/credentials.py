"""Owner-issued, queue-scoped bearer credentials. Only digests persist.

Bootstrap registry identities administer credentials. Issued identities carry an
immutable queue/right ceiling in addition to the normal live queue grants.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from uuid import uuid4
from pathlib import Path

from .core import APUQ
from .errors import InvalidGoal, NotFound, RoleRefused
from .model import ScopedIdentity
from .names import IDENTITY_RULE, identity_problem, shown
from .store import SQLiteStore


class Credentials:
    def __init__(self, db, bootstrap):
        self.db, self.bootstrap = db, bootstrap

    def authenticate(self, token):
        from .bearer import Unauthorized, authenticate_token, TOKEN_PATTERN
        try:
            return authenticate_token(token, self.bootstrap)
        except Unauthorized:
            pass
        if not TOKEN_PATTERN.fullmatch(token) or not Path(self.db).is_file():
            raise Unauthorized('unknown bearer token')
        store = SQLiteStore(self.db)
        try:
            rows = store._read('SELECT identity, queue, rights FROM credentials WHERE digest=? AND revoked=0',
                               (hashlib.sha256(token.encode('ascii')).hexdigest(),))
            if not rows:
                raise Unauthorized('unknown bearer token')
            row = rows[0]
            return ScopedIdentity(row['identity'], row['queue'], json.loads(row['rights']))
        finally:
            store.close()

    @staticmethod
    def owner(service, actor, queue):
        # One RoleRefused for a missing queue and for a queue the actor does not own (audit F2).
        q = service.store.get_queue(queue)
        if isinstance(actor, ScopedIdentity) or q is None or actor != q.owner:
            raise RoleRefused('credentials', queue, 'queue owner with bootstrap credential', actor)

    def issue(self, actor, queue, identity, rights):
        store = SQLiteStore(self.db)
        try:
            service = APUQ(store)
            self.owner(service, actor, queue)
            if identity_problem(identity):  # names.py: the refusal log's rule, so the holder can be traced
                raise InvalidGoal(f'identity must be {IDENTITY_RULE}: {shown(identity)}')
            if not rights or len(set(rights)) != len(rights) or set(rights) - {'view', 'run', 'write'}:
                raise InvalidGoal('credential rights must be unique view, run or write')
            if identity in self.bootstrap.values() or store._read('SELECT name FROM queues WHERE owner=?', (identity,)):
                raise InvalidGoal('outside identity must not be a bootstrap identity or queue owner')
            token = secrets.token_urlsafe(48)
            digest = hashlib.sha256(token.encode('ascii')).hexdigest()
            cid = uuid4().hex
            # Credential and its normal grants become visible together.
            with store._tx() as c:
                c.execute('INSERT INTO credentials VALUES (?,?,?,?,?,?,0)',
                          (cid, queue, str(actor), identity, json.dumps(sorted(rights)), digest))
                for right in rights:
                    c.execute('INSERT OR IGNORE INTO grants VALUES (?,?,?)', (queue, identity, right))
                store._append(c, service._event(queue, None, actor, 'credential_issued',
                              credential_id=cid, principal=identity, rights=sorted(rights)))
            return {'id': cid, 'queue': queue, 'identity': identity, 'rights': sorted(rights), 'token': token}
        finally:
            store.close()

    def list(self, actor, queue):
        store = SQLiteStore(self.db)
        try:
            self.owner(APUQ(store), actor, queue)
            return [dict(id=r['id'], queue=r['queue'], identity=r['identity'], rights=json.loads(r['rights']),
                         revoked=bool(r['revoked'])) for r in store._read(
                             'SELECT id, queue, identity, rights, revoked FROM credentials WHERE queue=? ORDER BY id', (queue,))]
        finally:
            store.close()

    def revoke(self, actor, queue, cid):
        store = SQLiteStore(self.db)
        try:
            service = APUQ(store)
            self.owner(service, actor, queue)
            with store._tx() as c:
                row = c.execute('SELECT revoked FROM credentials WHERE id=? AND queue=?', (cid, queue)).fetchone()
                if row is None:
                    raise NotFound('no such credential on queue')
                if not row['revoked']:
                    c.execute('UPDATE credentials SET revoked=1 WHERE id=?', (cid,))
                    store._append(c, service._event(queue, None, actor, 'credential_revoked', credential_id=cid))
            return {'id': cid, 'revoked': True}
        finally:
            store.close()
