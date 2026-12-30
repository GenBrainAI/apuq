"""apuq #96 follow-up (found by the raw-echo AST check, task-33bc563d): core.py grant's ``right must be one of
RIGHTS: {right!r}`` echoed a refused right raw, so POST /queues/<q>/grants with a 64-char token as the right got a 422
holding all of it. It now goes through names.shown(). Control: a short bad right is still named."""

from __future__ import annotations

import pytest

from apuq.errors import InvalidGoal
from conftest import OWNER, http_queue

BEARER = "Ab" * 32                          # 64 token characters
SEEN = BEARER[:48]


def test_core_grant_does_not_echo_a_bearer_right(q):
    with pytest.raises(InvalidGoal) as caught:
        q.grant(OWNER, "Q", "w-1", BEARER)
    assert SEEN not in str(caught.value)


def test_control_core_grant_still_names_a_short_right(q):
    with pytest.raises(InvalidGoal, match="'zz'"):
        q.grant(OWNER, "Q", "w-1", "zz")


def test_http_grant_does_not_echo_a_bearer_right(server):
    http_queue(server, "G1")
    with server.client(OWNER) as c:
        r = c.post("/queues/G1/grants", json={"principal": "w-1", "right": BEARER})
    assert r.status_code == 422 and SEEN not in r.text, r.status_code


def test_control_http_grant_still_names_a_short_right(server):
    http_queue(server, "G2")
    with server.client(OWNER) as c:
        r = c.post("/queues/G2/grants", json={"principal": "w-1", "right": "zz"})
    assert r.status_code == 422 and "zz" in r.text, r.text
