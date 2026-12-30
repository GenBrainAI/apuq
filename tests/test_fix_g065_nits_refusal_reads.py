"""A refusal stored with queue NULL is returned by neither README read path, and the README says so.

merge-review's install-from-main run: MCP authentication failures, invalid MCP arguments and refusals
naming a queue that does not exist are stored with `queue` NULL (core.py record_refusal). The HTTP
endpoint and `apuq refusals` both read through APUQ.refusal_rows, which selects `WHERE queue=?`, so
neither returns those rows. The README must state it, citing the lines that make it true.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from pathlib import Path

import pytest

from apuq import APUQ, SQLiteStore

ROOT = Path(__file__).resolve().parents[1]


def test_unattributed_refusals_are_returned_by_neither_read_path(tmp_path):
    db = tmp_path / "apuq.db"
    q = APUQ(SQLiteStore(str(db)))
    q.create_queue("Q", owner="o", apu_type="w")
    q.record_refusal(None, None, "mcp.authenticate", 401, "unauthenticated")
    q.record_refusal("w/1", "no-such-queue", "mcp.claim", 403, "missing_grant")
    q.record_refusal("w/1", "Q", "mcp.claim", 403, "missing_grant")   # attributed control
    with sqlite3.connect(db) as con:
        stored = con.execute("SELECT op, queue FROM refusals ORDER BY seq").fetchall()
    assert stored == [("mcp.authenticate", None), ("mcp.claim", None), ("mcp.claim", "Q")]
    rows = q.refusal_rows("o", "Q")   # the reader behind GET /queues/Q/refusals and `apuq refusals`
    assert [(r["op"], r["queue"]) for r in rows] == [("mcp.claim", "Q")]


def cited(path: str, lines: str) -> str:
    first, _, last = lines.partition("-")
    text = (ROOT / "apuq" / path).read_text().splitlines()
    return "\n".join(text[int(first) - 1:int(last or first)])


def test_readme_states_null_queue_rows_are_not_returned_and_cites_why():
    readme = (ROOT / "README.md").read_text()
    m = re.search(r"returned by neither read path[^\n]*(?:\n[^\n]+)*", readme)
    assert m, "README does not say that NULL-queue refusal rows are returned by neither read path"
    paragraph = readme[readme.rfind("\n\n", 0, m.start()):m.end()]
    cites = dict(re.findall(r"`(\w+\.py):(\d+(?:-\d+)?)`", paragraph))
    assert "WHERE queue=?" in cited("store.py", cites["store.py"])
    assert "queue = None" in cited("core.py", cites["core.py"])
    # team-apu on apuq#37: MCP refusals raised before the arguments name a queue (a per-call 401, an unknown tool).
    assert "before the tool's arguments name a queue" in " ".join(paragraph.split())
    mcp = cited("mcp_server.py", cites["mcp_server.py"])
    assert "queue = None" in mcp and "self.actor()" in mcp and "UnknownTool" in mcp and "queue = args.queue" in mcp


def test_mcp_refusals_before_a_queue_is_known_are_stored_null_and_unread(tmp_path):
    pytest.importorskip("mcp")
    from apuq.mcp_server import LocalTools

    db, registry = tmp_path / "apuq.db", tmp_path / "tokens.json"
    good, bad = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
    registry.write_text(json.dumps({"version": 1, "identities": {
        "o": hashlib.sha256(good.encode()).hexdigest()}}))
    q = APUQ(SQLiteStore(str(db)))
    q.create_queue("Q", owner="o", apu_type="w")
    (tmp_path / "bad").write_text(bad)
    (tmp_path / "good").write_text(good)
    # A per-call 401: the arguments name queue Q, but the call is refused before they are read.
    r = LocalTools(str(db), str(registry), str(tmp_path / "bad")).call("list", {"queue": "Q"})
    assert r.isError and r.structuredContent["status"] == 401
    # An unknown tool, for an authenticated owner of Q.
    r = LocalTools(str(db), str(registry), str(tmp_path / "good")).call("no-such-tool", {"queue": "Q"})
    assert r.isError and r.structuredContent["status"] == 404
    # Control: an attributed row is returned.
    q.record_refusal("w/1", "Q", "mcp.claim", 403, "missing_grant")
    with sqlite3.connect(db) as con:
        stored = con.execute("SELECT op, code, queue FROM refusals ORDER BY seq").fetchall()
    assert stored == [("mcp.list", 401, None), ("mcp.unknown", 404, None), ("mcp.claim", 403, "Q")]
    assert [(r["op"], r["queue"]) for r in q.refusal_rows("o", "Q")] == [("mcp.claim", "Q")]
