"""create_conversation checks the queue name before it writes, by the rule every later read applies.

Cycle-4 finding conversation-long-queue-name: a queue name has no length bound, a conversation
reference allows 1-128 characters for it. In a queue with a longer name, create_conversation stored
and committed the conversation and only then failed in its own read-back: the caller got 422, a retry
got 409 "conversation exists", and the stored conversation could never be read, bound or used.
"""

from __future__ import annotations

import pytest

from apuq import APUQ, SQLiteStore
from apuq.errors import InvalidGoal
from apuq.model import WIP, Queue

OWNER = "owner-q"


@pytest.fixture
def q(tmp_path) -> APUQ:
    return APUQ(SQLiteStore(str(tmp_path / "apuq.db")))


def stored_before_the_name_rule(q: APUQ, name: str) -> None:
    # Since the one name rule (ceo 19768) create_queue refuses a name over 128; a store made before it can still
    # hold one, and the conversation layer must still bound it.
    with pytest.raises(InvalidGoal, match="queue name must be"):
        q.create_queue(name, OWNER)
    q.store.create_queue(Queue(name, OWNER, "", None, WIP),
                         q._event(name, None, OWNER, "queue_created", owner=OWNER, domain="", apu_type=None, wip=WIP))


def records(q: APUQ, queue: str) -> list:
    return [q.store.get_record("conversation", f"{queue}:c"), q.store.get_record("revision", f"{queue}:c:0")]


def test_a_129_character_queue_refuses_the_conversation_and_stores_nothing(q):
    long = "L" * 129
    stored_before_the_name_rule(q, long)
    for attempt in range(2):  # the retry is the same 422, not 409 "conversation exists"
        with pytest.raises(InvalidGoal, match="queue: expected 1-128"):
            q.create_conversation(OWNER, long, id="c", objective="o", instructions="")
    assert records(q, long) == [None, None]
    assert "conversation_created" not in [e.event for e in q.log(queue=long)]


def test_control_a_128_character_queue_creates_and_reads_the_conversation(q):
    name = "K" * 128
    q.create_queue(name, OWNER)  # valid again since #94 r2 (no 48-run clause for queue names)
    created = q.create_conversation(OWNER, name, id="c", objective="o", instructions="")
    assert created["ref"] == f"{name}:c" and created["revision"] == 0
    assert None not in records(q, name)
    assert [e.event for e in q.log(queue=name)].count("conversation_created") == 1
    assert q.get_conversation(OWNER, f"{name}:c")["objective"] == "o"
