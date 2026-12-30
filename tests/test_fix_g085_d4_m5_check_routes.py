"""G085 D4: the M5 image check (step 4) and kind check (step 5) call routes the server does not have.

The maintainer's Mac day (A-0146): step 4's check "calls GET /queues, a route no pin has; the server itself is
healthy". `GET /queues` answers 405 to every caller, so the check's readiness loop (waiting for a 401) never
ends and it stops at `server did not become ready`; step 5's 401 checks call the same route.

The first test runs the unmodified tools/m5-image-check.py end to end with `docker` replaced by a stand-in
whose `run -d` starts a real `apuq serve` from this checkout, with the check's own mounted token file and a
published port. The stand-in itself is checked before it is trusted. T2a now serves GET /queues,
so the historical 405 control below became authenticated 200 / unauthenticated 401.
"""
import json
import os
from pathlib import Path
from multiprocessing.connection import Client
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

import pytest
import httpx
from quiet_credentials import Secret, response_json

from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
IMAGE = 'sha256:' + 'd' * 64
OWNERS = {'/': 0, '/etc': 0, '/etc/apuq': 0, '/usr': 0, '/opt/apuq': 0, '/data': 10001}

# A docker stand-in: build/inspect/run --rm answer as a good image would; `run -d` starts a real
# `apuq serve` (this checkout) with the mounted token file and volume, published on a free 127.0.0.1 port.
# The stand-in exits after each call, so it never owns a server: the fixture's broker (BROKER) starts and stops
# them and holds their Popen objects. Nothing signals a pid read back from a file (A-0283).
FAKE = '''import json, os, pathlib, signal, socket, subprocess, sys, time, uuid
from multiprocessing.connection import Client
a = sys.argv[1:]
here = pathlib.Path(__file__).parent
state_file = here / 'docker-state.json'
state = json.loads(state_file.read_text()) if state_file.exists() else {'containers': {}, 'volumes': []}
def save(): state_file.write_text(json.dumps(state))
def free_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close(); return port
def broker(*request):
    info = json.loads((here / 'broker.json').read_text())
    with Client(('127.0.0.1', info['port']), authkey=bytes.fromhex(info['key'])) as conn:
        conn.send(request); return conn.recv()
def start(c):
    port = free_port()
    c['exited'] = str(here / (c['name'] + '-' + uuid.uuid4().hex + '.exited'))
    broker('start', c['name'], [PYTHON, SUPERVISOR, c['exited'], '--db', str(here / c['volume'] / 'apuq.db'),
           '--tokens', c['tokens'], '--host', '127.0.0.1', '--port', str(port)], str(here / (c['name'] + '.log')), SRC)
    c['port'] = port
    ready = pathlib.Path(c['exited'] + '.ready')
    deadline = time.monotonic() + 120  # watchdog only: the supervisor writes .ready once its SIGTERM handler is set
    while not ready.exists():
        assert time.monotonic() < deadline, 'stand-in supervisor readiness watchdog expired'
        time.sleep(0.02)
def stop(c):
    receipt = pathlib.Path(c['exited'])
    def reaped():
        try: return receipt.read_text() == 'reaped'
        except FileNotFoundError: return False
    if reaped(): return
    broker('stop', c['name'])  # the broker signals only its own child, and only while it is unreaped
    deadline = time.monotonic() + 120  # watchdog only; never evidence of shutdown
    while not reaped():
        assert time.monotonic() < deadline, 'server shutdown watchdog expired'
        time.sleep(0.05)
if a[0] == 'info': print('arm64')
elif a[0] == 'build': pathlib.Path(a[a.index('--iidfile') + 1]).write_text(IMAGE)
elif a[:2] == ['image', 'inspect']: print(json.dumps([{"Id": IMAGE, "Architecture": "arm64", "Config": {"User": "10001"}}]))
elif a[0] == 'run' and a[1] == '--rm' and 'getuid' in a[-1]: print('10001')
elif a[0] == 'run' and a[1] == '--rm' and 'st_uid' in a[-1]: print(json.dumps(OWNERS))
elif a[0] == 'run' and a[1] == '--rm' and a[-2:] == ['serve', '--help']:
    print(subprocess.run([PYTHON, '-m', 'apuq', 'serve', '--help'], cwd=SRC, capture_output=True, text=True).stdout)
elif a[:2] == ['volume', 'create']:
    (here / a[2]).mkdir(); state['volumes'].append(a[2]); save(); print(a[2])
elif a[:2] == ['run', '-d']:
    volume = next(m.split('src=')[1].split(',')[0] for m in a if m.startswith('type=volume'))
    tokens = next(m.split('src=')[1].split(',')[0] for m in a if m.startswith('type=bind') and 'dst=/etc/apuq/tokens.json' in m)
    assert a[a.index('-p') + 1] == '127.0.0.1::8080', a
    c = {'name': a[a.index('--name') + 1], 'volume': volume, 'tokens': tokens}
    start(c); state['containers'][c['name']] = c; save(); print('f' * 64)
elif a[0] == 'inspect':
    c = state['containers'][a[1]]
    print(json.dumps([{"NetworkSettings": {"Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(c['port'])}]}}}]))
elif a[0] == 'restart':
    c = state['containers'][a[1]]; stop(c); start(c); save(); print(a[1])
elif a[:2] == ['rm', '-f']:
    c = state['containers'].pop(a[2], None)
    if c: stop(c)
    save(); print(a[2])
elif a[:2] == ['volume', 'rm']:
    import shutil; shutil.rmtree(here / a[2]); state['volumes'].remove(a[2]); save(); print(a[2])
elif a[:2] == ['ps', '-aq']:
    name = a[a.index('--filter') + 1].split('^/')[1].rstrip('$')
    print('f' * 12 if name in state['containers'] else '')
elif a[:3] == ['volume', 'ls', '-q']:
    name = a[a.index('--filter') + 1].split('^')[1].rstrip('$')
    print(name if name in state['volumes'] else '')
else:
    print('unexpected docker call: ' + json.dumps(a), file=sys.stderr); raise SystemExit(99)
'''

# Owns every stand-in server for one fixture run. A child is signalled only while poll() is None: it is then
# this broker's own unreaped child, so neither its pid nor its process group can have been reused.
BROKER = '''import os, signal, subprocess, sys
from multiprocessing.connection import Listener
children = {}
def stop(proc):
    def group(sig):
        if proc.poll() is None:
            try: os.killpg(proc.pid, sig)
            except ProcessLookupError: pass
    group(signal.SIGTERM)
    try: proc.wait(timeout=120)  # watchdog only
    except subprocess.TimeoutExpired:
        group(signal.SIGKILL); proc.wait()
key = bytes.fromhex(sys.stdin.readline().strip())
try:
    with Listener(('127.0.0.1', 0), authkey=key) as listener:
        print(listener.address[1], flush=True)
        while True:
            with listener.accept() as conn:
                op, *args = conn.recv()
                if op == 'start':
                    name, argv, log, cwd = args
                    with open(log, 'a') as out:
                        children[name] = subprocess.Popen(argv, cwd=cwd, stdout=out, stderr=subprocess.STDOUT,
                                                          start_new_session=True)
                elif op == 'stop':
                    proc = children.pop(args[0], None)
                    if proc is not None: stop(proc)
                conn.send('ok')
                if op == 'shutdown': break
finally:
    for proc in children.values(): stop(proc)
'''


@pytest.fixture
def fake_docker(tmp_path):
    work = tmp_path / 'checkout'
    (work / 'tools').mkdir(parents=True)
    for name in ('m5-image-check.py', 'check-image.py'):
        shutil.copyfile(ROOT / 'tools' / name, work / 'tools' / name)  # unmodified
    shutil.copyfile(ROOT / 'Dockerfile', work / 'Dockerfile')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake = bin_dir / 'docker'
    fake.write_text(f'#!{sys.executable}\nPYTHON = {sys.executable!r}\nSRC = {str(ROOT)!r}\nIMAGE = {IMAGE!r}\n'
                    f'OWNERS = {OWNERS!r}\nSUPERVISOR = {str(ROOT / "tests/fake_apuq_server.py")!r}\n' + FAKE)
    fake.chmod(0o755)
    env = QuietEnv({**os.environ, 'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'})
    (bin_dir / 'broker.py').write_text(BROKER)
    key = secrets.token_hex(16)
    broker = subprocess.Popen([sys.executable, str(bin_dir / 'broker.py')], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    port = None
    try:
        broker.stdin.write(key + '\n')
        broker.stdin.close()
        port = int(broker.stdout.readline())
        (bin_dir / 'broker.json').write_text(json.dumps({'port': port, 'key': key}))
        yield work, bin_dir, env
    finally:
        try:
            if port is not None and broker.poll() is None:
                with Client(('127.0.0.1', port), authkey=bytes.fromhex(key)) as conn:
                    conn.send(('shutdown',))
                    conn.recv()
        finally:
            try:
                broker.wait(timeout=300)  # watchdog only
            except subprocess.TimeoutExpired:
                if broker.poll() is None:  # our own unreaped child: its pid cannot have been reused
                    broker.kill()
                broker.wait()
            broker.stdout.close()


def get(url, bearer=None, with_error=False):
    req = urllib.request.Request(url, headers={} if bearer is None else {'Authorization': 'Bearer ' + bearer})
    try:
        with urllib.request.urlopen(req, timeout=2) as response:
            if not with_error:
                return response.status
            parsed_response = httpx.Response(response.status, content=response.read())
    except urllib.error.HTTPError as error:
        if not with_error:
            return error.code
        parsed_response = httpx.Response(error.code, content=error.read())
    # Decode after the HTTPError handler so a parser failure cannot retain
    # the transport traceback and its request/header locals as its context.
    return parsed_response.status_code, response_json(parsed_response).get('error')


def test_the_stand_in_container_is_a_real_apuq_serve(fake_docker, tmp_path):
    # Known-positive for the instrument: through the stand-in, routes that exist answer as APUQ does.
    import hashlib, secrets, time
    work, bin_dir, env = fake_docker
    token = Secret(secrets.token_urlsafe(48))
    tokens = tmp_path / 'tokens.json'
    tokens.write_text(json.dumps({'version': 1, 'identities': {'m5-owner': hashlib.sha256(token.encode()).hexdigest()}}))

    def docker(*a):
        # Inside quiet_start(): a failed start otherwise renders stdlib's env_list under -l, with
        # every value of the outer env (apuq #110 CSO NIT 1).
        with quiet_start():
            return subprocess.check_output([str(bin_dir / 'docker'), *a], text=True, env=env).strip()
    docker('volume', 'create', 'kp-data')
    docker('run', '-d', '--name', 'kp', '-p', '127.0.0.1::8080', '--mount', 'type=volume,src=kp-data,dst=/data',
           '--mount', f'type=bind,src={tokens},dst=/etc/apuq/tokens.json,readonly', IMAGE)
    port = json.loads(docker('inspect', 'kp'))[0]['NetworkSettings']['Ports']['8080/tcp'][0]['HostPort']
    url = 'http://127.0.0.1:' + port
    health_deadline = time.monotonic() + float(os.environ.get('APUQ_TEST_SERVE_TIMEOUT', '120'))
    while True:
        try:
            if get(url + '/healthz') == 200:
                break
        except OSError:
            pass
        if time.monotonic() >= health_deadline:
            raise AssertionError('stand-in health readiness watchdog expired')
        time.sleep(0.05)  # probe throttle; only HTTP 200 establishes readiness
    assert get(url + '/healthz') == 200
    request_matches = (get(url + '/whoami'), get(url + '/whoami', 'deliberately-invalid'), get(url + '/whoami', token)) == (401, 401, 200)
    assert request_matches, 'authenticated request contract failed'
    request_matches = get(url + '/queues/m5-missing', token, with_error=True) == (403, 'MissingGrant')
    assert request_matches, 'authenticated request contract failed'
    request_matches = (get(url + '/queues'), get(url + '/queues', token)) == (401, 200)  # T2a now serves discovery
    assert request_matches, 'authenticated request contract failed'
    docker('rm', '-f', 'kp')
    docker('volume', 'rm', 'kp-data')
    assert docker('ps', '-aq', '--filter', 'name=^/kp$') == '' and docker('volume', 'ls', '-q', '--filter', 'name=^kp-data$') == ''


def test_m5_image_check_passes_against_a_real_apuq_serve(fake_docker):
    work, bin_dir, env = fake_docker
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, str(work / 'tools/m5-image-check.py')], cwd=work,
                                      env=env, capture_output=True, text=True, timeout=600))
    diagnostic_ok = result.returncode == 0
    assert diagnostic_ok, 'image check failed'
    verdict = json.loads((work / '.m5-image-result.json').read_text())
    assert verdict == {'image_id': IMAGE, 'architecture': 'arm64', 'uid': 10001, 'ownership': 'pass',
                       'help': 'pass', 'unauthenticated': 401, 'invalid_token': 401, 'authenticated': 200,
                       'volume_write_and_restart': 'pass', 'missing_queue': 403}
    state = json.loads((bin_dir / 'docker-state.json').read_text())
    assert state == {'containers': {}, 'volumes': []}  # the check's own cleanup ran


ROUTE_CALL = re.compile(r"""request\('([^']+)'((?:,[^()]*?)?)\)""")


def called_routes(script):
    """(method, path) for each request('<path>', ...) call: a third argument (a body) makes it a POST."""
    out = set()
    for path, rest in ROUTE_CALL.findall((ROOT / 'tools' / script).read_text()):
        args = [x for x in rest.split(',') if x.strip()]
        out.add(('POST' if len(args) >= 2 else 'GET', path.split('?')[0]))
    return out


def served(method, path):
    from apuq.http import create_app
    app = create_app(':memory:', {'0' * 64: 'x'})
    return any(method in getattr(r, 'methods', ()) and r.path_regex.match(path) for r in app.routes)


def test_route_contract_finds_the_missing_route():
    # T2a serves the former missing route; a planted nonexistent route still fails.
    assert not served('GET', '/not-a-route')
    assert served('GET', '/queues') and served('POST', '/queues') and served('GET', '/whoami')


@pytest.mark.parametrize('script', ['m5-image-check.py', 'kind-aws-check.py'])
def test_every_route_the_m5_checks_call_is_served(script):
    routes = called_routes(script)
    assert routes, f'no request() calls parsed from {script}'
    assert sorted(r for r in routes if not served(*r)) == []


@pytest.mark.parametrize('script,route,message', [
    ('m5-image-check.py', '/queues/m5-missing', 'missing queue did not refuse'),
    ('kind-aws-check.py', '/queues/known-missing', 'known missing queue accepted'),
])
@pytest.mark.parametrize('error,accepted', [('MissingGrant', True), ('RoleRefused', False)])
def test_missing_queue_probe_checks_refusal_class(script, route, message, error, accepted):
    """Execute the live probe statements without building or deploying anything."""
    import ast
    tree = ast.parse((ROOT / 'tools' / script).read_text())
    selected = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.Expr)):
            continue
        strings = {part.value for part in ast.walk(node)
                   if isinstance(part, ast.Constant) and isinstance(part.value, str)}
        if route in strings or message in strings:
            selected.append(node)
    assert selected, 'missing queue probe was not found'
    probe = ast.Module(body=sorted(selected, key=lambda node: node.lineno), type_ignores=[])
    def require(condition, diagnostic):
        if not condition:
            raise RuntimeError(diagnostic)
    namespace = {'request': lambda *args: (403, {'error': error}),
                 'require': require, 'token': None}
    if accepted:
        exec(compile(probe, script, 'exec'), namespace)
    else:
        with pytest.raises(RuntimeError, match=message):
            exec(compile(probe, script, 'exec'), namespace)

@pytest.mark.parametrize('malformed', [True, False])
@pytest.mark.parametrize('http_error', [False, True])
def test_probe_response_decode_and_later_failure_hide_locals(monkeypatch, malformed, http_error):
    import io
    import traceback
    from quiet_credentials import Secret
    marker = Secret('synthetic-probe-response-' + 'Z' * 64)
    class Reply(io.BytesIO):
        status = 403
    body = marker if malformed else json.dumps({'error': marker})
    def open_reply(*args, **kwargs):
        if http_error:
            raise urllib.error.HTTPError('http://example.invalid', 403, 'refused', {}, Reply(body.encode()))
        return Reply(body.encode())
    monkeypatch.setattr(urllib.request, 'urlopen', open_reply)
    def check():
        actual = get('http://example.invalid/queues/missing', Secret(marker), with_error=True)
        matches = actual == (403, 'MissingGrant')
        assert matches, 'wrong refusal class'
    try:
        check()
    except Exception as error:
        report = ''.join(traceback.TracebackException(type(error), error,
            error.__traceback__.tb_next, capture_locals=True).format())
    else:
        raise AssertionError('forced probe failure did not run')
    assert marker not in report, 'probe failure exposed response or bearer'
