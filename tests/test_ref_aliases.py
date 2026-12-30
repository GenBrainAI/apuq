"""Canonical goal references must identify the same durable receipt keys."""
import pytest
from protocol_fixtures import conversation_q as q

from apuq.errors import Conflict, NotFound
from conftest import OWNER, WORKER
from test_conversations import conversation, goal, publish


@pytest.mark.parametrize("alias", ["Q:01", "Q:１"])
def test_alias_cannot_publish_under_a_different_record_key(q, alias):
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    assert g.ref == "Q:1"
    with pytest.raises(NotFound, match="goal reference"):
        q.commit_execution(WORKER, alias, commit_id="commit-1",
                           claim_generation=g.claim_generation,
                           expected_revision=0, response="result-marker")
    assert q.store.list_records("commit", "Q:") == []
    assert q.store.list_records("execution", "Q:") == []
    assert q.get_conversation(OWNER, "Q:c")["revision"] == 0
    receipt = publish(q, g)
    assert q.get_commit(WORKER, "Q:1", "commit-1") == receipt
    assert publish(q, g) == receipt
    assert len(q.store.list_records("commit", "Q:")) == 1
    assert len(q.store.list_records("execution", "Q:")) == 1


@pytest.mark.parametrize("alias", ["Q:01", "Q:１"])
def test_canonical_publication_cannot_be_replayed_via_alias(q, alias):
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    receipt = publish(q, g)
    # Old code refuses on the ended lease; canonical parsing refuses earlier.
    with pytest.raises((Conflict, NotFound)):
        q.commit_execution(WORKER, alias, commit_id="other",
                           claim_generation=g.claim_generation,
                           expected_revision=1, response="duplicate")
    assert q.get_commit(WORKER, g.ref, "commit-1") == receipt
    assert len(q.store.list_records("commit", "Q:")) == 1
    assert len(q.store.list_records("execution", "Q:")) == 1
    assert q.get_conversation(OWNER, "Q:c")["revision"] == 1
