"""ceo 22912 (apuq #117 follow-up nits3): a server test leaves no daemon when its stop's own start fails.

The env-render sweep's exec pass k=3 left 16 `apuq.cli.serverproc` daemons (ppid 1) after #117's merged runs,
4 per sweep, from exactly the 4 nodes below. Each already stops its server in a `finally` (or a yield fixture),
but in each the 3rd env-passing start IS that stop (start, status or --reset-owner, stop), so exec k=3 made the
stop itself fail to start and the daemon outlived the test. This test runs those 4 nodes under the sweep's own
plugin in exec mode k=3 and asserts no server record they left names a live process. On 6113e9c each leaves one.
task-1406d24e adds a 5th node at k=2, whose stop was a bare run() (it leaves one daemon at 313b3783).

Observation only: a leaked daemon is stopped by `apuq server stop` as its own user, never by a signal to a pid
read from a file (A-0283 class)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cli_harness import KEEP, stop_server, user_env
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
NODES = (  # (node, k): exec pass k forces that node's stop
    ('tests/test_cli_cso117.py::test_b1_known_negative_a_wrong_control_key_stops_nothing', 3),
    ('tests/test_cli_identity.py::test_reset_owner_on_running_server_exit_5', 3),
    ('tests/test_cli_server.py::test_start_detach_status_names_url_and_owner', 3),
    ('tests/test_cli_identity.py::test_token_file_missing_created_0600', 3),
    # task-1406d24e: test_cli_queue.py's `server` fixture stopped with a bare run(); this
    # node's starts are that fixture's start (1) and stop (2), so exec k=2 left a serverproc with ppid 1 (pid 3132399
    # in batch 8's exec2 pass).
    ('tests/test_queue_create_writer_wait.py::test_queue_create_waits_for_busy_writer', 2),
)

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX lock and token-file rules')


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # signal 0: existence probe only, nothing is delivered
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _left_running(basetemp: Path) -> list[Path]:
    """The user homes under basetemp whose server record still names a live pid."""
    homes = []
    for record in basetemp.rglob('server.json'):
        try:
            pid = int(json.loads(record.read_text())['pid'])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if _alive(pid):
            homes.append(record.parents[2])  # <home>/apuq/local/server.json
    return homes


def _stop_as_user(home: Path) -> None:
    # Cleanup only when a daemon was left: through the harness's stop (retried once), so this file holds no start of
    # its own that a clean run never reaches (the sweep's not-executed class).
    try:
        stop_server(user_env(home))
    except Exception:
        pass


@pytest.mark.parametrize('node,k', NODES, ids=[n.rsplit('::', 1)[1][:40] for n, _ in NODES])
def test_a_failed_stop_start_still_leaves_no_daemon(tmp_path, node, k):
    basetemp = tmp_path / 'inner'
    env = QuietEnv({k: os.environ[k] for k in KEEP if k in os.environ})
    env.update(APUQ_SWEEP_MODE='exec', APUQ_SWEEP_K=str(k), APUQ_SWEEP_ROOT=str(ROOT),
               APUQ_SWEEP_LOG=str(tmp_path / 'starts.jsonl'),
               PYTHONPATH=os.pathsep.join([str(ROOT / 'tools'), str(ROOT / 'tests'), str(ROOT)]))
    env.pop('PYTEST_PLUGINS', None)  # the outer run's plugins never reach the child (apuq #98 CSO NIT-1)
    env.pop('PYTEST_ADDOPTS', None)
    try:
        with quiet_start():
            quiet(subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'env_render_sweep_plugin',
                                  '-p', 'no:cacheprovider', '--basetemp', str(basetemp), '--rootdir', str(ROOT),
                                  node], cwd=ROOT, env=env, capture_output=True, text=True, timeout=600,
                                 stdin=subprocess.DEVNULL))
        records = [json.loads(line) for line in (tmp_path / 'starts.jsonl').read_text().splitlines()]
        forced = any(r.get('forced') == 'exec' for r in records)
        assert forced, f'exec k={k} forced no start in this node: the probe measures nothing'
        left = _left_running(basetemp)
        assert not left, 'a server test left its daemon running after its stop failed to start'
    finally:
        for home in _left_running(basetemp):
            _stop_as_user(home)
