"""Storage behind an interface (spec §6): SQLite now, a server store later.

Every goal row has a ``version``; ``cas_update`` applies a change only if the version still
matches, which is what makes two simultaneous claims produce exactly one winner. Each write
and its log events commit in one transaction.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import fields
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

from .errors import InvalidGoal
from .model import Event, Goal, Queue


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _dumps(value: Any, *, sort_keys: bool = True) -> str:
    """The stored JSON text (ASCII, as before). A lone surrogate is refused here as well as in the
    core: escaped it would be stored, and then no response holding it could be encoded as UTF-8."""
    raw = json.dumps(value, sort_keys=sort_keys)
    if "\\ud" in raw:  # an escaped surrogate: half of a real pair, or a lone one
        try:
            json.dumps(value, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidGoal("text must be valid Unicode; a lone surrogate is refused") from None
    return raw


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return _LONE_SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        return {_scrub(k): _scrub(v) for k, v in value.items()}
    return value


def _loads(raw: str) -> Any:
    """Read stored JSON. A lone surrogate written by an earlier release cannot be deleted through the
    API, so it is served as U+FFFD instead of failing every read of its queue."""
    value = json.loads(raw)
    return _scrub(value) if "\\ud" in raw.lower() else value


class Cas(Enum):
    OK = "ok"
    CONFLICT = "conflict"  # version moved on: someone else changed the goal first
    WIP_FULL = "wip_full"


class Store(ABC):
    @abstractmethod
    def transaction(self):
        """Atomic, nestable transaction covering all reads and writes on this store."""

    def read_transaction(self):
        """Consistent read snapshot; stores may avoid reserving a writer lock."""
        return self.transaction()

    @abstractmethod
    def get_record(self, kind: str, key: str) -> dict | None: ...

    @abstractmethod
    def put_record(self, kind: str, key: str, data: dict, *, insert: bool = False) -> None: ...

    @abstractmethod
    def list_records(self, kind: str, prefix: str) -> list[dict]: ...

    @abstractmethod
    def create_queue(self, queue: Queue, event: Event) -> None: ...

    @abstractmethod
    def get_queue(self, name: str) -> Queue | None: ...

    @abstractmethod
    def list_queues(self) -> list[Queue]: ...

    @abstractmethod
    def add_grant(self, queue: str, principal: str, right: str, event: Event) -> bool: ...

    @abstractmethod
    def remove_grant(self, queue: str, principal: str, right: str, event: Event) -> bool: ...

    @abstractmethod
    def grants(self, queue: str, principal: str | None = None) -> list[tuple[str, str]]: ...

    @abstractmethod
    def insert_goal(self, values: dict[str, Any], event_name: str, actor: str, at: str,
                    detail: dict[str, Any]) -> Goal:
        """Assign the next id in the queue, insert, and log ``event_name`` for the new goal."""

    @abstractmethod
    def get_goal(self, queue: str, goal_id: int) -> Goal | None: ...

    @abstractmethod
    def list_goals(self, queue: str, state: str | None = None) -> list[Goal]:
        """Goals in claim order: priority (1 first), then oldest."""

    @abstractmethod
    def count_goals(self, queue: str, state: str | None = None) -> int: ...

    @abstractmethod
    def cas_update(self, queue: str, goal_id: int, expected_version: int, changes: dict[str, Any],
                   events: list[Event], wip_limit: int | None = None) -> Cas:
        """Apply ``changes`` and bump the version iff the stored version is ``expected_version``.
        With ``wip_limit``, also refuse if the queue already holds that many in_progress goals."""

    @abstractmethod
    def append(self, event: Event) -> None: ...

    @abstractmethod
    def log(self, queue: str | None = None, goal_id: int | None = None) -> list[Event]: ...


    @abstractmethod
    def append_refusal(self, at: str, identity: str, queue: str | None,
                       op: str, code: int, reason: str) -> None: ...

    @abstractmethod
    def refusals(self, queue: str, after: int = 0, limit: int = 100) -> list[dict[str, Any]]: ...


# Keep the legacy queues shape here: protocol is installed and classified together
# by _migrate_queue_protocol, after the conversation columns exist.
SCHEMA = """
CREATE TABLE IF NOT EXISTS refusals (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, identity TEXT NOT NULL,
    queue TEXT, op TEXT NOT NULL, code INTEGER NOT NULL CHECK(code IN (400,401,403,404,409,422)),
    reason TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS refusals_no_update BEFORE UPDATE ON refusals
    BEGIN SELECT RAISE(ABORT, 'refusals are append-only'); END;
CREATE TRIGGER IF NOT EXISTS refusals_no_delete BEFORE DELETE ON refusals
    BEGIN SELECT RAISE(ABORT, 'refusals are append-only'); END;
CREATE TABLE IF NOT EXISTS credentials (
    id TEXT PRIMARY KEY, queue TEXT NOT NULL, issuer TEXT NOT NULL, identity TEXT NOT NULL,
    rights TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS queues (
    name TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
    apu_type TEXT, wip INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
    queue TEXT NOT NULL REFERENCES queues(name), principal TEXT NOT NULL, "right" TEXT NOT NULL,
    PRIMARY KEY (queue, principal, "right")
);
CREATE TABLE IF NOT EXISTS goals (
    queue TEXT NOT NULL REFERENCES queues(name), id INTEGER NOT NULL,
    goal TEXT NOT NULL, owner TEXT NOT NULL, state TEXT NOT NULL, acceptance TEXT NOT NULL,
    size TEXT NOT NULL, priority INTEGER NOT NULL, guard TEXT NOT NULL,
    brief TEXT NOT NULL, constraints TEXT NOT NULL,
    assignee TEXT, assignee_auto INTEGER NOT NULL, verifier TEXT, origin TEXT,
    worker TEXT, lease_expires REAL, evidence TEXT, result TEXT,
    tokens_used INTEGER NOT NULL, half_budget_logged INTEGER NOT NULL, over_budget INTEGER NOT NULL,
    created_at TEXT NOT NULL, version INTEGER NOT NULL,
    claim_generation INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (queue, id)
);
CREATE TABLE IF NOT EXISTS records (
    kind TEXT NOT NULL, key TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, queue TEXT NOT NULL,
    goal_id INTEGER, actor TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS log_no_update BEFORE UPDATE ON log
    BEGIN SELECT RAISE(ABORT, 'log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log
    BEGIN SELECT RAISE(ABORT, 'log is append-only'); END;
"""

SCHEMA_OBJECTS = frozenset((kind.lower(), name) for kind, name in re.findall(
    r"CREATE (TABLE|TRIGGER) IF NOT EXISTS (\w+)", SCHEMA))

JSON_COLUMNS = {"acceptance", "guard", "evidence", "result", "context_refs", "source"}
BOOL_COLUMNS = {"assignee_auto", "half_budget_logged", "over_budget"}
GOAL_COLUMNS = [f.name for f in fields(Goal)]


class SQLiteStore(Store):
    """One connection per store object. Open one store per thread (or per process) on the same
    file to share a queue; SQLite serialises writers and the version column decides races."""

    def __init__(self, path: str = ":memory:", *, read_only: bool = False):
        self.path = path
        source = Path(path).resolve().as_uri() + "?mode=ro" if read_only else path
        self._conn = sqlite3.connect(source, uri=read_only, isolation_level=None,
                                     check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        try:
            self._conn.execute("PRAGMA busy_timeout = 30000")
            if path != ":memory:" and not read_only:
                self._enable_wal()
            if not read_only:
                with self._lock:
                    existing = {(row[0], row[1]) for row in self._conn.execute(
                        "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'trigger')")}
                    bootstrap = not SCHEMA_OBJECTS <= existing
                    if bootstrap:
                        # executescript otherwise autocommits every DDL statement.
                        # Keep bootstrap and its migrations in one transaction: one
                        # durable commit, and no partially initialized schema for readers.
                        # A racing opener rechecks through CREATE IF NOT EXISTS after
                        # BEGIN IMMEDIATE has acquired the writer lock.
                        self._conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                    self._migrate_refusal_codes()
                    self._migrate_result()
                    self._migrate_claim_generation()
                    self._migrate_conversation_columns()
                    self._migrate_queue_protocol()
                    self._migrate_source()
                    if bootstrap:
                        self._conn.execute("COMMIT")
        except BaseException:
            # A failed constructor returns no object whose caller could close it.
            # Closing also rolls back an unfinished bootstrap transaction.
            self._conn.close()
            raise

    def _enable_wal(self):
        # The rollback-journal to WAL transition can return SQLITE_BUSY without
        # invoking SQLite's busy handler. Retry that race within the same 30s
        # budget, including time already spent inside SQLite's busy handler.
        deadline = time.monotonic() + 30
        try:
            while True:
                remaining = max(0, deadline - time.monotonic())
                self._conn.execute(f"PRAGMA busy_timeout = {int(remaining * 1000)}")
                try:
                    self._conn.execute("PRAGMA journal_mode = WAL")
                    return
                except sqlite3.OperationalError as error:
                    code = getattr(error, "sqlite_errorcode", 0)
                    remaining = deadline - time.monotonic()
                    if code & 0xff != sqlite3.SQLITE_BUSY or remaining <= 0:
                        raise
                    time.sleep(min(0.01, remaining))
        finally:
            self._conn.execute("PRAGMA busy_timeout = 30000")

    def _migrate_refusal_codes(self):
        # Preserve legacy audit rows and sequence numbers while widening transport codes.
        # Modern stores need no write lock: metadata/authentication opens must
        # remain readers while another WAL connection has an active write.
        sql = self._conn.execute("SELECT sql FROM sqlite_master WHERE name='refusals'").fetchone()[0]
        if "422" in sql:
            return
        # Serialize legacy migration and recheck after the lock, since another
        # opener may have completed the upgrade while we waited.
        with self._tx() as c:
            sql = c.execute("SELECT sql FROM sqlite_master WHERE name='refusals'").fetchone()[0]
            if "422" in sql:
                return
            c.execute("DROP TRIGGER refusals_no_update")
            c.execute("DROP TRIGGER refusals_no_delete")
            c.execute("ALTER TABLE refusals RENAME TO refusals_legacy")
            c.execute("""CREATE TABLE refusals (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, identity TEXT NOT NULL,
                queue TEXT, op TEXT NOT NULL, code INTEGER NOT NULL
                CHECK(code IN (400,401,403,404,409,422)), reason TEXT NOT NULL)""")
            c.execute("INSERT INTO refusals SELECT * FROM refusals_legacy")
            c.execute("DROP TABLE refusals_legacy")
            for action in ("UPDATE", "DELETE"):
                c.execute(f"CREATE TRIGGER refusals_no_{action.lower()} BEFORE {action} ON refusals "
                          "BEGIN SELECT RAISE(ABORT, 'refusals are append-only'); END;")

    def _migrate_result(self):
        """Add ``goals.result`` to a store created before it existed (docs/design/result-field.md §6).
        Like _migrate_refusal_codes, the column is inspected again after the write lock is taken,
        so two openers racing on an old file add it once and both succeed."""
        if "result" in self._goal_columns():
            return
        self._before_result_migration()
        with self._tx() as c:
            if "result" not in self._goal_columns():
                c.execute("ALTER TABLE goals ADD COLUMN result TEXT")

    def _migrate_source(self):
        """Old goals have no source; preserve it as NULL. Recheck under the write lock."""
        if "source" in self._goal_columns():
            return
        with self._tx() as c:
            if "source" not in self._goal_columns():
                c.execute("ALTER TABLE goals ADD COLUMN source TEXT")

    def _migrate_claim_generation(self):
        """Add ``goals.claim_generation``, the same way as result:
        re-checked after the write lock, so concurrent openers add it once."""
        if "claim_generation" in self._goal_columns():
            return
        with self._tx() as c:
            if "claim_generation" not in self._goal_columns():
                c.execute("ALTER TABLE goals ADD COLUMN claim_generation INTEGER NOT NULL DEFAULT 0")

    CONVERSATION_COLUMNS = {
        "conversation": "TEXT", "context_revision": "INTEGER",
        "instructions": "TEXT NOT NULL DEFAULT ''",
        "context_refs": "TEXT NOT NULL DEFAULT '[]'",
        "continuation_depth": "INTEGER NOT NULL DEFAULT 0",
    }

    def _migrate_conversation_columns(self):
        """Add the G032 conversation columns (apuq#12) to an older store, re-checked after the write
        lock like the other migrations. claim_generation is _migrate_claim_generation's (apuq#33)."""
        if set(self.CONVERSATION_COLUMNS) <= self._goal_columns():
            return
        with self._tx() as c:
            columns = self._goal_columns()
            for name, declaration in self.CONVERSATION_COLUMNS.items():
                if name not in columns:
                    c.execute(f"ALTER TABLE goals ADD COLUMN {name} {declaration}")

    def _migrate_queue_protocol(self):
        """Derive each old queue's protocol once, atomically with the new column.

        Recheck after taking the SQLite write lock so concurrent openers cannot
        duplicate the ALTER or observe a default before classification commits.
        Empty queues retain goals; mixed is migration-only and refuses new work.
        """
        if "protocol" in {r[1] for r in self._read("PRAGMA table_info(queues)")}:
            return
        with self._tx() as c:
            if "protocol" in {r[1] for r in c.execute("PRAGMA table_info(queues)")}:
                return
            c.execute("ALTER TABLE queues ADD COLUMN protocol TEXT NOT NULL DEFAULT 'goals'")
            c.execute("""UPDATE queues SET protocol = CASE
                WHEN EXISTS (SELECT 1 FROM goals WHERE goals.queue = queues.name
                             AND (conversation IS NULL OR conversation = '')) THEN 'mixed'
                ELSE 'conversation' END
                WHERE EXISTS (SELECT 1 FROM goals WHERE goals.queue = queues.name
                              AND conversation IS NOT NULL AND conversation != '')""")

    def _before_result_migration(self):
        """Test seam (design row 13): runs between the first column read and taking the lock."""

    def _goal_columns(self):
        return {r[1] for r in self._read("PRAGMA table_info(goals)")}

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        with self._lock:
            nested = self._conn.in_transaction
            savepoint = f"nested_{getattr(self, '_depth', 0)}"
            self._depth = getattr(self, '_depth', 0) + 1
            self._conn.execute(f"SAVEPOINT {savepoint}" if nested else ("BEGIN IMMEDIATE" if immediate else "BEGIN"))
            try:
                yield self._conn
            except BaseException:
                if nested:
                    self._conn.execute(f"ROLLBACK TO {savepoint}")
                    self._conn.execute(f"RELEASE {savepoint}")
                else:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute(f"RELEASE {savepoint}" if nested else "COMMIT")
            finally:
                self._depth -= 1

    def transaction(self):
        return self._tx()

    def read_transaction(self):
        return self._tx(immediate=False)

    def get_record(self, kind: str, key: str) -> dict | None:
        rows = self._read("SELECT data FROM records WHERE kind = ? AND key = ?", (kind, key))
        return _loads(rows[0][0]) if rows else None

    def put_record(self, kind: str, key: str, data: dict, *, insert: bool = False) -> None:
        with self._tx() as c:
            sql = "INSERT INTO records (kind, key, data) VALUES (?,?,?)"
            if not insert:
                sql += " ON CONFLICT(kind, key) DO UPDATE SET data = excluded.data"
            c.execute(sql, (kind, key, _dumps(data)))

    def list_records(self, kind: str, prefix: str) -> list[dict]:
        return [_loads(r[0]) for r in self._read(
            "SELECT data FROM records WHERE kind = ? AND substr(key, 1, ?) = ? ORDER BY key",
            (kind, len(prefix), prefix))]

    def _read(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    @staticmethod
    def _append(c: sqlite3.Connection, e: Event) -> None:
        c.execute("INSERT INTO log (at, queue, goal_id, actor, event, detail) VALUES (?,?,?,?,?,?)",
                  (e.at, e.queue, e.goal_id, e.actor, e.event, _dumps(e.detail)))

    @staticmethod
    def _goal(row: sqlite3.Row) -> Goal:
        d = dict(row)
        for k in JSON_COLUMNS:
            if d.get(k) is not None:  # a read-only opener of an older file has no result column
                d[k] = _loads(d[k])
        for k in BOOL_COLUMNS:
            d[k] = bool(d[k])
        return Goal(**d)

    @staticmethod
    def _encode(values: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for k, v in values.items():
            if k not in GOAL_COLUMNS:
                raise KeyError(f"unknown goal column: {k}")
            out[k] = _dumps(v, sort_keys=k != "source") if k in JSON_COLUMNS and v is not None else v
            if k in BOOL_COLUMNS:
                out[k] = int(bool(v))
        return out

    # queues and grants

    def create_queue(self, queue: Queue, event: Event) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO queues (name, owner, domain, apu_type, wip, protocol) VALUES (?,?,?,?,?,?)",
                      (queue.name, queue.owner, queue.domain, queue.apu_type, queue.wip, queue.protocol))
            self._append(c, event)

    def get_queue(self, name: str) -> Queue | None:
        rows = self._read("SELECT * FROM queues WHERE name = ?", (name,))
        return Queue(**dict(rows[0])) if rows else None

    def list_queues(self) -> list[Queue]:
        return [Queue(**dict(row)) for row in self._read("SELECT * FROM queues ORDER BY name")]

    def add_grant(self, queue: str, principal: str, right: str, event: Event) -> bool:
        with self._tx() as c:
            cur = c.execute('INSERT OR IGNORE INTO grants (queue, principal, "right") VALUES (?,?,?)',
                            (queue, principal, right))
            if cur.rowcount:
                self._append(c, event)
            return bool(cur.rowcount)

    def remove_grant(self, queue: str, principal: str, right: str, event: Event) -> bool:
        with self._tx() as c:
            cur = c.execute('DELETE FROM grants WHERE queue = ? AND principal = ? AND "right" = ?',
                            (queue, principal, right))
            if cur.rowcount:
                self._append(c, event)
            return bool(cur.rowcount)

    def grants(self, queue: str, principal: str | None = None) -> list[tuple[str, str]]:
        if principal is None:
            rows = self._read('SELECT principal, "right" FROM grants WHERE queue = ? ORDER BY 1, 2',
                              (queue,))
        else:
            rows = self._read('SELECT principal, "right" FROM grants WHERE queue = ? AND principal = ?'
                              ' ORDER BY 1, 2', (queue, principal))
        return [(r[0], r[1]) for r in rows]

    # goals

    def insert_goal(self, values: dict[str, Any], event_name: str, actor: str, at: str,
                    detail: dict[str, Any]) -> Goal:
        queue = values["queue"]
        with self._tx() as c:
            (goal_id,) = c.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM goals WHERE queue = ?",
                                   (queue,)).fetchone()
            row = self._encode({**values, "id": goal_id})
            cols = ", ".join(row)
            c.execute(f"INSERT INTO goals ({cols}) VALUES ({', '.join('?' * len(row))})",
                      tuple(row.values()))
            self._append(c, Event(at, queue, goal_id, actor, event_name, detail))
            return self._goal(c.execute("SELECT * FROM goals WHERE queue = ? AND id = ?",
                                        (queue, goal_id)).fetchone())

    def get_goal(self, queue: str, goal_id: int) -> Goal | None:
        rows = self._read("SELECT * FROM goals WHERE queue = ? AND id = ?", (queue, goal_id))
        return self._goal(rows[0]) if rows else None

    def list_goals(self, queue: str, state: str | None = None) -> list[Goal]:
        sql = "SELECT * FROM goals WHERE queue = ?" + (" AND state = ?" if state else "")
        sql += " ORDER BY priority ASC, created_at ASC, id ASC"
        return [self._goal(r) for r in self._read(sql, (queue, state) if state else (queue,))]

    def count_goals(self, queue: str, state: str | None = None) -> int:
        sql = "SELECT COUNT(*) FROM goals WHERE queue = ?" + (" AND state = ?" if state else "")
        return self._read(sql, (queue, state) if state else (queue,))[0][0]

    def cas_update(self, queue: str, goal_id: int, expected_version: int, changes: dict[str, Any],
                   events: list[Event], wip_limit: int | None = None) -> Cas:
        row = self._encode(changes)
        sets = ", ".join(f"{k} = ?" for k in row)
        with self._tx() as c:
            if wip_limit is not None:
                (n,) = c.execute("SELECT COUNT(*) FROM goals WHERE queue = ? AND state = 'in_progress'"
                                 " AND id != ?", (queue, goal_id)).fetchone()
                if n >= wip_limit:
                    return Cas.WIP_FULL
            cur = c.execute(f"UPDATE goals SET {sets}, version = version + 1"
                            " WHERE queue = ? AND id = ? AND version = ?",
                            (*row.values(), queue, goal_id, expected_version))
            if cur.rowcount != 1:
                return Cas.CONFLICT
            for e in events:
                self._append(c, e)
            return Cas.OK

    # log

    def append(self, event: Event) -> None:
        with self._tx() as c:
            self._append(c, event)

    def log(self, queue: str | None = None, goal_id: int | None = None) -> list[Event]:
        where, args = [], []
        if queue is not None:
            where.append("queue = ?")
            args.append(queue)
        if goal_id is not None:
            where.append("goal_id = ?")
            args.append(goal_id)
        sql = "SELECT * FROM log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY seq"
        return [Event(r["at"], r["queue"], r["goal_id"], r["actor"], r["event"],
                      _loads(r["detail"]), r["seq"]) for r in self._read(sql, tuple(args))]


    def append_refusal(self, at, identity, queue, op, code, reason):
        with self._tx() as c:
            c.execute("INSERT INTO refusals(at,identity,queue,op,code,reason) VALUES (?,?,?,?,?,?)",
                      (at, identity, queue, op, code, reason))

    def refusals(self, queue, after=0, limit=100):
        return [dict(row) for row in self._read(
            "SELECT seq,at,identity,queue,op,code,reason FROM refusals WHERE queue=? AND seq>? ORDER BY seq LIMIT ?",
            (queue, after, limit))]
