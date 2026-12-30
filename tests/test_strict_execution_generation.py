"""Strict mode (--require-claim-generation) must accept a conversation execution that presents
its current claim generation. Before the fix, _execution_lease dropped the generation when it
checked the worker, so every conversation execution was refused with 422
"claim_generation is required for execution"."""

import pytest

from apuq import APUQ, SQLiteStore
from apuq.errors import InvalidGoal, StaleClaim
from conftest import OWNER, VERIFIER, WORKER, acc


@pytest.fixture
def strict(db, clock) -> APUQ:
    s = APUQ(SQLiteStore(db), clock=clock, require_claim_generation=True)
    s.create_queue("Q", OWNER, domain="test", apu_type="w", protocol="conversation")
    s.grant(OWNER, "Q", VERIFIER, "verify")
    return s


def conversation_goal(q: APUQ) -> str:
    q.create_conversation(OWNER, "Q", id="c", objective="objective", instructions="instructions")
    return q.add_goal(OWNER, "Q", "task", acceptance=acc(), conversation="Q:c").ref


def test_strict_mode_accepts_the_current_generation_for_execution_input(strict):
    ref = conversation_goal(strict)
    g = strict.claim(WORKER, ref)
    payload = strict.execution_input(WORKER, ref, g.claim_generation)
    assert payload["claim_generation"] == g.claim_generation


def test_strict_mode_accepts_the_current_generation_for_a_conversation_heartbeat(strict):
    ref = conversation_goal(strict)
    g = strict.claim(WORKER, ref)
    assert strict.heartbeat(WORKER, ref, claim_generation=g.claim_generation).state == "in_progress"


def test_known_negative_a_stale_generation_is_still_refused_with_the_current_one_reported(strict):
    ref = conversation_goal(strict)
    g = strict.claim(WORKER, ref)
    with pytest.raises(StaleClaim) as e:
        strict.execution_input(WORKER, ref, g.claim_generation + 1)
    assert e.value.current == g.claim_generation


def test_known_negative_an_omitted_generation_on_a_conversation_goal_is_still_refused(strict):
    ref = conversation_goal(strict)
    strict.claim(WORKER, ref)
    with pytest.raises((InvalidGoal, StaleClaim)):
        strict.heartbeat(WORKER, ref)
