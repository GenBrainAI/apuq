"""guards.REF follow-up to apuq #94 (task-8d875f30).

At ae6e53dc, guards.REF was ^...$ used with .match, and `$` also matches before a final newline, so
REF.match("q:1\\n") accepted a ref with a trailing newline: the same hole #94 closed for queue names. parse() does
not reach it today (CALL's `.` stops at a newline inside the parentheses), so this closes a latent hole: REF itself
must refuse the newline, and goal_done() must still accept a valid queue:id.
"""

from __future__ import annotations

import pytest

from apuq import guards
from apuq.errors import InvalidGuard

NEWLINE_REFS = ["q:1\n", "q:1\n\n", "a.b:42\n"]
VALID_REFS = ["q:1", "a.b:42", "Q-z_0:9"]


@pytest.mark.parametrize("ref", NEWLINE_REFS)
def test_ref_refuses_a_trailing_newline(ref):
    assert guards.REF.match(ref) is None, ref  # the call site uses .match: it must not accept the newline
    assert guards.REF.fullmatch(ref) is None, ref


@pytest.mark.parametrize("ref", VALID_REFS)
def test_control_a_valid_ref_still_matches_and_parses(ref):
    m = guards.REF.match(ref)
    assert m is not None and m.group(1) == ref.rsplit(":", 1)[1], ref
    assert guards.parse(f"goal_done({ref})").args == (ref,)


@pytest.mark.parametrize("ref", NEWLINE_REFS)
def test_goal_done_with_a_newline_ref_is_refused_end_to_end(ref):
    with pytest.raises(InvalidGuard):  # refused before the fix too (by CALL): known-negative, passes at red
        guards.parse(f"goal_done({ref})")
