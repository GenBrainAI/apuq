"""task-30151850: add_goal and a commit's followups stored assignee and
verifier with no name rule, so a token-shaped (48+ run) verifier was accepted, stored, and served back by GET goal
and in RoleRefused. Both now go through names.identity_problem, the rule issue and grant already use: refused with
a 422 naming the field, nothing stored. Controls: a valid assignee/verifier still works, and a goal stored before the
rule with such a name still reads."""

from __future__ import annotations

import hashlib
import json
import secrets

import pytest

from apuq import core
from apuq.errors import InvalidGoal
from apuq.mcp_server import LocalTools
from conftest import OWNER, WORKER, acc, http_queue
from test_conversations import conversation, goal, publish
from protocol_fixtures import conversation_q

BEARER = "Ab" * 32                          # 64 token characters
SEEN = BEARER[:48]
FIELDS = ("assignee", "verifier")


@pytest.mark.parametrize("field", FIELDS)
def test_core_add_goal_refuses_a_token_shaped_role_and_stores_nothing(q, field):
    with pytest.raises(InvalidGoal, match=field) as caught:
        q.add_goal(OWNER, "Q", "x", acceptance=acc(), **{field: BEARER})
    assert SEEN not in str(caught.value)
    assert q.count("Q") == 0


@pytest.mark.parametrize("field", FIELDS)
def test_followup_refuses_a_token_shaped_role_and_stores_nothing(conversation_q, field):
    q = conversation_q
    conversation(q)
    g = q.claim(WORKER, goal(q).ref)
    with pytest.raises(InvalidGoal, match=field):
        publish(q, g, followups=[{"queue": "Q", "goal": "child", "acceptance": acc(), field: BEARER}])
    assert q.count("Q") == 1 and q.get_conversation(OWNER, "Q:c")["revision"] == 0


@pytest.mark.parametrize("field", FIELDS)
def test_http_refuses_a_token_shaped_role_and_stores_nothing(server, field):
    queue = "R" + field[0]
    http_queue(server, queue)
    with server.client(OWNER) as c:
        r = c.post(f"/queues/{queue}/goals", json={"goal": "x", "acceptance": acc(), field: BEARER})
        listed = c.get(f"/queues/{queue}/goals")
    assert r.status_code == 422 and field in r.text and SEEN not in r.text, (r.status_code, r.text[:200])
    assert listed.status_code == 200 and listed.json()["goals"] == [], listed.text[:200]


@pytest.fixture
def owner_tools(q, db, tmp_path):
    token = secrets.token_urlsafe(48)
    registry = tmp_path / "hashes.json"
    credential = tmp_path / "caller.token"
    registry.write_text(json.dumps({"version": 1, "identities": {OWNER: hashlib.sha256(token.encode()).hexdigest()}}))
    credential.write_text(token)
    credential.chmod(0o600)
    return LocalTools(db, str(registry), str(credential))


@pytest.mark.parametrize("field", FIELDS)
def test_mcp_refuses_a_token_shaped_role_and_stores_nothing(q, owner_tools, field):
    r = owner_tools.call("enqueue", {"queue": "Q", "goal": "x", "acceptance": acc(), field: BEARER})
    assert r.isError and r.structuredContent["status"] == 422, r.structuredContent
    assert SEEN not in json.dumps(r.structuredContent)
    assert q.count("Q") == 0


def test_control_valid_roles_are_still_accepted(q):
    g = q.add_goal(OWNER, "Q", "x", acceptance=acc(), assignee="w", verifier="v-1")
    assert (g.assignee, g.verifier) == ("w", "v-1")


def test_control_a_goal_stored_before_the_rule_still_reads(q, monkeypatch):
    monkeypatch.setattr(core, "identity_problem", lambda name: None)     # the store as the base wrote it
    ref = q.add_goal(OWNER, "Q", "x", acceptance=acc(), verifier=BEARER).ref
    monkeypatch.undo()
    assert q.get(ref).verifier == BEARER and q.count("Q") == 1


@pytest.mark.parametrize("field", FIELDS)
def test_core_add_goal_refuses_an_empty_role_and_stores_nothing(q, field):
    """secrev NIT on e97a848c: the rule ran on truthiness, so "" skipped it and was stored as the role."""
    with pytest.raises(InvalidGoal, match=field):
        q.add_goal(OWNER, "Q", "x", acceptance=acc(), **{field: ""})
    assert q.count("Q") == 0


@pytest.mark.parametrize("field", FIELDS)
def test_http_refuses_an_empty_role_and_stores_nothing(server, field):
    queue = "E" + field[0]
    http_queue(server, queue)
    with server.client(OWNER) as c:
        r = c.post(f"/queues/{queue}/goals", json={"goal": "x", "acceptance": acc(), field: ""})
        listed = c.get(f"/queues/{queue}/goals")
    assert r.status_code == 422 and field in r.text, (r.status_code, r.text[:200])
    assert listed.status_code == 200 and listed.json()["goals"] == [], listed.text[:200]
