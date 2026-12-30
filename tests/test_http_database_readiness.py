"""Readiness includes database setup, before concurrent clients can race migrations."""
import hashlib
import sqlite3

import pytest

from apuq.http import create_app
from apuq.store import SCHEMA


TOKENS = {hashlib.sha256(b'database-readiness-' + b'x' * 64).hexdigest(): 'owner'}


def _assert_current(path):
    assert path.exists(), 'server became ready before creating its database'
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'queues', 'goals', 'refusals', 'credentials', 'log'} <= tables
        queue_columns = {row[1] for row in db.execute('PRAGMA table_info(queues)')}
        goal_columns = {row[1] for row in db.execute('PRAGMA table_info(goals)')}
    assert 'protocol' in queue_columns, 'queue migration deferred until first request'
    assert {'conversation', 'context_refs', 'source'} <= goal_columns


def test_file_app_initializes_database_before_readiness(tmp_path):
    path = tmp_path / 'new.db'
    create_app(str(path), TOKENS)
    _assert_current(path)


def test_file_app_migrates_database_before_readiness(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
    create_app(str(path), TOKENS)
    _assert_current(path)


def test_invalid_database_cannot_become_ready(tmp_path):
    path = tmp_path / 'invalid.db'
    path.write_bytes(b'not a SQLite database')
    with pytest.raises(sqlite3.DatabaseError):
        create_app(str(path), TOKENS)
