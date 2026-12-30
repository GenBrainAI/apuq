"""G088 over real processes: served HTTP+MCP, two issued worker credentials, restart, HTTP == MCP read-back.

Synthetic owner-issued credentials on a loopback server; no model and no hosted access.
"""
import asyncio

import httpx
import pytest

pytest.importorskip("mcp")
from conftest import acc
from test_mcp_served import body, mcp_run, served


def call(url, token, name, arguments):
    async def scenario(session):
        return await session.call_tool(name, arguments)
    result = asyncio.run(mcp_run(url, token, scenario))
    assert not result.isError, result.structuredContent
    return body(result)


def complete_served_cycle(tmp_path, fault=False):
    with served(tmp_path / "s", fault=fault) as (url, owner, _):
        with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + owner}) as o:
            assert o.post("/queues", json={"name": "A", "protocol": "conversation"}).status_code == 201
            tokens = []
            for identity in ("core-1", "core-2"):
                r = o.post("/queues/A/credentials", json={"identity": identity, "rights": ["write"]})
                assert r.status_code == 201
                tokens.append(r.json()["token"])
            assert o.post("/queues/A/conversations", json={"id": "c", "objective": "served objective",
                          "context": {"doc": "served-context"}}).status_code == 201
            assert o.post("/queues/A/goals", json={"goal": "first", "acceptance": acc(),
                          "conversation": "A:c", "context_refs": ["doc"]}).status_code == 201
        one, two = tokens
        first = call(url, one, "claim", {"queue": "A"})
        assert first["goal"]["worker"] == "core-1" and first["input"]["context"] == {"doc": "served-context"}
        commit = {"ref": first["goal"]["ref"], "commit_id": "served-1",
                  "claim_generation": first["goal"]["claim_generation"], "expected_revision": 0,
                  "response": "served-response", "followups": [{"queue": "A", "goal": "second", "acceptance": acc()}]}
        receipt = call(url, one, "commit", commit)["receipt"]
        assert call(url, one, "commit", commit)["receipt"] == receipt  # lost ack, identical retry
        second = call(url, two, "claim", {"queue": "A"})
        assert second["goal"]["worker"] == "core-2"
        assert second["input"]["messages"][-1]["content"] == "served-response"
        assert second["goal"]["origin"] == first["goal"]["ref"]
        second_commit = {"ref": second["goal"]["ref"], "commit_id": "served-2",
                         "claim_generation": second["goal"]["claim_generation"],
                         "expected_revision": second["input"]["revision"],
                         "response": "served-final-response"}
        second_receipt = call(url, two, "commit", second_commit)["receipt"]
    # Restart: a new server process on the same store; issued credentials persist there.
    with served(tmp_path / "s") as (url, owner, _):
        mcp_history = call(url, two, "conversation", {"queue": "A", "id": "c"})["conversation"]
        mcp_receipt = call(url, two, "receipt", {"ref": first["goal"]["ref"], "commit_id": "served-1"})["receipt"]
        second_mcp_receipt = call(url, two, "receipt", {"ref": second["goal"]["ref"],
                                                       "commit_id": "served-2"})["receipt"]
        with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + two}) as w:
            http_history = w.get("/queues/A/conversations/c").json()
            http_receipt = w.get(f"/goals/{first['goal']['ref']}/commits/served-1").json()
            second_http_receipt = w.get(f"/goals/{second['goal']['ref']}/commits/served-2").json()
            goals = w.get("/queues/A/goals").json()["goals"]
        assert mcp_history == http_history and mcp_receipt == http_receipt == receipt
        assert second_mcp_receipt == second_http_receipt == second_receipt
        assert mcp_history["revision"] == 2 and len(mcp_history["commits"]) == 2
        assert [r["response"] for r in mcp_history["revisions"][1:]] == [
            "served-response", "served-final-response"]
        assert len(goals) == 2  # replay published the child once
        by_ref = {g["ref"]: g for g in goals}
        assert by_ref[second["goal"]["ref"]]["origin"] == first["goal"]["ref"]
        assert all(g["state"] == "testing" for g in goals)


def test_served_continuation_restart_and_http_mcp_readback_match(tmp_path):
    complete_served_cycle(tmp_path)


def test_refused_second_worker_commit_fails_served_acceptance(tmp_path):
    # Same acceptance path, real server fault: claiming the child is insufficient.
    with pytest.raises(AssertionError, match="worker-2 commit disabled"):
        complete_served_cycle(tmp_path, fault="worker-2-commit")
 # Discovery also checks the real refusal store for two worker identities.
import asyncio
import sqlite3

import pytest

pytest.importorskip('mcp')
from test_mcp_served import served, setup, issue, mcp_run, body


@pytest.mark.parametrize('identity', ['worker-alpha', 'worker-beta'])
def test_work_cycle_catalog_after_authorized_read_and_cross_queue_refusal(tmp_path, identity):
    with served(tmp_path / 'data') as (url, owner, data), setup(url, owner) as admin:
        credential = issue(admin, identity)

        async def scenario(session):
            allowed = await session.call_tool('list', {'queue': 'A'})
            assert not allowed.isError
            assert len(body(allowed)['goals']) == 1
            denied = await session.call_tool('list', {'queue': 'B'})
            assert denied.isError and body(denied)['status'] == 403
            names = {tool.name for tool in (await session.list_tools()).tools}
            return names

        names = asyncio.run(mcp_run(url, credential['token'], scenario))
        with sqlite3.connect(data / 'queue.db') as connection:
            assert connection.execute(
                'SELECT identity, queue, op, code, reason FROM refusals'
            ).fetchall() == [(identity, 'B', 'mcp.list', 403, 'missing_grant')]
        required = {'input', 'heartbeat', 'release', 'conversation', 'commit', 'receipt'}
        assert required <= names, f'missing work-cycle tools: {sorted(required - names)}'

def compacted_served_cycle(tmp_path, marker, fault=False):
    with served(tmp_path / "s", fault=fault) as (url, owner, _):
        with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + owner}) as admin:
            assert admin.post("/queues", json={"name": "A", "protocol": "conversation"}).status_code == 201
            issued = admin.post("/queues/A/credentials", json={"identity": "compactor", "rights": ["write"]})
            assert issued.status_code == 201
            token = issued.json()["token"]
            assert admin.post("/queues/A/conversations", json={"id": "compact", "objective": "finish",
                              "required_markers": [marker]}).status_code == 201
            assert admin.post("/queues/A/goals", json={"goal": "compact", "acceptance": acc(),
                              "conversation": "A:compact"}).status_code == 201
        claimed = call(url, token, "claim", {"queue": "A"})
        receipt = call(url, token, "commit", {
            "ref": claimed["goal"]["ref"], "commit_id": "compact-1",
            "claim_generation": claimed["goal"]["claim_generation"], "expected_revision": 0,
            "response": "long response " * 100,
            "compaction": {"requested_by_model": True, "summary": marker + " retained"}})["receipt"]
    with served(tmp_path / "s") as (url, _, _):
        history = call(url, token, "conversation", {"queue": "A", "id": "compact"})["conversation"]
        with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + token}) as worker:
            response = worker.get("/queues/A/conversations/compact")
            assert response.status_code == 200
            assert response.json() == history
        assert history["revision"] == 1
        assert history["revisions"][1]["summary"] == marker + " retained"
        request_matches = call(url, token, "receipt", {"ref": claimed["goal"]["ref"],
                                          "commit_id": "compact-1"})["receipt"] == receipt
        assert request_matches, 'authenticated request contract failed'


@pytest.mark.parametrize("marker", ["persist-alpha", "persist-beta"])
def test_compacted_revision_survives_served_restart(tmp_path, marker):
    compacted_served_cycle(tmp_path, marker)


def test_dropped_compaction_fails_restart_acceptance(tmp_path):
    with pytest.raises(AssertionError):
        compacted_served_cycle(tmp_path, "persist-control", fault="drop-compaction")
