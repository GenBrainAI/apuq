"""Logical scheduler delays must not turn correct queue work into a speed failure."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from apuq import APUQ
import test_8_2_one_claim as fixture


@pytest.mark.parametrize('phase', ['claim', 'verification', 'join-observation'])
def test_slow_steps_preserve_exactly_once_product_assertions(q, db, clock, phase):
    real_claim, real_pass = APUQ.claim_next, APUQ.pass_
    real_join = threading.Thread.join
    guard = threading.Lock()
    elapsed, steps = {}, []

    def advance():
        # Per-worker claim latency is independent of total observer time.
        key = threading.get_ident() if phase == 'claim' else 'observer'
        with guard:
            elapsed[key] = elapsed.get(key, 0.0) + 20.0
            steps.append(True)

    def now():
        key = threading.get_ident() if phase == 'claim' else 'observer'
        with guard:
            return elapsed.get(key, 0.0)

    def claim(service, *args, **kwargs):
        result = real_claim(service, *args, **kwargs)
        if phase == 'claim':
            advance()
        return result

    def verify(service, *args, **kwargs):
        result = real_pass(service, *args, **kwargs)
        if phase == 'verification':
            advance()
        return result

    def join(thread, *args, **kwargs):
        result = real_join(thread, *args, **kwargs)
        if phase == 'join-observation':
            advance()
        return result

    # Advance only the test's host-clock observation. Product leases retain the
    # fixture FakeClock; all SQLite operations and assertions still execute.
    with patch.object(fixture, 'time', SimpleNamespace(monotonic=now, sleep=time.sleep), create=True), \
            patch.object(APUQ, 'claim_next', claim), \
            patch.object(APUQ, 'pass_', verify), \
            patch.object(threading.Thread, 'join', join):
        fixture.test_8_2_ten_goals_three_workers_each_done_exactly_once(q, db, clock)
    exercised = bool(steps)
    assert exercised, 'the delayed product or observation step was not exercised'


def test_expired_observer_budget_cannot_substitute_for_completion(q, db, clock):
    import sys
    target = 'test_8_2_ten_goals_three_workers_each_done_exactly_once'
    real_event = threading.Event
    entered, release = real_event(), real_event()
    real_start, real_wait = threading.Thread.start, threading.Condition.wait_for
    real_claim = APUQ.claim_next
    expired, held = [], []

    class OldBudget(real_event):
        def wait(self, timeout=None):
            if timeout == 10:
                expired.append(True)
                return False  # virtual controller budget exhausted; work is still held
            return super().wait(timeout)

        def set(self):
            super().set()
            release.set()

    def event():
        return OldBudget() if sys._getframe(1).f_code.co_name == target else real_event()

    def claim(service, *args, **kwargs):
        entered.set()
        if not release.wait(30):
            raise AssertionError('slow-step release watchdog expired')
        return real_claim(service, *args, **kwargs)

    def start(thread, *args, **kwargs):
        result = real_start(thread, *args, **kwargs)
        if getattr(getattr(thread, '_target', None), '__name__', '') == 'worker' and not held:
            observed = entered.wait(30)
            assert observed, 'slow worker never reached the product boundary'
            held.append(True)
        return result

    def wait(condition, predicate, timeout=None):
        if sys._getframe(1).f_code.co_name == target:
            release.set()  # the evidence-based controller can now observe real completion
        return real_wait(condition, predicate, timeout)

    try:
        with patch.object(threading, 'Event', event), \
                patch.object(threading.Thread, 'start', start), \
                patch.object(threading.Condition, 'wait_for', wait), \
                patch.object(APUQ, 'claim_next', claim):
            fixture.test_8_2_ten_goals_three_workers_each_done_exactly_once(q, db, clock)
    finally:
        release.set()
    exercised = bool(held)
    assert exercised, 'no worker was held across the controller boundary'
    observed_completion = bool(not expired)
    assert observed_completion, 'an expired observer budget was used as completion'
