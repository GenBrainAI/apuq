"""G006 acceptance 3 (spec Done 9 KN): two clients claim one goal over HTTP, one 200 and one 409."""

from __future__ import annotations

import threading

from conftest import http_goal, http_queue

ROUNDS = 25


def _claim_pair(server, ref):
    """Observe both completed requests; each producer owns its HTTP client."""
    watchdog = 120
    barrier = threading.Barrier(2, timeout=watchdog)
    completed = [threading.Event(), threading.Event()]
    out = [None, None]
    errors = []
    entered_work = [False, False]

    def claim(i):
        try:
            with server.client(f"w/{i + 1}") as client:
                barrier.wait()
                entered_work[i] = True
                out[i] = client.post(f"/goals/{ref}/claim")
        except Exception:
            errors.append(i)
            barrier.abort()
        finally:
            completed[i].set()

    threads = [threading.Thread(target=claim, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    try:
        for done in completed:
            finished = done.wait(watchdog)
            assert not errors and (finished or all(entered_work)), "HTTP race participant failed"
            assert finished, "HTTP race completion watchdog expired"
        for thread in threads:
            thread.join(watchdog)
            assert not thread.is_alive(), "HTTP race shutdown watchdog expired"
        assert not errors, "HTTP race participant failed"
        return out
    finally:
        barrier.abort()


def test_http_two_clients_claim_same_goal_one_200_one_409_25_rounds(server):
    reader = server.client("w/1")
    try:
        for r in range(ROUNDS):
            queue = f"RACE{r}"  # one queue per round, so WIP 3 never decides the race
            http_queue(server, queue)
            ref = http_goal(server, queue, goal=f"round {r}").json()["ref"]
            out = _claim_pair(server, ref)
            statuses = sorted(x.status_code for x in out)
            assert statuses == [200, 409], [(x.status_code, x.text) for x in out]
            winner = next(x for x in out if x.status_code == 200).json()
            loser = next(x for x in out if x.status_code == 409).json()
            assert loser["error"] in ("Conflict", "StateRefused"), loser
            goal = reader.get(f"/goals/{ref}").json()
            assert goal["state"] == "in_progress" and goal["worker"] == winner["worker"]
            log = reader.get(f"/goals/{ref}/log").json()["log"]
            assert [e["event"] for e in log].count("claim") == 1
    finally:
        reader.close()
