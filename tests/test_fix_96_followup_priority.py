"""apuq #96 r2: core.py add_goal's ``priority must be an integer 1-5`` showed a
non-str priority raw (``{... else priority!r}``), and a commit follow-up's priority reaches add_goal untyped
(conversations.py passes the follow-up's fields on; HTTP and MCP type follow-ups as list[dict[str, Any]]). So a POST
/goals/<ref>/commit, or the MCP commit tool, with a follow-up priority [<64-char token>] got a 422 holding all of it.
It now goes through names.shown(), which names a non-str by its type. report_usage's tokens had the same form.
Control: a str priority is still shown, and an out-of-range int is still refused."""

from __future__ import annotations

import hashlib
import json
import secrets

import pytest

from apuq.errors import APUQError
from apuq.mcp_server import LocalTools
from conftest import OWNER, WORKER, acc, http_queue
from protocol_fixtures import conversation_q as q

BEARER = "Ab" * 32                          # 64 token characters
SEEN = BEARER[:48]


def _claimed(q):
    q.create_conversation(OWNER, "Q", id="c", objective="o", instructions="i")
    g = q.add_goal(OWNER, "Q", "t", acceptance=acc(), conversation="Q:c")
    return q.claim(WORKER, g.ref)


def _commit(q, g, priority):
    return q.commit_execution(g.worker, g.ref, commit_id="c1", claim_generation=g.claim_generation,
                              expected_revision=0, response="r",
                              followups=[{"queue": "Q", "goal": "child", "acceptance": acc(), "priority": priority}])


@pytest.mark.parametrize("priority", [[BEARER], {BEARER: 1}, (BEARER,)], ids=["list", "dict", "tuple"])
def test_core_commit_followup_priority_does_not_echo_a_bearer(q, priority):
    g = _claimed(q)
    with pytest.raises(APUQError) as caught:
        _commit(q, g, priority)
    assert "priority must be an integer 1-5" in str(caught.value) and SEEN not in str(caught.value)


@pytest.mark.parametrize("priority,named", [("zz", "zz"), (9, "")])
def test_control_core_commit_followup_priority_still_refused_and_named(q, priority, named):
    g = _claimed(q)
    with pytest.raises(APUQError, match="priority must be an integer 1-5: .*" + named):
        _commit(q, g, priority)


def test_http_commit_followup_priority_does_not_echo_a_bearer(server):
    http_queue(server, "HP", protocol="conversation")
    with server.client(OWNER) as c:
        c.post("/queues/HP/conversations", json={"id": "c", "objective": "o"}).raise_for_status()
        ref = c.post("/queues/HP/goals", json={"goal": "g", "acceptance": acc(), "conversation": "HP:c"}).json()["ref"]
        c.post("/queues/HP/grants", json={"principal": OWNER, "right": "run"})
        gen = c.post(f"/goals/{ref}/claim").json()["claim_generation"]
        body = {"commit_id": "one", "claim_generation": gen, "expected_revision": 0, "response": "r",
                "followups": [{"queue": "HP", "goal": "child", "acceptance": acc(), "priority": [BEARER]}]}
        r = c.post(f"/goals/{ref}/commit", json=body)
        assert r.status_code == 422 and "priority must be an integer 1-5" in r.text, r.status_code
        assert SEEN not in r.text
        r = c.post(f"/goals/{ref}/transition", json={"action": "usage", "tokens": [BEARER], "claim_generation": gen})
        assert r.status_code == 422 and SEEN not in r.text, r.status_code


def test_mcp_commit_followup_priority_does_not_echo_a_bearer(db, tmp_path):
    # LocalTools runs on the real clock, so the goal is claimed through a real-clock APUQ on the same store.
    from apuq import APUQ, SQLiteStore
    q = APUQ(SQLiteStore(db))
    q.create_queue("Q", OWNER, domain="t", apu_type="w", protocol="conversation")
    token = secrets.token_urlsafe(48)
    reg, cred = tmp_path / "h.json", tmp_path / "c.token"
    reg.write_text(json.dumps({"version": 1, "identities": {WORKER: hashlib.sha256(token.encode()).hexdigest()}}))
    cred.write_text(token)
    cred.chmod(0o600)
    g = _claimed(q)
    r = LocalTools(db, str(reg), str(cred)).call("commit", {
        "ref": g.ref, "commit_id": "m1", "claim_generation": g.claim_generation, "expected_revision": 0,
        "response": "r", "followups": [{"queue": "Q", "goal": "child", "acceptance": acc(), "priority": [BEARER]}]})
    seen = json.dumps(r.structuredContent) + "".join(getattr(c, "text", "") for c in r.content)
    assert "priority must be an integer 1-5" in seen and SEEN not in seen, seen[:120]


def test_core_report_usage_does_not_echo_a_bearer_in_a_list(q):
    q.create_queue("plain", OWNER, apu_type="w")
    g = q.claim(WORKER, q.add_goal(OWNER, "plain", "t", acceptance=acc()).ref)
    with pytest.raises(APUQError) as caught:
        q.report_usage(WORKER, g.ref, [BEARER])
    assert "tokens must be a non-negative integer" in str(caught.value) and SEEN not in str(caught.value)
