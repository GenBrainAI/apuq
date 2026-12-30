"""The fake_docker fixture's teardown signals only processes it started in this run (A-0283 class).

Maintainer's Mac cycle-5 phase 1: the teardown of fake_docker in
tests/test_fix_g085_d4_m5_check_routes.py re-read pids from a 'pids' file and sent SIGKILL to each process
group, after the servers it named were normally already reaped. A recycled pid in that file can be an unrelated
process group, so the maintainer's tester skipped the file.

This test plants a decoy pid in that file: a process this test owns, standing in for a recycled pid. A run of
the real fixture, which starts one real stand-in server and leaves it running, must leave the decoy alive and
must still stop the server it started (the server's own supervisor publishes 'reaped' after reaping it).
"""
import json
import os
from pathlib import Path
import subprocess
import sys

from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]

INNER = '''import hashlib, json, os, pathlib, secrets, subprocess
from test_fix_g085_d4_m5_check_routes import IMAGE, fake_docker  # noqa: F401 (fixture under test)


def test_leave_one_server_running(fake_docker, tmp_path):
    work, bin_dir, env = fake_docker
    (bin_dir / 'pids').write_text(os.environ['DECOY_PID'] + '\\n')  # a stale file naming a pid not ours
    docker = lambda *a: subprocess.check_output([str(bin_dir / 'docker'), *a], text=True, env=env).strip()
    tokens = tmp_path / 'tokens.json'
    digest = hashlib.sha256(secrets.token_urlsafe(32).encode()).hexdigest()
    tokens.write_text(json.dumps({'version': 1, 'identities': {'teardown-probe': digest}}))
    docker('volume', 'create', 'lv-data')
    docker('run', '-d', '--name', 'lv', '-p', '127.0.0.1::8080', '--mount', 'type=volume,src=lv-data,dst=/data',
           '--mount', f'type=bind,src={tokens},dst=/etc/apuq/tokens.json,readonly', IMAGE)
    receipt = json.loads((bin_dir / 'docker-state.json').read_text())['containers']['lv']['exited']
    pathlib.Path(os.environ['RECEIPT_AT']).write_text(receipt)
'''


# Holds the supervisor's start, before any of its own code runs, without editing it: a slow first start of a new
# script on macOS (3.14, cold .pyc, Gatekeeper) did this on the maintainer's Mac in cycle 6 (secrev diagnosis
# seeds/secrev/cycle6-apuq-m5-diagnosis.md). Only the fake_apuq_server.py process is held.
SLOW_START = """import os, sys, time
if any(arg.endswith('fake_apuq_server.py') for arg in getattr(sys, 'orig_argv', ())):
    time.sleep(float(os.environ.get('SLOW_SUPERVISOR_S', '0')))
"""


def _running_with(marker):
    """Processes whose argv holds marker (a receipt path unique to this run); observation only, no signal."""
    ps = subprocess.run(['ps', '-ww', '-eo', 'stat=,args='], capture_output=True, text=True, timeout=30)
    rows = [line.split(None, 1) for line in ps.stdout.splitlines() if line.strip()]
    return [row for row in rows if len(row) == 2 and not row[0].startswith('Z') and marker in row[1]]


def _probe(tmp_path, slow_start_s):
    inner = tmp_path / 'probe'
    inner.mkdir()
    (inner / 'test_probe.py').write_text(INNER)
    hold = tmp_path / 'hold'
    hold.mkdir()
    (hold / 'sitecustomize.py').write_text(SLOW_START)
    receipt_at = tmp_path / 'receipt-path'
    decoy = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(900)'], start_new_session=True)
    try:
        env = QuietEnv({**os.environ, 'DECOY_PID': str(decoy.pid), 'RECEIPT_AT': str(receipt_at),
                        'SLOW_SUPERVISOR_S': str(slow_start_s),
                        'PYTHONPATH': os.pathsep.join([str(hold), str(ROOT / 'tests'), str(ROOT)])})
        env.pop('PYTEST_ADDOPTS', None)
        env.pop('PYTEST_PLUGINS', None)  # the outer run's plugins may not be on this PYTHONPATH
        with quiet_start():
            result = quiet(subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                                           '--basetemp', str(tmp_path / 'inner-tmp'), 'test_probe.py'],
                                          cwd=inner, env=env, capture_output=True, text=True, timeout=600))
        diagnostic_ok = result.returncode == 0
        assert diagnostic_ok, 'the fixture run (test body and teardown) failed'
        decoy_alive = decoy.poll() is None
        assert decoy_alive, 'the fixture teardown signalled a pid it did not start in this run'
        receipt = Path(receipt_at.read_text())
        left = _running_with(str(receipt))
        if left:
            print(f'still running after teardown: {left}')
        diagnostic_ok = not left
        assert diagnostic_ok, 'the fixture teardown left the server it started running (printed above)'
        reaped = receipt.exists() and receipt.read_text() == 'reaped'
        assert reaped, 'the server stopped, but its supervisor published no reaped receipt'
    finally:
        if decoy.poll() is None:  # ours and not yet reaped, so its pid cannot have been reused
            decoy.kill()
        decoy.wait()


def test_fake_docker_teardown_never_signals_a_pid_it_did_not_start(tmp_path):
    _probe(tmp_path, 0)


def test_a_slow_supervisor_start_is_still_stopped_and_reaped(tmp_path):
    """The teardown's SIGTERM must not reach the supervisor before its handler is installed (cycle-6 Mac)."""
    _probe(tmp_path, 0.5)
