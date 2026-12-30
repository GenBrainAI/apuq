"""The README's goal body and refusal read path match what main serves.

1. The README gave no `acceptance` shape; a string gets 422. Its JSON example must POST with 201 against a served APUQ,
   and the shapes it says are refused (a string, an empty list, no known-negative) must get 422.
2. The README said `APUQ.refusal_rows` "selects WHERE queue=?"; the select is in `SQLiteStore.refusals`, which
   refusal_rows returns. The names it gives must exist and do what it says.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apuq import APUQ, SQLiteStore
from apuq.http import create_app

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()


def goal_example() -> dict:
    m = re.search(r"The goal body.*?```json\n(.*?)\n```", README, re.S)
    assert m, "README has no JSON example of the goal body"
    return json.loads(m.group(1))


@pytest.fixture
def client(tmp_path):
    token = secrets.token_urlsafe(48)
    app = create_app(str(tmp_path / "q.db"), {hashlib.sha256(token.encode()).hexdigest(): "o"})
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        assert c.post("/queues", json={"name": "Q"}).status_code == 201
        yield c


def test_the_readme_goal_example_is_accepted(client):
    r = client.post("/queues/Q/goals", json=goal_example())
    assert r.status_code == 201, r.json()
    assert r.json()["state"] == "todo"


@pytest.mark.parametrize("acceptance", ["three lines", [], [{"check": "three lines"}]],
                         ids=["a string", "an empty list", "no known-negative"])
def test_known_negative_the_shapes_the_readme_calls_refused_get_422(client, acceptance):
    body = {**goal_example(), "acceptance": acceptance}
    assert client.post("/queues/Q/goals", json=body).status_code == 422


def test_the_named_refusal_readers_exist_and_select_by_queue():
    paragraph = README[README.index("returned by neither read path"):]
    paragraph = paragraph[:paragraph.index("\n\n")]
    flat = " ".join(paragraph.split())
    assert "`APUQ.refusal_rows`" in flat and "`SQLiteStore.refusals`" in flat
    assert "return self.store.refusals(" in inspect.getsource(APUQ.refusal_rows)
    assert "WHERE queue=?" in inspect.getsource(SQLiteStore.refusals)


def cited_core_range() -> tuple[int, int]:
    m = re.search(r"`APUQ\.refusal_rows` \(`core\.py:(\d+)-(\d+)`\)", " ".join(README.split()))
    assert m, "README does not cite APUQ.refusal_rows as core.py:N-M"
    return int(m.group(1)), int(m.group(2))


def range_holds(first: int, last: int) -> bool:
    lines = (ROOT / "apuq" / "core.py").read_text().splitlines()[first - 1:last]
    # Both ends: the range opens on the def and closes on its return, so a cite that runs on (54-90) fails too.
    return (len(lines) == last - first + 1 and lines[0].lstrip().startswith("def refusal_rows")
            and lines[-1].lstrip().startswith("return self.store.refusals("))


def test_the_readme_cite_of_refusal_rows_holds():
    # team-apu on #39: the G065 cite test keeps only the last core.py cite, so this one was unchecked.
    assert range_holds(*cited_core_range())


@pytest.mark.parametrize("shift", [-1, 1], ids=["one line up", "one line down"])
def test_known_negative_a_shifted_cite_does_not_hold(shift):
    first, last = cited_core_range()
    assert not range_holds(first + shift, last + shift)


@pytest.mark.parametrize("extra", [1, 31, 146], ids=["one line long", "54-90", "54-200"])
def test_known_negative_an_over_long_cite_does_not_hold(extra):
    first, last = cited_core_range()
    assert not range_holds(first, last + extra)


def test_known_negative_a_short_cite_does_not_hold():
    first, last = cited_core_range()
    assert not range_holds(first, last - 1)
