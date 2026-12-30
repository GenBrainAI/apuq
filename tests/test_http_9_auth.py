"""G006 acceptance 2 (spec Done 9 KN): identity only from the bearer token; refusals over HTTP."""

from __future__ import annotations

from conftest import OUTSIDER, OWNER, WORKER, http_goal, http_queue

GOAL = {"goal": "an outsider's outcome",
        "acceptance": [{"check": "it shows", "known_negative": True}]}


def test_http_known_negative_unauthorised_post_403_names_missing_grant(server):
    http_queue(server, "A1")
    with server.client(OWNER) as c:
        before = c.get("/queues/A1/goals").json()["goals"]
    with server.client(OUTSIDER) as c:
        r = c.post("/queues/A1/goals", json=GOAL)
    assert r.status_code == 403
    assert r.json()["detail"] == f"missing grant: write on A1 for {OUTSIDER}"
    assert r.json()["missing_grant"] == {"right": "write", "queue": "A1", "principal": OUTSIDER}
    with server.client(OWNER) as c:
        assert c.get("/queues/A1/goals").json()["goals"] == before
        # after the owner's grant the same POST lands todo
        assert c.post("/queues/A1/grants", json={"principal": OUTSIDER, "right": "write"}
                      ).status_code == 201
    with server.client(OUTSIDER) as c:
        r = c.post("/queues/A1/goals", json=GOAL)
    assert r.status_code == 201 and r.json()["state"] == "todo"


def test_http_known_negative_no_token_401(server):
    http_queue(server, "A2")
    with server.client() as c:
        r = c.post("/queues/A2/goals", json=GOAL)
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == "Bearer"
        assert c.get("/queues/A2/goals").status_code == 401
        assert c.post("/goals/A2:1/claim").status_code == 401
    with server.client(OWNER) as c:
        assert c.get("/queues/A2/goals").json()["goals"] == []


def test_http_unknown_or_malformed_token_401(server):
    http_queue(server, "A3")
    with server.client(token="not-a-known-token") as c:
        assert c.post("/queues/A3/goals", json=GOAL).status_code == 401
    import httpx

    owner_token = server.token[OWNER]
    for header in (f"Basic {owner_token}", owner_token, "Bearer", f"Token {owner_token}"):
        r = httpx.post(f"{server.url}/queues/A3/goals", json=GOAL,
                       headers={"Authorization": header})
        assert r.status_code == 401


def test_http_identity_is_the_tokens_not_a_claimed_one(server):
    """A caller cannot act as someone else by naming them in the body."""
    http_queue(server, "A4")
    with server.client(OUTSIDER) as c:
        assert c.get("/whoami").json() == {"identity": OUTSIDER}
        r = c.post("/queues/A4/goals", json={**GOAL, "owner": OWNER})
        assert r.status_code == 403
        r = c.post("/queues/A4/goals", json={**GOAL, "actor": OWNER})
        assert r.status_code == 422  # unknown fields are refused, not ignored


def test_http_role_refusal_403_names_role(server):
    http_queue(server, "A5")
    with server.client(WORKER) as c:
        r = c.post("/queues/A5/grants", json={"principal": WORKER, "right": "verify"})
    assert r.status_code == 403
    assert r.json()["role"] == "owner"
    assert r.json()["detail"] == f"refused: grant on A5 needs owner; {WORKER} is not owner"


def test_http_unknown_goal_or_queue_404(server):
    http_queue(server, "A6")
    with server.client(WORKER) as c:
        assert c.get("/goals/A6:99").status_code == 404
        assert c.post("/goals/A6:99/claim").status_code == 404
        assert c.post("/goals/nope/claim").status_code == 404
        assert c.post("/goals/A6:99/transition", json={"action": "pass"}).status_code == 404
        assert c.get("/queues/NOPE/goals").status_code == 403  # existence-blind (audit F2)
        assert c.get("/queues/NOPE/grants").status_code == 404


def test_http_bad_input_422(server):
    http_queue(server, "A7")
    with server.client(OWNER) as c:
        assert c.post("/queues/A7/goals", json={"goal": "no acceptance"}).status_code == 422
        r = c.post("/queues/A7/goals", json={**GOAL, "priority": 9})
        assert r.status_code == 422 and "priority" in r.json()["detail"]
        r = c.post("/queues/A7/goals", json={"goal": "x", "acceptance": [{"check": "no KN"}]})
        assert r.status_code == 422 and "known_negative" in r.json()["detail"]
        r = c.post("/queues/A7/goals", json={**GOAL, "guard": ["rm_rf(/)"]})
        assert r.status_code == 422
        assert c.post("/queues/A7/grants", json={"principal": "p", "right": "admin"}
                      ).status_code == 422
        assert c.post("/queues", json={"name": "bad name!"}).status_code == 422
        assert c.post("/queues/A7/goals", content=b"{not json",
                      headers={"content-type": "application/json"}).status_code == 422
    ref = http_goal(server, "A7").json()["ref"]
    with server.client(WORKER) as c:
        assert c.post(f"/goals/{ref}/claim").status_code == 200
        assert c.post(f"/goals/{ref}/transition", json={"action": "fly"}).status_code == 422
        assert c.post(f"/goals/{ref}/transition", json={"action": "evidence"}).status_code == 422
        assert c.post(f"/goals/{ref}/transition", json={"action": "block"}).status_code == 422
