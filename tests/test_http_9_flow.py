"""G006: the close path over HTTP (design §8.3 separate close), grants and send."""

from __future__ import annotations

from conftest import OUTSIDER, OWNER, VERIFIER, WORKER, http_goal, http_queue


def test_http_happy_path_add_claim_testing_verifier_pass_done(server):
    http_queue(server, "F1")
    r = http_goal(server, "F1")
    assert r.status_code == 201
    g = r.json()
    assert (g["state"], g["ref"], g["owner"]) == ("todo", "F1:1", OWNER)
    with server.client(WORKER) as w:
        r = w.post(f"/goals/{g['ref']}/claim")
        assert r.status_code == 200
        assert (r.json()["state"], r.json()["worker"]) == ("in_progress", WORKER)
        assert w.post(f"/goals/{g['ref']}/transition", json={"action": "heartbeat"}
                      ).status_code == 200
        r = w.post(f"/goals/{g['ref']}/transition",
                   json={"action": "evidence", "evidence": {"sha": "abc123"}})
        assert r.status_code == 200
        assert (r.json()["state"], r.json()["evidence"]) == ("testing", {"sha": "abc123"})
    with server.client(VERIFIER) as v:
        r = v.post(f"/goals/{g['ref']}/transition", json={"action": "pass", "note": "ran it"})
        assert r.status_code == 200 and r.json()["state"] == "done"
        log = v.get(f"/goals/{g['ref']}/log").json()["log"]
    assert [(e["event"], e["actor"]) for e in log] == [
        ("created", OWNER), ("claim", WORKER), ("heartbeat", WORKER), ("evidence", WORKER),
        ("pass", VERIFIER)]


def test_http_known_negative_worker_own_pass_403(server):
    http_queue(server, "F2")
    ref = http_goal(server, "F2").json()["ref"]
    with server.client(WORKER) as w:
        w.post(f"/goals/{ref}/claim").raise_for_status()
        w.post(f"/goals/{ref}/transition",
               json={"action": "evidence", "evidence": {"sha": "abc"}}).raise_for_status()
        r = w.post(f"/goals/{ref}/transition", json={"action": "pass"})
        assert r.status_code == 403
        assert r.json()["role"] == "verifier"
        assert r.json()["detail"].startswith(f"refused: pass on {ref} needs verifier; {WORKER}")
        assert w.get(f"/goals/{ref}").json()["state"] == "testing"
    with server.client("w/2") as w2:  # another instance of the worker's APU
        assert w2.post(f"/goals/{ref}/transition", json={"action": "pass"}).status_code == 403
    with server.client(VERIFIER) as v:
        r = v.post(f"/goals/{ref}/transition", json={"action": "fail", "note": "KN not refused"})
        assert r.status_code == 200 and r.json()["state"] == "in_progress"


def test_http_state_refusal_409(server):
    http_queue(server, "F3")
    ref = http_goal(server, "F3").json()["ref"]
    with server.client(VERIFIER) as v:
        r = v.post(f"/goals/{ref}/transition", json={"action": "pass"})
    assert r.status_code == 409 and r.json()["error"] == "StateRefused"


def test_http_grants_post_and_get(server):
    http_queue(server, "F4")
    with server.client(OWNER) as c:
        assert c.post("/queues/F4/grants", json={"principal": OUTSIDER, "right": "propose"}
                      ).status_code == 201
        got = c.get("/queues/F4/grants").json()
    assert got["owner"] == OWNER
    assert got["grants"] == [{"principal": OUTSIDER, "right": "propose"},
                             {"principal": VERIFIER, "right": "verify"}]
    with server.client(OUTSIDER) as p:  # a non-owner sees only its own grants
        assert p.get("/queues/F4/grants").json()["grants"] == [
            {"principal": OUTSIDER, "right": "propose"}]
        r = p.post("/queues/F4/goals", json={"goal": "proposal", "acceptance": [
            {"check": "c", "known_negative": True}]})
        assert r.status_code == 201 and r.json()["state"] == "proposed"
        ref = r.json()["ref"]
        r = p.post(f"/goals/{ref}/transition", json={"action": "accept"})
        # A propose-only caller cannot inspect goals: refuse before loading either ref.
        assert r.status_code == 403 and r.json()["missing_grant"]["right"] == "view"
        missing = p.post("/goals/F4:999999/transition", json={"action": "accept"})
        assert (missing.status_code, missing.json()) == (r.status_code, r.json())
    with server.client(OWNER) as c:
        assert c.post(f"/goals/{ref}/transition", json={"action": "accept"}
                      ).json()["state"] == "todo"
        assert c.delete(f"/queues/F4/grants/{OUTSIDER}/propose").status_code == 200
    with server.client(OUTSIDER) as p:
        r = p.post("/queues/F4/goals", json={"goal": "again", "acceptance": [
            {"check": "c", "known_negative": True}]})
        assert r.status_code == 403
        assert r.json()["detail"] == f"missing grant: write on F4 for {OUTSIDER}"


def test_http_claim_next_and_send_across_queues(server):
    http_queue(server, "F5A")
    http_queue(server, "F5B")
    http_goal(server, "F5A", goal="sender").raise_for_status()
    with server.client(WORKER) as w:
        a = w.post("/queues/F5A/claim").json()["goal"]
        assert a["ref"] == "F5A:1" and a["worker"] == WORKER
        assert w.post("/queues/F5A/claim").json() == {"goal": None}
        r = w.post("/queues/F5B/goals", json={
            "goal": "sent", "send_from": a["ref"],
            "acceptance": [{"check": "c", "known_negative": True}]})
        assert r.status_code == 201
        assert (r.json()["origin"], r.json()["state"]) == ("F5A:1", "todo")
