"""G026: distinguish an invalid list filter from a valid empty result."""

import pytest

from apuq import InvalidGoal
from apuq.model import STATES
from conftest import OWNER, VERIFIER, acc, http_goal, http_queue


def test_count_filters_every_state_and_refuses_invalid_values(q):
    q.grant(OWNER, "Q", "proposer", "propose")
    for state in STATES:
        actor = "proposer" if state in ("proposed", "declined") else OWNER
        goal = q.add_goal(actor, "Q", state, acceptance=acc())
        if state == "declined":
            q.decline(OWNER, goal.ref, "count fixture")
        elif state == "cancelled":
            q.cancel(OWNER, goal.ref, "count fixture")
        elif state in ("in_progress", "testing", "done", "blocked"):
            q.claim("w/1", goal.ref)
            if state == "blocked":
                q.block("w/1", goal.ref, "credential", "count fixture")
            elif state in ("testing", "done"):
                q.evidence("w/1", goal.ref, {"check": "count fixture"})
                if state == "done":
                    q.pass_(VERIFIER, goal.ref)
        assert q.get(goal.ref).state == state
    q.add_goal(OWNER, "Q", "second todo", acceptance=acc())
    q.create_queue("OTHER", OWNER)
    q.add_goal(OWNER, "OTHER", "different queue", acceptance=acc())
    assert q.count("Q") == len(STATES) + 1
    for state in STATES:
        assert q.count("Q", state) == (2 if state == "todo" else 1)
    assert q.count("OTHER", "done") == 0
    before, log_before = q.goals("Q"), q.log(queue="Q")
    for state in ("tood", "", "TODO"):
        with pytest.raises(InvalidGoal) as count_error:
            q.count("Q", state)
        with pytest.raises(InvalidGoal) as list_error:
            q.goals("Q", state)
        assert str(count_error.value) == str(list_error.value)
        assert f"invalid state filter: {state!r}" in str(count_error.value)
        assert ", ".join(STATES) in str(count_error.value)
        assert q.goals("Q") == before
        assert q.log(queue="Q") == log_before


def test_core_list_filters_and_invalid_values_leave_goals_and_log_unchanged(q):
    goal = q.add_goal(OWNER, "Q", "visible work", acceptance=acc())
    before = q.goals("Q")
    log_before = q.log(queue="Q")
    assert before == [goal]
    for state in STATES:
        assert q.goals("Q", state) == ([goal] if state == "todo" else [])
    for state in ("tood", "", "TODO"):
        with pytest.raises(InvalidGoal) as error:
            q.goals("Q", state)
        assert f"invalid state filter: {state!r}" in str(error.value)
        assert ", ".join(STATES) in str(error.value)
        assert q.goals("Q") == before
        assert q.log(queue="Q") == log_before


def test_http_list_state_filters_against_started_server(server):
    http_queue(server, "FILTER")
    created = http_goal(server, "FILTER")
    assert created.status_code == 201
    goal = created.json()
    with server.client(OWNER) as client:
        before = client.get("/queues/FILTER/goals").json()
        log_before = client.get(f"/goals/{goal['ref']}/log").json()
        assert before["goals"] == [goal]
        for state in STATES:
            response = client.get("/queues/FILTER/goals", params={"state": state})
            assert response.status_code == 200
            assert response.json()["goals"] == ([goal] if state == "todo" else [])
        for state in ("tood", "", "TODO"):
            response = client.get("/queues/FILTER/goals", params={"state": state})
            assert response.status_code == 422, response.text
            assert response.json()["error"] == "InvalidGoal"
            assert f"invalid state filter: {state!r}" in response.json()["detail"]
            assert ", ".join(STATES) in response.json()["detail"]
            assert client.get("/queues/FILTER/goals").json() == before
            assert client.get(f"/goals/{goal['ref']}/log").json() == log_before
        # A missing queue answers like a queue without the grant (audit F2), before the filter is read.
        for params in ({}, {"state": "todo"}, {"state": "tood"}):
            response = client.get("/queues/MISSING/goals", params=params)
            assert response.status_code == 403
            assert response.json()["missing_grant"] == {"right": "view", "queue": "MISSING", "principal": OWNER}
