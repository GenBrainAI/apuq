"""apuq #94 follow-up NITs (task-8d875f30; CSO board 98c4ba8b NIT 1-3, security-check #94 NIT-1/NIT-2).

NIT 1 (CSO): a refused name was echoed whole in the 422 / stderr message, so a pasted bearer came back verbatim and
a 200 KB name gave a 200 KB 422. The value is now shown only when it holds no 48+ token run, cut to 128 characters.
NIT 2 (CSO) = secrev NIT-1: validate_token_hashes checked bootstrap identities only for being non-empty. It now warns
(never refuses: a legacy file must still start) when one breaks the identity rule, without naming it.
NIT 3 (CSO): a grant stored before the rule to "a\\n" cannot be removed over HTTP; the README names APUQ.revoke.
secrev NIT-2: ref_queue / parse_ref keep their own lenient queue syntax on purpose: a ref must still reach a queue
stored before the rule (for example 129 characters), and the store plus the grant check decide; the KN test pins it.
"""

from __future__ import annotations

import hashlib
import io
import sys
import warnings
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.cli import main
from apuq.http import create_app, validate_token_hashes
from apuq.model import WIP, Queue

OWNER, OTOKEN = "owner-q", "o" * 48
README = Path(__file__).resolve().parents[1] / "README.md"
BEARER = "Tk" * 30                      # a pasted bearer: a 60-run of token characters
HUGE = "é" * 200_000                 # a 200 KB name


@pytest.fixture
def c(tmp_path):
    client = TestClient(create_app(str(tmp_path / "apuq.db"), {hashlib.sha256(OTOKEN.encode()).hexdigest(): OWNER}),
                        raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {OTOKEN}"
    assert client.post("/queues", json={"name": "pq"}).status_code == 201
    return client


def refusals(c, value):
    return {
        "issue": c.post("/queues/pq/credentials", json={"identity": value, "rights": ["view"]}),
        "grant": c.post("/queues/pq/grants", json={"principal": value, "right": "view"}),
        "queue": c.post("/queues", json={"name": value}),
    }


@pytest.mark.parametrize("value", [BEARER + "\n", "a b " + BEARER, BEARER + "/../x"])
def test_a_refused_name_holding_a_bearer_is_not_echoed(c, value):
    for route, r in refusals(c, value).items():
        assert r.status_code == 422, (route, r.status_code)
        assert BEARER[:48] not in r.text, route


def test_a_200kb_refused_name_gives_a_small_422(c):
    for route, r in refusals(c, HUGE).items():
        assert r.status_code == 422, (route, r.status_code)
        assert len(r.content) < 2000, (route, len(r.content))


def test_control_a_short_refused_name_is_still_shown(c):
    for route, r in refusals(c, "a b").items():
        assert r.status_code == 422 and "'a b'" in r.json()["detail"], (route, r.text)


def test_hash_token_does_not_echo_a_bearer_identity():
    err = io.StringIO()
    stdin, sys.stdin = sys.stdin, io.StringIO("t" * 48 + "\n")
    try:
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            rc = main(["hash-token", "--identity", BEARER + "\n"])
    finally:
        sys.stdin = stdin
    assert rc != 0 and "identity must be" in err.getvalue(), err.getvalue()
    assert BEARER[:48] not in err.getvalue()


def test_bootstrap_identities_breaking_the_rule_warn_and_still_load():
    tokens = {hashlib.sha256(b"x" * 48).hexdigest(): "a\n", hashlib.sha256(b"y" * 48).hexdigest(): BEARER}
    with pytest.warns(UserWarning, match="2 bootstrap identities") as caught:
        assert validate_token_hashes(tokens) == tokens   # warned, not refused: a legacy file still starts
    text = " ".join(str(w.message) for w in caught)
    assert BEARER not in text and "a\n" not in text, text


def test_control_valid_bootstrap_identities_do_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        validate_token_hashes({hashlib.sha256(b"x" * 48).hexdigest(): "owner-q"})


def test_a_grant_stored_before_the_rule_is_revoked_by_the_core_call_the_readme_names(tmp_path):
    q = APUQ(SQLiteStore(str(tmp_path / "apuq.db")))
    q.create_queue("pq", OWNER)
    q.store.add_grant("pq", "a\n", "view", q._event("pq", None, OWNER, "grant", principal="a\n", right="view"))
    assert ("a\n", "view") in set(q.store.grants("pq"))   # KN: passes at red
    q.revoke(OWNER, "pq", "a\n", "view")
    assert ("a\n", "view") not in set(q.store.grants("pq"))
    para = [p for p in README.read_text().split("\n\n") if "before this rule" in p]
    assert para and "APUQ.revoke" in para[0], para


def test_known_negative_a_queue_stored_before_the_rule_is_still_reachable_by_ref(tmp_path):
    q = APUQ(SQLiteStore(str(tmp_path / "apuq.db")))
    name = "L" * 129                                       # create_queue refuses it today; a legacy store holds it
    q.store.create_queue(Queue(name, OWNER, "", None, WIP),
                         q._event(name, None, OWNER, "queue_created", owner=OWNER, domain="", apu_type=None, wip=WIP))
    goal = q.add_goal(OWNER, name, "g", acceptance=[{"check": "c", "known_negative": True}])
    assert q.get(goal.ref).ref == f"{name}:1"
