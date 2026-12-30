"""task-7b86ae4e: refused caller values are not echoed in error bodies.

At the base, core.py's state filter, size, block kind and usage tokens messages put the caller value in with a bare
``!r``, and FastAPI's default 422 (no RequestValidationError handler) returned the whole request input, so a bearer
pasted into a wrong field came back in the response body (and in any proxy log of it). Each now goes through
names.shown(), and the 422 names the field and the rule without the input. A short bad value is still shown where the
rule allows it (the control rows), and the 422 still names the field.
"""

from __future__ import annotations

import pytest

from apuq import APUQ, SQLiteStore
from apuq.errors import APUQError
from conftest import OWNER, WORKER, acc, http_goal, http_queue

BEARER = "Ab" * 32                          # 64 token characters
SEEN = BEARER[:48]                          # any 48-run of it is the leak


def core_messages(value, tmp_path):
    q = APUQ(SQLiteStore(str(tmp_path / "apuq.db")))
    q.create_queue("Q", OWNER, domain="test", apu_type="w")
    g = q.add_goal(OWNER, "Q", "a visible outcome", acceptance=acc())
    q.claim(WORKER, g.ref)
    out = {}
    for label, call in {"state:32": lambda: q.goals("Q", value),
                        "size:276": lambda: q.add_goal(OWNER, "Q", "x", acceptance=acc(), size=value),
                        "kind:570": lambda: q.block(WORKER, g.ref, value),
                        "tokens:685": lambda: q.report_usage(WORKER, g.ref, value)}.items():
        with pytest.raises(APUQError) as caught:
            call()
        out[label] = str(caught.value)          # the HTTP "detail" and the MCP error_data "detail"
    return out


def test_core_messages_do_not_echo_a_bearer(tmp_path):
    for label, text in core_messages(BEARER, tmp_path).items():
        assert SEEN not in text, (label, text)


def test_control_core_messages_still_show_a_short_value(tmp_path):
    for label, text in core_messages("zz", tmp_path).items():
        assert "'zz'" in text, (label, text)


def _bodies(server, queue, value):
    http_queue(server, queue)
    ref = http_goal(server, queue).json()["ref"]
    out = {}
    with server.client(OWNER) as c:
        out["state"] = c.get(f"/queues/{queue}/goals", params={"state": value})
        out["size"] = c.post(f"/queues/{queue}/goals", json={"goal": "x", "acceptance": acc(), "size": value})
        out["malformed-json"] = c.post(f"/queues/{queue}/goals", content=b'{"goal": "' + value.encode() + b'", ',
                                       headers={"content-type": "application/json"})
        out["extra-field"] = c.post(f"/queues/{queue}/goals", json={"goal": "x", "acceptance": acc(), "sise": value})
    with server.client(WORKER) as c:
        assert c.post(f"/goals/{ref}/claim").status_code == 200
        out["kind"] = c.post(f"/goals/{ref}/transition", json={"action": "block", "kind": value})
        out["tokens"] = c.post(f"/goals/{ref}/transition", json={"action": "usage", "tokens": value})
    return out


def test_http_error_bodies_do_not_echo_a_bearer(server):
    for label, r in _bodies(server, "E1", BEARER).items():
        assert r.status_code == 422 and SEEN not in r.text, (label, r.status_code, r.text)


def test_control_http_names_the_field_and_a_short_value(server):
    bodies = _bodies(server, "E2", "zz")
    for label in ("state", "size", "kind"):
        assert bodies[label].status_code == 422 and "zz" in bodies[label].text, (label, bodies[label].text)
    for label, field in (("tokens", "tokens"), ("extra-field", "sise")):
        r = bodies[label]
        assert r.status_code == 422 and field in r.text, (label, r.text)
    assert bodies["malformed-json"].status_code == 422
