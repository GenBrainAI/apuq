"""Explicit conversation queues and pre-protocol mixed-store test data."""
from dataclasses import asdict

import pytest

from apuq import APUQ, SQLiteStore
from conftest import OWNER, VERIFIER


@pytest.fixture
def conversation_q(db, clock):
    q = APUQ(SQLiteStore(db), clock=clock)
    q.create_queue('Q', OWNER, domain='test', apu_type='w', protocol='conversation')
    q.grant(OWNER, 'Q', VERIFIER, 'verify')
    return q


def legacy_ordinary(q, queue, goal, *, acceptance):
    """Import an ordinary pre-protocol row without changing the live add rules.

    Construct the row through a separate ordinary queue, then import it at the
    old store boundary and mark the queue as the migration would derive it.
    Used only for regression tests of reading historical mixed queues.
    """
    seed = APUQ(SQLiteStore())
    seed.create_queue(queue, q.queue(queue).owner)
    row = seed.add_goal(q.queue(queue).owner, queue, goal, acceptance=acceptance)
    values = asdict(row)
    values.pop('id')
    seed.store.close()
    with q.store.transaction():
        result = q.store.insert_goal(values, 'added', row.owner, row.created_at, {})
        q.store._conn.execute('UPDATE queues SET protocol = ? WHERE name = ?', ('mixed', queue))
    assert q.queue(queue).protocol == 'mixed'
    return result
