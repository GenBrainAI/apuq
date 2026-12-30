"""Worker routes answer a missing queue exactly as an existing queue with no grant (queue-existence oracle)."""
import pytest

from apuq.errors import APUQError
from conftest import OWNER, WORKER, acc


CALLS = [
    lambda q, actor, ref: q.heartbeat(actor, ref, claim_generation=1),
    lambda q, actor, ref: q.release(actor, ref, claim_generation=1),
    lambda q, actor, ref: q.block(actor, ref, "credential", claim_generation=1),
    lambda q, actor, ref: q.report_usage(actor, ref, 1, claim_generation=1),
    lambda q, actor, ref: q.execution_input(actor, ref, 1),
]


def _probe(q, call, ref):
    with pytest.raises(APUQError) as caught:
        call(q, "outsider", ref)
    # The queue name is the only field that legitimately differs between the two probes.
    return caught.value.status, type(caught.value), str(caught.value).replace(ref.split(":")[0], "<queue>")


@pytest.mark.parametrize("call", CALLS, ids=["heartbeat", "release", "block", "usage", "input"])
def test_missing_queue_answers_like_existing_queue_without_grant(q, call):
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "task", acceptance=acc()).ref)
    existing = _probe(q, call, g.ref)
    missing = _probe(q, call, "NOPE:1")
    assert missing == existing
    assert existing[0] == 403
