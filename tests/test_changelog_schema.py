"""CHANGELOG.md's released section names only goal fields that main serves (G065).

1.0.0's notes once claimed the goal `result` column of apuq#25, which was not merged: main had no
`result` column, no `result` key in a goal and refused `result` with 422. Every goal field the newest
released section names must be a column of the live goals table, a key of a served goal, and a
property in the served OpenAPI. Entries for unmerged work go under "## Unreleased".
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from apuq.http import create_app

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = ROOT / "CHANGELOG.md"
SPEC = ROOT / "docs" / "api" / "openapi.yaml"

# "the goal `x`", "goal field `x`", "column `x`", "`x` column" / "`x` field" / "`x` key"
CLAIM = re.compile(r"goal (?:field )?`(\w+)`|column `(\w+)`|`(\w+)` (?:column|field|key)")


def released(text: str) -> str:
    """The newest released section: from the first '## <digit>' heading to the next '## '."""
    m = re.search(r"^## \d.*?(?=^## |\Z)", text, re.M | re.S)
    assert m, "CHANGELOG.md has no released section"
    return m.group(0)


def claims(text: str) -> set[str]:
    return {next(g for g in m.groups() if g) for m in CLAIM.finditer(released(text))}


@pytest.fixture(scope="module")
def served(tmp_path_factory) -> dict[str, set[str]]:
    db = tmp_path_factory.mktemp("changelog") / "apuq.db"
    token = secrets.token_urlsafe(48)
    app = create_app(str(db), {hashlib.sha256(token.encode()).hexdigest(): "o"})
    with TestClient(app) as c:
        h = {"Authorization": f"Bearer {token}"}
        request_matches = c.post("/queues", json={"name": "Q"}, headers=h).status_code == 201
        assert request_matches, 'authenticated request contract failed'
        request_matches = c.post("/queues/Q/goals", json={"goal": "g", "acceptance": [
            {"check": "c", "known_negative": True}]}, headers=h).status_code == 201
        assert request_matches, 'authenticated request contract failed'
        goal = c.get("/goals/Q:1", headers=h)
        assert goal.status_code == 200
        keys = set(goal.json())
        live = app.openapi()
    with sqlite3.connect(db) as con:
        columns = {row[1] for row in con.execute("PRAGMA table_info(goals)")}
    props = set()
    for spec in (live, yaml.safe_load(SPEC.read_text())):
        for schema in spec["components"]["schemas"].values():
            props |= set(schema.get("properties", {}))
    assert {"verifier", "worker", "evidence"} <= columns and "verifier" in keys
    return {"column": columns, "goal key": keys, "OpenAPI property": props}


def unserved(names: set[str], served: dict[str, set[str]]) -> dict[str, set[str]]:
    return {where: names - have for where, have in served.items() if names - have}


def test_released_changelog_names_only_served_goal_fields(served):
    assert unserved(claims(CHANGELOG.read_text()), served) == {}


def test_known_negative_the_unmerged_result_claim_is_caught(served):
    # 1.1.0 serves `result` (apuq#25), so the unserved name in these mutants is `outcome`.
    text = CHANGELOG.read_text()
    head = released(text)
    mutant = text.replace(head, head + "\nVersion 1.0 adds a column to the goals table (the goal "
                                       "`outcome`, never merged).\n")
    assert claims(mutant) >= {"outcome"}
    assert set(unserved(claims(mutant), served)) == {"column", "goal key", "OpenAPI property"}


def test_known_positive_a_served_field_is_not_flagged(served):
    # Built from scratch, so it holds whatever else CHANGELOG.md says.
    ok = "# Release notes\n\n## 1.0.0\n\nThe goal `verifier` is the designated verifier.\n"
    assert claims(ok) == {"verifier"} and unserved(claims(ok), served) == {}


def test_known_negative_a_key_claim_is_caught(served):
    text = CHANGELOG.read_text()
    head = released(text)
    mutant = text.replace(head, head + "\nEvery goal response now has an `outcome` key.\n")
    assert claims(mutant) >= {"outcome"}
    assert set(unserved(claims(mutant), served)) == {"column", "goal key", "OpenAPI property"}


def test_unreleased_entries_are_not_release_claims():
    text = "# Release notes\n\n## Unreleased\n\nthe goal `result`\n\n## 1.0.0\n\nnothing\n"
    assert claims(text) == set()


def test_queue_protocol_release_contract():
    import tomllib
    from apuq import __version__

    spec = yaml.safe_load(SPEC.read_text())
    assert 'get' in spec['paths']['/queues']
    assert 'protocol' in spec['components']['schemas']['Queue']['properties']
    assert 'protocol' in spec['components']['schemas']['QueueIn']['properties']
    assert tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version'] == __version__
    text = CHANGELOG.read_text()
    assert released(text).startswith(f'## {__version__}\n')
    notes = released(text[text.index('## 1.2.0\n'):])      # the release that brought the queue protocols
    for requirement in ('D1', 'D2', 'D5', 'back up', 'mixed'):
        assert requirement in notes
