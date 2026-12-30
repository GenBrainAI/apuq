"""Queue-name fix (bagent-first probe reports/bagent-first/apuq-queue-name-26f74fec-2026-11-29, ceo 19763).

At 26f74fec, POST /queues checked the name with QUEUE_NAME.match on ^...$, and `$` also matches before a final
newline, so "a\\n" was stored; every /goals/{ref} route then answered 404 (refs use fullmatch), so its goals could
never be read, claimed or moved. "." and ".." were stored too and break the /queues/{name}/... path routes.
The README stated no rule. Fix: the whole name must match, "." and ".." are refused (ceo 12:5xZ 2026-11-29 ruling:
"." and ".." are refused at create), and the README says so.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.errors import InvalidGoal
from apuq.http import create_app

OWNER = "owner-q"
TOKEN = "t" * 48
README = Path(__file__).resolve().parents[1] / "README.md"
REFUSED = ["a\n", ".", "..", "ok\n"]
KNOWN_REFUSED = ["a b", "", "a/b", "a:b", "a\n\n"]  # refused before the fix too: these pass at red
ACCEPTED = ["ok", "a.b", "..a", "a..", "...", "_", "-x", "A-z_0.9"]  # must stay valid


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "apuq.db")


@pytest.fixture
def client(db):
    c = TestClient(create_app(db, {hashlib.sha256(TOKEN.encode()).hexdigest(): OWNER}),
                   raise_server_exceptions=False)
    c.headers["Authorization"] = f"Bearer {TOKEN}"
    return c


@pytest.mark.parametrize("name", REFUSED + KNOWN_REFUSED)
def test_post_queues_refuses_a_name_that_is_not_wholly_valid(client, db, name):
    r = client.post("/queues", json={"name": name})
    assert r.status_code == 422, (name, r.status_code, r.text)
    assert SQLiteStore(db).get_queue(name) is None, name  # read back at the store: nothing was stored


@pytest.mark.parametrize("name", REFUSED + KNOWN_REFUSED)
def test_the_refusal_states_the_whole_name_rule(client, name):
    r = client.post("/queues", json={"name": name})  # the wording is new in the fix, so this fails at red for all
    assert r.status_code == 422 and "whole name" in r.json()["detail"], (name, r.text)


@pytest.mark.parametrize("name", ACCEPTED)
def test_control_valid_names_are_still_created_and_reachable_by_ref(client, name):
    assert client.post("/queues", json={"name": name}).status_code == 201, name
    add = client.post("/queues/%s/goals" % name, json={"goal": "g", "acceptance": [{"check": "c", "known_negative": True}]})
    assert add.status_code == 201, (name, add.text)
    assert client.get("/goals/%s:1" % name).status_code == 200, name


def test_after_a_refused_newline_name_the_plain_name_is_the_only_queue(client):
    assert client.post("/queues", json={"name": "a\n"}).status_code == 422
    assert client.post("/queues", json={"name": "a"}).status_code == 201
    assert client.post("/queues", json={"name": "a"}).status_code == 409  # control: one queue "a"


def test_core_create_queue_refuses_the_same_names(tmp_path):
    q = APUQ(SQLiteStore(str(tmp_path / "apuq.db")))
    for name in REFUSED + KNOWN_REFUSED:
        with pytest.raises(InvalidGoal, match="whole name"):
            q.create_queue(name, OWNER)
    assert q.create_queue("a.b", OWNER).name == "a.b"  # control


def test_readme_states_the_queue_name_rule():
    text = README.read_text()
    para = [p for p in text.split("\n\n") if "Queue names" in p]
    assert para, "README states no queue-name rule"
    assert "A-Z" in para[0] and "0-9" in para[0] and "`.`" in para[0] and "`..`" in para[0], para[0]
