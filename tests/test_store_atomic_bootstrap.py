"""A fresh database exposes one complete schema, never durable migration fragments."""
import sqlite3

import pytest

from apuq import APUQ, SQLiteStore


def tables(connection):
    return {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def test_bootstrap_is_invisible_until_complete(tmp_path, monkeypatch):
    path = str(tmp_path / 'atomic.db')
    connect = sqlite3.connect
    observer = connect(path, isolation_level=None)
    snapshots = []

    class Connection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            def trace(sql):
                if sql.lstrip().startswith(('CREATE ', 'ALTER ')):
                    snapshots.append(tables(observer))
            self.set_trace_callback(trace)

    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: connect(*a, **kw, factory=Connection))
    try:
        store = SQLiteStore(path)
        store.close()
        assert snapshots, 'observer never saw bootstrap execute'
        assert all(not snapshot for snapshot in snapshots), 'another connection saw partial bootstrap'
        assert {'queues', 'goals', 'log', 'refusals'} <= tables(observer)
        assert 'protocol' in {row[1] for row in observer.execute('PRAGMA table_info(queues)')}
        assert 'source' in {row[1] for row in observer.execute('PRAGMA table_info(goals)')}
    finally:
        observer.close()


def test_failed_bootstrap_leaves_no_partial_schema(tmp_path, monkeypatch):
    path = str(tmp_path / 'failed.db')
    def fail(self):
        raise RuntimeError('controlled migration failure')
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteStore, '_migrate_source', fail)
        with pytest.raises(RuntimeError, match='controlled migration failure'):
            SQLiteStore(path)
    with sqlite3.connect(path) as observer:
        assert not tables(observer), 'failed startup durably published partial schema'
    # The same file remains usable after a failed bootstrap.
    store = SQLiteStore(path)
    try:
        assert store.get_queue('absent') is None
        APUQ(store).create_queue('recovered', 'owner')
    finally:
        store.close()


def test_reopen_repairs_missing_append_only_trigger(tmp_path):
    path = str(tmp_path / 'repair.db')
    store = SQLiteStore(path)
    APUQ(store).create_queue('q', 'owner')
    store._conn.execute('DROP TRIGGER log_no_update')
    store.close()
    repaired = SQLiteStore(path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            repaired._conn.execute("UPDATE log SET actor='changed'")
        assert repaired._conn.execute('SELECT actor FROM log').fetchone()[0] == 'owner'
    finally:
        repaired.close()
