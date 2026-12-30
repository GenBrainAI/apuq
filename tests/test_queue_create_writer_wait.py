"""Queue creation waits for a legitimate SQLite writer rather than falsely reporting no server."""
from argparse import Namespace
from pathlib import Path
import sqlite3
import threading

import pytest

from apuq import SQLiteStore
from apuq.cli import queue
from test_cli_queue import server as owner_server


def test_queue_create_waits_for_busy_writer(owner_server, monkeypatch):
    for key in ('HOME', 'APUQ_HOME', 'APU_TOKEN_FILE'):
        monkeypatch.setenv(key, owner_server[key])
    path = Path(owner_server['APUQ_HOME']) / 'local' / 'apuq.db'
    SQLiteStore(str(path)).close()
    locked, release = threading.Event(), threading.Event()

    def writer():
        with sqlite3.connect(path, isolation_level=None) as db:
            db.execute('BEGIN IMMEDIATE')
            locked.set()
            try:
                release.wait(8)
            finally:
                db.execute('ROLLBACK')

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert locked.wait(5), 'control writer did not take the lock'
        # Known-negative: another writer is genuinely excluded, not merely scheduled late.
        with sqlite3.connect(path, timeout=0, isolation_level=None) as db:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                db.execute('BEGIN IMMEDIATE')
        result = queue.create(Namespace(queue='after-writer', protocol='goals', if_not_exists=False))
        assert result == 0
    finally:
        release.set()
        thread.join(10)
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        assert db.execute("SELECT count(*) FROM queues WHERE name='after-writer'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM log WHERE queue='after-writer' AND event='queue_created'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM queues WHERE name='known-absent'").fetchone()[0] == 0
