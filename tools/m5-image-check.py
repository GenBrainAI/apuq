#!/usr/bin/env python3
"""Build and verify a fresh native M5 image; refuse build or cleanup failures."""
import sys, re
import hashlib, json, os, pathlib, secrets, subprocess, tempfile, time
import urllib.request, urllib.error

ROOT = pathlib.Path(__file__).resolve().parents[1]

def docker(*args):
    return subprocess.check_output(['docker', *args], text=True).strip()

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

(ROOT / '.m5-image-result.json').unlink(missing_ok=True)
require(docker('info', '--format', '{{.Architecture}}') in ('arm64', 'aarch64'), 'Docker engine must be native arm64')
subprocess.run([sys.executable, str(ROOT / 'tools/check-image.py')], check=True, cwd=ROOT)
with tempfile.TemporaryDirectory(prefix='.apuq-build-', dir=ROOT) as build_dir:
    iidfile = pathlib.Path(build_dir) / 'image-id'
    docker('build', '--platform', 'linux/arm64', '--iidfile', str(iidfile), str(ROOT))
    built_id = iidfile.read_text().strip()
    require(re.fullmatch(r'sha256:[0-9a-f]{64}', built_id), 'build did not return an image ID')
image = json.loads(docker('image', 'inspect', built_id))[0]
require(image['Id'] == built_id, 'inspected image differs from this build')
require(image['Architecture'] == 'arm64', 'image architecture mismatch')
require(image['Config']['User'] == '10001', 'image USER must be 10001')
require(docker('run', '--rm', '--entrypoint', '/usr/bin/python3.11', built_id, '-c', 'import os; print(os.getuid())') == '10001', 'runtime UID mismatch')
# System paths must stay root-owned; only /data belongs to the app uid.
OWNERSHIP = 'import json, os; print(json.dumps({p: os.stat(p).st_uid for p in ["/", "/etc", "/etc/apuq", "/usr", "/opt/apuq", "/data"]}))'
owners = json.loads(docker('run', '--rm', '--entrypoint', '/usr/bin/python3.11', built_id, '-c', OWNERSHIP))
root_paths = ['/', '/etc', '/etc/apuq', '/usr', '/opt/apuq']
require(all(owners.get(p) == 0 for p in root_paths),
        'system paths must be owned by uid 0: ' + json.dumps({p: owners.get(p) for p in root_paths}))
require(owners.get('/data') == 10001, '/data must be owned by uid 10001')
help_text = docker('run', '--rm', built_id, 'serve', '--help')
require('--tokens' in help_text and '--db' in help_text, 'serve help missing')
name = 'apuq-m5-' + secrets.token_hex(5)
volume = name + '-data'
token = secrets.token_urlsafe(48)  # kept in memory, never printed or put in argv
with tempfile.TemporaryDirectory(prefix='.apuq-m5-', dir='.') as temporary:
    path = pathlib.Path(temporary).resolve() / 'tokens.json'
    path.write_text(json.dumps({'version': 1, 'identities': {'m5-owner': hashlib.sha256(token.encode()).hexdigest()}}))
    path.chmod(0o444)  # hashes only; read-only bind mount readable by container UID
    docker('volume', 'create', volume)
    try:
        docker('run', '-d', '--name', name, '-p', '127.0.0.1::8080',
               '--mount', 'type=volume,src=' + volume + ',dst=/data',
               '--mount', 'type=bind,src=' + str(path) + ',dst=/etc/apuq/tokens.json,readonly',
               built_id)
        def address():
            info = json.loads(docker('inspect', name))[0]
            port = info['NetworkSettings']['Ports']['8080/tcp'][0]['HostPort']
            return 'http://127.0.0.1:' + port
        url = address()
        def request(route, bearer=None, body=None):
            headers = {} if bearer is None else {'Authorization': 'Bearer ' + bearer}
            data = None if body is None else json.dumps(body).encode()
            if data is not None:
                headers['Content-Type'] = 'application/json'
            req = urllib.request.Request(url + route, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=2) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, json.load(error)
        def ready():
            for attempt in range(60):
                try:
                    if request('/whoami')[0] == 401:
                        return
                except (OSError, urllib.error.URLError):
                    pass
                time.sleep(0.5)
            raise RuntimeError('server did not become ready')
        ready()
        require(request('/whoami')[0] == 401, 'missing token accepted')
        require(request('/whoami', 'deliberately-invalid')[0] == 401, 'invalid token accepted')
        require(request('/whoami', token)[0] == 200, 'mounted token rejected')
        require(request('/queues', token, {'name': 'm5-persistence'})[0] == 201, 'data-volume write failed')
        missing_status, missing_body = request('/queues/m5-missing', token)
        require(missing_status == 403 and missing_body.get('error') == 'MissingGrant', 'missing queue did not refuse')
        docker('restart', name)
        url = address()
        ready()
        status, body = request('/queues/m5-persistence', token)
        require(status == 200 and body['name'] == 'm5-persistence', 'queue did not persist across restart')
        verdict = {'image_id': image['Id'], 'architecture': 'arm64', 'uid': 10001, 'ownership': 'pass',
                          'help': 'pass', 'unauthenticated': 401, 'invalid_token': 401,
                          'authenticated': 200, 'volume_write_and_restart': 'pass', 'missing_queue': 403}
    finally:
        cleanup_errors = []
        for args in [('rm', '-f', name), ('volume', 'rm', volume)]:
            try:
                docker(*args)
            except subprocess.CalledProcessError:
                cleanup_errors.append(' '.join(args[:2]))
        remaining_containers = docker('ps', '-aq', '--filter', 'name=^/' + name + '$')
        remaining_volumes = docker('volume', 'ls', '-q', '--filter', 'name=^' + volume + '$')
        require(not cleanup_errors and not remaining_containers and not remaining_volumes, 'cleanup failed or leftovers remain: ' + name)
output = ROOT / '.m5-image-result.json'
output.write_text(json.dumps(verdict) + '\n')
print(json.dumps(verdict))
