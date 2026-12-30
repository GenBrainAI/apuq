"""One APUQ name rule for queue names and identities (ceo 19768; bagent-first probe
reports/bagent-first/apuq-identity-name-26f74fec-2026-11-29, 5 FAIL at 26f74fec).

At 26f74fec an issued identity could be any 1-128 characters ("../x", "a\\n", ".", control characters, 128 letters),
but the refusal log (refusals.safe_identity) keeps only [A-Za-z0-9_.:/@-]{1,128} with no 48+ token-character run and
writes "[redacted]" otherwise, so such a holder's refusals could not be traced; and the grant of "a\\n" could not be
removed by DELETE /queues/{q}/grants/{p}/{right} (404). Every name that can be made must be traceable and revocable:
issue, hash-token, grant and queue create apply the refusal log's own rule, and "." / ".." path segments are refused.
"""

from __future__ import annotations

import hashlib
import io
import sqlite3
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.cli import main
from apuq.refusals import safe_identity
from apuq.http import create_app

OWNER, OTOKEN = "owner-q", "o" * 48
README = Path(__file__).resolve().parents[1] / "README.md"
BAD_IDENTITIES = ["a\n", ".", "..", "../x", "x/./y", "a/../b", "a\x00b", "a\x1bb", "a\x7fb", "n" * 128, "a" + "B" * 48,
                  "a b", "", "   ", "n" * 129, "aé"]
GOOD_IDENTITIES = ["ext-1", "w/1", "a/b", "svc@example.com", "team:ci", "x.y", "...", "n" * 47, "a" * 47 + "." + "b" * 47,
                   "ab." * 42 + "ab"]  # the last is 128 characters with no 48-run


def app_client(db):
    c = TestClient(create_app(db, {hashlib.sha256(OTOKEN.encode()).hexdigest(): OWNER}), raise_server_exceptions=False)
    c.headers["Authorization"] = f"Bearer {OTOKEN}"
    assert c.post("/queues", json={"name": "pq"}).status_code == 201
    return c


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "apuq.db")


def grants(db):
    return {(p, r) for p, r in sqlite3.connect(db).execute("SELECT principal, right FROM grants WHERE queue='pq'")}


@pytest.mark.parametrize("name", BAD_IDENTITIES)
def test_issue_refuses_an_identity_the_refusal_log_cannot_trace(db, name):
    c = app_client(db)
    r = c.post("/queues/pq/credentials", json={"identity": name, "rights": ["view"]})
    assert r.status_code == 422, (name, r.status_code, r.text)
    assert c.get("/queues/pq/credentials").json()["credentials"] == []   # read back: nothing issued
    assert grants(db) == set()


@pytest.mark.parametrize("name", BAD_IDENTITIES)
def test_grant_refuses_the_same_identities(db, name):
    c = app_client(db)
    r = c.post("/queues/pq/grants", json={"principal": name, "right": "view"})
    assert r.status_code == 422, (name, r.status_code, r.text)
    assert grants(db) == set()


@pytest.mark.parametrize("name", [n for n in BAD_IDENTITIES if n.strip()])
def test_hash_token_refuses_the_same_identities(name):
    out, err = io.StringIO(), io.StringIO()
    stdin, sys.stdin = sys.stdin, io.StringIO("t" * 48 + "\n")
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(["hash-token", "--identity", name])
    finally:
        sys.stdin = stdin
    assert rc == 2 and out.getvalue() == "", (name, rc, out.getvalue())
    assert "identity" in err.getvalue()


@pytest.mark.parametrize("name", GOOD_IDENTITIES)
def test_control_a_valid_identity_is_issued_traced_by_name_and_revocable(db, name):
    c = app_client(db)
    issued = c.post("/queues/pq/credentials", json={"identity": name, "rights": ["view"]})
    assert issued.status_code == 201, (name, issued.text)
    holder = {"Authorization": "Bearer " + issued.json()["token"]}
    assert c.get("/queues/pq/goals", headers=holder).status_code == 200
    denied = c.post("/queues/pq/goals", headers=holder, json={"goal": "g", "acceptance": [{"check": "c", "known_negative": True}]})
    assert denied.status_code == 403
    rows = c.get("/queues/pq/refusals").json()["refusals"]
    assert rows and rows[-1]["identity"] == name, rows[-1:]          # traceable, not "[redacted]"
    assert c.delete("/queues/pq/grants/%s/view" % quote(name, safe="")).status_code == 200
    assert (name, "view") not in grants(db)


def test_the_rule_at_issue_equals_the_refusal_log_rule():
    from apuq.names import identity_problem
    for name in BAD_IDENTITIES + GOOD_IDENTITIES + ["w/1", "a" * 48, "a-" * 30, None, 7]:
        assert (identity_problem(name) is None) == (safe_identity(name) == name), repr(name)


@pytest.mark.parametrize("name", ["q" * 129, "a\n", ".."])  # a 48-run is a valid queue name since #94 r2
def test_queue_create_refuses_a_name_the_refusal_log_would_drop(db, name):
    c = app_client(db)
    assert c.post("/queues", json={"name": name}).status_code == 422, name
    assert SQLiteStore(db).get_queue(name) is None


def test_control_a_long_dotted_queue_name_is_created(db):
    c = app_client(db)
    name = "ab." * 42 + "ab"   # 128 characters, no 48-run
    assert c.post("/queues", json={"name": name}).status_code == 201


def test_a_store_holding_a_name_issued_before_the_fix_still_opens_and_revokes(db):
    # An "a\n" credential issued at 26f74fec: the store still opens, the credential is listed and revocable, and
    # its holder still authenticates until revoked (behaviour unchanged; it cannot be issued again).
    app_client(db)  # schema and queue pq exist
    con = sqlite3.connect(db)
    digest = hashlib.sha256(("h" * 48).encode()).hexdigest()
    con.execute("INSERT INTO credentials VALUES (?,?,?,?,?,?,0)", ("c" * 32, "pq", OWNER, "a\n", '["view"]', digest))
    con.execute("INSERT INTO grants VALUES ('pq', ?, 'view')", ("a\n",))
    con.commit()
    fresh = TestClient(create_app(db, {hashlib.sha256(OTOKEN.encode()).hexdigest(): OWNER}), raise_server_exceptions=False)
    fresh.headers["Authorization"] = f"Bearer {OTOKEN}"
    listed = fresh.get("/queues/pq/credentials").json()["credentials"]
    assert [x["identity"] for x in listed] == ["a\n"]
    assert fresh.get("/queues/pq/goals", headers={"Authorization": "Bearer " + "h" * 48}).status_code == 200
    assert fresh.delete("/queues/pq/credentials/" + "c" * 32).status_code == 200
    assert fresh.get("/queues/pq/goals", headers={"Authorization": "Bearer " + "h" * 48}).status_code == 401


def test_readme_states_the_identity_rule():
    para = [p for p in README.read_text().split("\n\n") if "Identity names" in p]
    assert para, "README states no identity-name rule"
    for part in ("`:`", "`/`", "`@`", "128", "48", "`..`"):
        assert part in para[0], (part, para[0])
