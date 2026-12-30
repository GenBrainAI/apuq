#!/usr/bin/env python3
"""Run only against the explicitly created local kind-apuq-review context."""
import base64
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
IMAGE = '000000000000.dkr.ecr.us-east-1.amazonaws.com/aws-marketplace/local/apuq:1.0.0'

def kubectl(*args, data=None):
    return subprocess.check_output(['kubectl', '--context', 'kind-apuq-review', *args], input=data, text=True)

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def main():
    token = secrets.token_urlsafe(48)
    document = json.dumps({'version': 1, 'identities': {'kind-owner': hashlib.sha256(token.encode()).hexdigest()}})
    secret = json.dumps({'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': 'apuq-tokens', 'namespace': 'apuq'}, 'type': 'Opaque', 'data': {'tokens.json': base64.b64encode(document.encode()).decode()}})
    manifest = json.loads((ROOT / 'docs/examples/aws/eks.json').read_text())
    for item in manifest['items']:
        if item['kind'] == 'PersistentVolumeClaim':
            item['spec']['storageClassName'] = 'standard'
        elif item['kind'] == 'Deployment':
            container = item['spec']['template']['spec']['containers'][0]
            container['image'] = IMAGE
            container['imagePullPolicy'] = 'Never'  # only the locally loaded image
    kubectl('apply', '-f', '-', data=json.dumps(manifest['items'][0]))
    kubectl('apply', '-f', '-', data=secret)
    kubectl('apply', '-f', '-', data=json.dumps(manifest))
    kubectl('-n', 'apuq', 'rollout', 'status', 'deployment/apuq', '--timeout=120s')
    port_forward = subprocess.Popen(['kubectl', '--context', 'kind-apuq-review', '-n', 'apuq', 'port-forward', 'service/apuq', '18080:8080', '--address', '127.0.0.1'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def request(route, bearer=None):
        headers = {} if bearer is None else {'Authorization': 'Bearer ' + bearer}
        req = urllib.request.Request('http://127.0.0.1:18080' + route, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=2) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)
    try:
        for attempt in range(60):
            require(port_forward.poll() is None, 'port-forward stopped; check local port 18080')
            try:
                if request('/whoami', token) == (200, {'identity': 'kind-owner'}):
                    break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError('local service did not become ready')
        require(request('/whoami')[0] == 401, 'missing token accepted')
        require(request('/whoami', 'deliberately-invalid')[0] == 401, 'invalid token accepted')
        require(request('/whoami', token)[0] == 200, 'mounted Secret rejected')
        missing_status, missing_body = request('/queues/known-missing', token)
        require(missing_status == 403 and missing_body.get('error') == 'MissingGrant', 'known missing queue accepted')
        kubectl('-n', 'apuq', 'delete', 'secret', 'apuq-tokens')
        # Existing pods may retain projected data; force a NEW pod to test missing Secret.
        kubectl('-n', 'apuq', 'rollout', 'restart', 'deployment/apuq')
        for attempt in range(120):
            events = json.loads(kubectl('-n', 'apuq', 'get', 'events', '-o', 'json'))['items']
            failed = [e for e in events if e.get('reason') == 'FailedMount' and 'apuq-tokens' in e.get('message', '') and 'not found' in e.get('message', '')]
            pods = json.loads(kubectl('-n', 'apuq', 'get', 'pods', '-l', 'app=apuq', '-o', 'json'))['items']
            if any(p['status'].get('phase') == 'Pending' and any(e['involvedObject']['uid'] == p['metadata']['uid'] for e in failed) for p in pods):
                verdict = {'no_token': 401, 'invalid_token': 401, 'token': 200, 'known_missing': 403, 'missing_secret': 'FailedMount: apuq-tokens not found'}
                break
            time.sleep(1)
        else:
            raise RuntimeError('missing Secret did not produce FailedMount on a pending pod')
    finally:
        port_forward.terminate()
        port_forward.wait(timeout=10)
        kubectl('apply', '-f', '-', data=secret)
    kubectl('-n', 'apuq', 'rollout', 'status', 'deployment/apuq', '--timeout=120s')

    return verdict

if __name__ == '__main__':
    raise SystemExit('Use tools/m5-kind-check.py for checked cluster cleanup')
