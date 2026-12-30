"""G028: stdin provisioning, hash-only configuration and real-server authentication."""
import hashlib
import json
import secrets
import subprocess
import sys

import pytest

from apuq.http import create_app, load_tokens
from conftest import HTTP_IDENTITIES


def hash_cli(token, identity, *extra):
    return subprocess.run([sys.executable, '-m', 'apuq', 'hash-token', '--identity', identity, *extra],
                          input=token + '\n', text=True, capture_output=True)


def test_stdin_cli_extends_and_rotates_hash_only_file(tmp_path):
    first, second, replacement = [secrets.token_urlsafe(48) for _ in range(3)]
    path = tmp_path / 'tokens.json'
    result = hash_cli(first, 'alice')
    response_matches = result.returncode == 0 and result.stderr == ''
    assert response_matches, 'unexpected command or HTTP response'
    credential_absent = first not in result.stdout
    assert credential_absent, 'credential found in output or store'
    path.write_text(result.stdout)
    request_matches = load_tokens(str(path)) == {hashlib.sha256(first.encode()).hexdigest(): 'alice'}
    assert request_matches, 'authenticated request contract failed'
    result = hash_cli(second, 'bob', '--tokens', str(path))
    response_matches = result.returncode == 0 and result.stderr == ''
    assert response_matches, 'unexpected command or HTTP response'
    credential_absent = first not in result.stdout and second not in result.stdout
    assert credential_absent, 'credential found in output or store'
    path.write_text(result.stdout)
    result = hash_cli(replacement, 'alice', '--tokens', str(path))
    response_matches = result.returncode == 0 and result.stderr == ''
    assert response_matches, 'unexpected command or HTTP response'
    assert all(token not in result.stdout for token in (first, second, replacement))
    path.write_text(result.stdout)
    request_matches = load_tokens(str(path)) == {
        hashlib.sha256(replacement.encode()).hexdigest(): 'alice',
        hashlib.sha256(second.encode()).hexdigest(): 'bob'}
    assert request_matches, 'authenticated request contract failed'
    refused = hash_cli(second, 'charlie', '--tokens', str(path))
    response_matches = refused.returncode == 2 and refused.stdout == ''
    assert response_matches, 'unexpected command or HTTP response'
    credential_absent = second not in refused.stderr
    assert credential_absent, 'credential found in output or store'
    response_matches = 'another identity' in refused.stderr
    assert response_matches, 'unexpected command or HTTP response'


@pytest.mark.parametrize('token', ['x' * 47, 'x' * 4097, 'x' * 48 + '\nextra',
                                   'x' * 4096 + '\r\nextra', 'é' * 48, 'x ' * 48])
def test_bad_stdin_is_refused_without_echo(token):
    result = hash_cli(token, 'alice')
    response_matches = result.returncode == 2 and result.stdout == ''
    assert response_matches, 'unexpected command or HTTP response'
    credential_absent = token not in result.stderr
    assert credential_absent, 'credential found in output or store'
    response_matches = 'token must contain' in result.stderr
    assert response_matches, 'unexpected command or HTTP response'


def test_argument_errors_do_not_echo_misplaced_input():
    # Synthetic test marker only; real token values must never be supplied via argv.
    marker = 'test-only-misplaced-value'
    result = subprocess.run([sys.executable, '-m', 'apuq', 'hash-token', '--identity', 'alice',
                             '--token', marker], text=True, capture_output=True, input='')
    credential_absent = result.returncode == 2 and marker not in result.stderr
    assert credential_absent, 'credential found in output or store'
    response_matches = result.stdout == ''
    assert response_matches, 'unexpected command or HTTP response'


def test_plaintext_file_refused_by_serve_without_disclosure(tmp_path):
    token = secrets.token_urlsafe(48)
    path = tmp_path / 'legacy.json'
    path.write_text(json.dumps({token: 'alice'}))
    result = subprocess.run([sys.executable, '-m', 'apuq', 'serve', '--db', str(tmp_path / 'q.db'),
                             '--tokens', str(path)], text=True, capture_output=True, timeout=30)
    assert result.returncode == 2
    response_matches = 'plaintext maps are refused' in result.stderr
    assert response_matches, 'unexpected command or HTTP response'
    credential_absent = token not in result.stdout + result.stderr
    assert credential_absent, 'credential found in output or store'
    assert not (tmp_path / 'q.db').exists()


@pytest.mark.parametrize('content', [
    '{not json', '[]', '{}', '{"version":true,"identities":{"a":"' + '0' * 64 + '"}}',
    '{"version":2,"identities":{}}', '{"version":1,"identities":[]}',
    '{"version":1,"identities":{}}',
    json.dumps({'version': 1, 'identities': {'a': 'not-a-digest'}}),
    json.dumps({'version': 1, 'identities': {'a': 'A' * 64}}),
    json.dumps({'version': 1, 'identities': {'a': ['0' * 64]}}),
    json.dumps({'version': 1, 'identities': {' ': '0' * 64}}),
    json.dumps({'version': 1, 'identities': {'a': '0' * 64, 'b': '0' * 64}}),
    '{"version":1,"version":1,"identities":{}}',
    '{"version":1,"identities":{"a":"' + '0' * 64 + '","a":"' + '1' * 64 + '"}}',
])
def test_invalid_files_fail_closed(tmp_path, content):
    path = tmp_path / 'tokens.json'
    path.write_text(content)
    with pytest.raises(ValueError):
        load_tokens(str(path))


def test_invalid_encoding_and_json_errors_are_sanitized(tmp_path):
    marker = secrets.token_urlsafe(48)
    path = tmp_path / 'tokens.json'
    for payload in (marker.encode() + b'\xff', ('{"' + marker).encode()):
        path.write_bytes(payload)
        with pytest.raises(ValueError) as error:
            load_tokens(str(path))
        credential_absent = marker not in str(error.value)
        assert credential_absent, 'credential found in output or store'
        response_matches = str(error.value) == 'invalid tokens file: expected UTF-8 JSON'
        assert response_matches, 'unexpected command or HTTP response'


def test_app_constructor_refuses_plaintext_mapping():
    with pytest.raises(ValueError, match='invalid token hashes'):
        create_app(':memory:', {'short-plaintext-test-token': 'alice'})


def test_real_server_accepts_each_token_refuses_file_and_digests(server):
    # This fixture launches apuq serve with a hash-only file, not an in-process app.
    for identity in HTTP_IDENTITIES:
        with server.client(identity) as client:
            response = client.get('/whoami')
            assert response.status_code == 200
            response_matches = response.json() == {'identity': identity}
            assert response_matches, 'unexpected command or HTTP response'
            credential_absent = server.token[identity] not in response.text
            assert credential_absent, 'credential found in output or store'
    contents = server.token_file_contents
    stored = json.loads(contents)['identities']
    assert all(token not in contents for token in server.token.values())
    for value in [contents, *stored.values(), secrets.token_urlsafe(48)]:
        with server.client(token=value) as client:
            response = client.get('/whoami')
            assert response.status_code == 401
            response_matches = response.json()['detail'] == 'unknown bearer token'
            assert response_matches, 'unexpected command or HTTP response'
            credential_absent = value not in response.text
            assert credential_absent, 'credential found in output or store'
    # Positive control after refusals: a real credential still works.
    with server.client(HTTP_IDENTITIES[0]) as client:
        assert client.get('/whoami').status_code == 200
