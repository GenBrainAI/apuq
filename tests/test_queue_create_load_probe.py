"""Diagnostic load probe: served requests and independent committed-row readback."""
import json
import sqlite3
import time

from conftest import OWNER
from apuq.cli import client as cli_client

def test_parallel_queue_create(server):
    import asyncio
    import httpx
    async def exercise():
        semaphore = asyncio.Semaphore(64)
        async with httpx.AsyncClient(base_url=server.url, timeout=getattr(cli_client, "WRITE_TIMEOUT", 5.0),
                headers={'Authorization': 'Bearer ' + server.token[OWNER]}) as client:
            async def create(i):
                async with semaphore:
                    started = time.monotonic()
                    try:
                        response = await client.post('/queues', json={'name': f'load-{i}'})
                        return response.status_code, round(time.monotonic() - started, 3)
                    except Exception as error:
                        return type(error).__name__, round(time.monotonic() - started, 3)
            return await asyncio.gather(*(create(i) for i in range(192)))
    results = asyncio.run(exercise())
    with sqlite3.connect('file:' + server.db + '?mode=ro', uri=True) as db:
        committed = db.execute("SELECT count(*) FROM queues WHERE name LIKE 'load-%'").fetchone()[0]
        absent = db.execute("SELECT count(*) FROM queues WHERE name='known-absent'").fetchone()[0]
        events = db.execute("SELECT count(*) FROM log WHERE event='queue_created'").fetchone()[0]
    print(json.dumps({'events': events, 'results': results, 'committed': committed, 'absent': absent}))
    assert absent == 0
    assert events == committed
    assert committed == 192
    assert all(status == 201 for status, _ in results)
