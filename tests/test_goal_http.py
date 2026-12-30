"""G014 standalone HTTP contract (CEO inbox 5612), tests only.

Run: python -m pytest -q tests/test_goal_http.py
Uses only APUQ's loopback server and importer, never the coordination repo.
The blocked-file import regression is deliberately failing-first at 908b654:
import must preserve a hold instead of silently making the goal claimable.
A green local rehearsal does not lift G014's maintainer HOLD or certify deployment.
"""
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from conftest import AGENT_CEO, PEER_CEO, MAINTAINER, OUTSIDER, acc
from quiet_env import QuietEnv, quiet, quiet_start


@pytest.fixture
def queue(server):
    name = "G014" + uuid.uuid4().hex[:12]
    with server.client(MAINTAINER) as c:
        assert c.post("/queues", json={"name": name}).status_code == 201
        for who in (AGENT_CEO, PEER_CEO):
            assert c.post(f"/queues/{name}/grants", json={"principal": who, "right": "write"}).status_code == 201
    return name


def read(server, ref):
    with server.client(MAINTAINER) as c:
        goal = c.get(f"/goals/{ref}")
        log = c.get(f"/goals/{ref}/log")
        assert goal.status_code == log.status_code == 200
        return goal.json(), log.json()["log"]


def create(client, queue, worker=AGENT_CEO, verifier=PEER_CEO):
    r = client.post(f"/queues/{queue}/goals", json={
        "goal": "A visible G014 outcome", "assignee": worker,
        "verifier": verifier, "acceptance": acc()})
    assert r.status_code == 201
    return r.json()["ref"]


@pytest.mark.parametrize("worker,verifier", [(AGENT_CEO, PEER_CEO), (PEER_CEO, AGENT_CEO)])
def test_create_read_log_and_peer_transition(server, queue, worker, verifier):
    with server.client(worker) as w, server.client(verifier) as v:
        ref = create(w, queue, worker, verifier)
        assert read(server, ref)[0]["state"] == "todo"
        assert w.post(f"/goals/{ref}/claim").status_code == 200
        assert w.post(f"/goals/{ref}/transition", json={"action": "heartbeat"}).status_code == 200
        assert w.post(f"/goals/{ref}/transition", json={
            "action": "evidence", "evidence": {"sha": "test-evidence"}}).status_code == 200
        before = read(server, ref)
        assert before[0]["state"] == "testing"
        assert w.post(f"/goals/{ref}/transition", json={"action": "pass"}).status_code == 403
        assert read(server, ref) == before  # worker cannot certify itself
        assert v.post(f"/goals/{ref}/transition", json={"action": "pass", "note": "checked"}).status_code == 200
    goal, log = read(server, ref)
    assert goal["state"] == "done" and goal["evidence"] == {"sha": "test-evidence"}
    assert [(e["event"], e["actor"]) for e in log] == [
        ("created", worker), ("claim", worker), ("heartbeat", worker),
        ("evidence", worker), ("pass", verifier)]


def test_outsider_refusals_preserve_goal_and_success_log(server, queue):
    with server.client(MAINTAINER) as owner, server.client(OUTSIDER) as outsider:
        ref = create(owner, queue)
        before = read(server, ref)
        requests = [
            ("POST", f"/queues/{queue}/goals", {"goal": "forbidden", "acceptance": acc()}),
            ("GET", f"/goals/{ref}", None),
            ("GET", f"/goals/{ref}/log", None),
            ("POST", f"/goals/{ref}/claim", None),
            ("POST", f"/goals/{ref}/transition", {"action": "evidence", "evidence": "forbidden"}),
        ]
        for method, path, body in requests:
            r = outsider.request(method, path, **({"json": body} if body is not None else {}))
            assert r.status_code == 403 and "missing grant" in r.json()["detail"]
            assert read(server, ref) == before
        listing = owner.get(f"/queues/{queue}/goals")
        assert listing.status_code == 200
        assert [g["ref"] for g in listing.json()["goals"]] == [ref]
        rows = owner.get(f"/queues/{queue}/refusals")
        assert rows.status_code == 200
        refusals = rows.json()["refusals"]
        # G032 audits refused mutations; read refusals need not create rows.
        assert len(refusals) == 3
        assert all(row["identity"] == OUTSIDER and row["code"] == 403 for row in refusals)
        assert {row["op"] for row in refusals} >= {"enqueue", "claim", "close"}
        assert all(token not in rows.text for token in server.token.values())


@pytest.mark.parametrize("source_state", ["blocked", "todo"])
def test_import_preserves_blocked_goal_and_rejects_claim(server, queue, tmp_path, source_state):
    source = tmp_path / "goals"
    source.mkdir()
    (source / f"G014-held.{source_state}.md").write_text(
        f"Goal: Preserve the maintainer hold\nOwner: {MAINTAINER}\nAssignee: {AGENT_CEO}\n"
        f"Verifier: {PEER_CEO}\nSize: S\nPriority: 2\nGuard: none\n\n"
        "## Brief\nWaiting for the maintainer credential. Do not run.\n\n"
        "## Acceptance\n1. The hold remains.\n2. Known-negative: claiming is refused.\n\n"
        "## Log\n- Maintainer held this goal for a credential.\n")
    env = QuietEnv({k: v for k, v in os.environ.items() if not k.startswith("APUQ_")})
    env["APUQ_TOKEN"] = server.token[AGENT_CEO]
    importer = Path(__file__).resolve().parents[1] / "scripts" / "import_goals.py"
    with quiet_start():
        result = quiet(subprocess.run([
            sys.executable, str(importer), str(source), "--source-repo", "example-org/planning",
            "--url", server.url, "--queue", queue, "--apply"],
            env=env, capture_output=True, text=True, timeout=120))
    output = result.stdout + result.stderr
    assert all(token not in output for token in server.token.values())
    response_matches = result.returncode == 0
    assert response_matches, 'unexpected command or HTTP response'
    with server.client(MAINTAINER) as owner, server.client(AGENT_CEO) as worker:
        listing = owner.get(f"/queues/{queue}/goals")
        assert listing.status_code == 200
        goals = listing.json()["goals"]
        assert len(goals) == 1
        ref = goals[0]["ref"]
        before = read(server, ref)
        claim = worker.post(f"/goals/{ref}/claim")
        # Both outcomes are observed before asserting, so a failing run reports
        # whether import merely lost the label or actually allowed execution.
        expected_status = 409 if source_state == "blocked" else 200
        assert (before[0]["state"], claim.status_code) == (source_state, expected_status), (
            f"imported state={before[0]['state']}, claim HTTP={claim.status_code}")
        if source_state == "todo":
            # Positive control: importing a ready file must leave runnable work.
            claimed, log = read(server, ref)
            assert claimed["state"] == "in_progress"
            assert log[-1]["event"] == "claim" and log[-1]["actor"] == AGENT_CEO
            released = worker.post(f"/goals/{ref}/transition", json={"action": "release"})
            assert released.status_code == 200
            before = read(server, ref)
            assert before[0]["state"] == "todo"
        assert read(server, ref) == before
        refusals = owner.get(f"/queues/{queue}/refusals")
        assert refusals.status_code == 200
        assert any(row["op"] == "claim" and row["code"] == 409
                   for row in refusals.json()["refusals"]) == (source_state == "blocked")

        with quiet_start():
            rerun = quiet(subprocess.run([
                sys.executable, str(importer), str(source), "--source-repo", "example-org/planning",
                "--url", server.url, "--queue", queue, "--apply"],
                env=env, capture_output=True, text=True, timeout=120))
        response_matches = rerun.returncode == 0
        assert response_matches, 'unexpected command or HTTP response'
        assert read(server, ref) == before
        assert len(owner.get(f"/queues/{queue}/goals").json()["goals"]) == 1
