"""task-ab8647cd: the remaining caller-value echoes go through names.shown() (CSO #94 r2 and #95 NITs).

At bf9d3f24 a 64-character token-shaped value (a pasted bearer) came back verbatim in: MissingGrant and RoleRefused
(errors.py, e.g. the 403 of GET /goals/<bearer>:1), core ref_queue / parse_ref / queue() / create_queue's Conflict,
and the guards.parse messages. Each now shows the value only when it holds no 48+ token run, cut to 128 characters;
a short ordinary value is still shown exactly as before.
"""

from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore, core, guards
from apuq.errors import APUQError, InvalidGuard, MissingGrant, RoleRefused
from apuq.http import create_app

BEARER = "Ab" * 32                          # 64 token characters
OWNER, OTOKEN = "owner-q", "o" * 48


def messages(value, q):
    out = {"MissingGrant": str(MissingGrant("view", value, value)),
           "RoleRefused": str(RoleRefused("pass", f"{value}:1", "verifier", value))}
    for label, call in {"ref_queue": lambda: core.ref_queue(value + "\n"),
                        "parse_ref": lambda: core.parse_ref(value + ":x"),
                        "queue": lambda: q.queue(value),
                        "create_queue": lambda: (q.create_queue(value, OWNER), q.create_queue(value, OWNER)),
                        "guard:77": lambda: guards.parse(value),
                        "guard:83": lambda: guards.parse(f"after({value}, x)"),
                        "guard:87": lambda: guards.parse(f"goal_done({value})")}.items():
        with pytest.raises(APUQError) as caught:
            call()
        out[label] = str(caught.value)
    return out


def test_a_bearer_is_not_echoed_in_any_listed_message(tmp_path):
    q = APUQ(SQLiteStore(str(tmp_path / "apuq.db")))
    for label, text in messages(BEARER, q).items():
        assert BEARER[:48] not in text, (label, text)


def test_control_a_short_ordinary_value_is_still_shown(tmp_path):
    q = APUQ(SQLiteStore(str(tmp_path / "apuq.db")))
    for label, text in messages("zz", q).items():
        assert "zz" in text, (label, text)
    assert str(MissingGrant("view", "pq", "w")) == "missing grant: view on pq for w"   # format unchanged


def test_a_non_string_guard_is_named_by_type_only():
    with pytest.raises(InvalidGuard) as caught:
        guards.parse(["x" * 60])
    assert "x" * 48 not in str(caught.value)


def test_get_goal_by_a_bearer_ref_answers_without_echo(tmp_path):
    c = TestClient(create_app(str(tmp_path / "apuq.db"), {hashlib.sha256(OTOKEN.encode()).hexdigest(): OWNER}),
                   raise_server_exceptions=False)
    c.headers["Authorization"] = f"Bearer {OTOKEN}"
    r = c.get(f"/goals/{BEARER}:1")
    assert r.status_code in (403, 404) and BEARER[:48] not in r.text, (r.status_code, r.text)
    control = c.get("/goals/zz:1")
    assert control.status_code == r.status_code and "zz" in control.text, control.text   # KN: same answer, shown
