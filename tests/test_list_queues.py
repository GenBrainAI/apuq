"""G101 T2a G04: discover only queues held by the authenticated identity."""
import hashlib
from quiet_credentials import Credentials, Secret, response_json
import secrets

import pytest
from fastapi.testclient import TestClient

from apuq.http import create_app
from apuq.model import RIGHTS


@pytest.fixture
def directory(tmp_path):
    tokens = Credentials({name: Secret(secrets.token_urlsafe(48)) for name in ("owner-a", "owner-b", "outsider", "type/instance")})
    registry = {hashlib.sha256(token.encode()).hexdigest(): name for name, token in tokens.items()}
    with TestClient(create_app(str(tmp_path / "queues.db"), registry)) as client:
        headers = Credentials({name: Credentials({"Authorization": f"Bearer {token}"}) for name, token in tokens.items()})
        for name, owner in (("a1", "owner-a"), ("a2", "owner-a"), ("b1", "owner-b")):
            response = client.post("/queues", json={"name": name}, headers=headers[owner])
            queue_check_ok = (response.status_code == 201)
            assert queue_check_ok, 'queue contract failed'
        response = client.post("/queues/b1/grants", json={"principal": "owner-a", "right": "view"},
                               headers=headers["owner-b"])
        queue_check_ok = (response.status_code == 201)
        assert queue_check_ok, 'queue contract failed'
        yield client, headers


def listed(client, headers):
    response = client.get("/queues", headers=headers)
    queue_check_ok = (response.status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    body = Credentials(response_json(response))
    queue_check_ok = (isinstance(body["queues"], list))
    assert queue_check_ok, 'queue contract failed'
    rows = Credentials({q["name"]: q for q in body["queues"]})
    queue_check_ok = (len(rows) == len(body["queues"]))
    assert queue_check_ok, 'queue contract failed'
    return rows


def test_list_queues_owned_and_granted(directory):
    client, headers = directory
    a = listed(client, headers["owner-a"])
    queue_check_ok = (set(a) == {"a1", "a2", "b1"})
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (a["a1"]["owner"] == a["a2"]["owner"] == "owner-a")
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (a["b1"]["owner"] == "owner-b")
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (all(q["protocol"] == "goals" for q in a.values()))
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (a["a1"]["my_rights"] == a["a2"]["my_rights"] == sorted(RIGHTS))
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (a["b1"]["my_rights"] == ["view"])
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (set(listed(client, headers["owner-b"])) == {"b1"})
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (listed(client, headers["outsider"]) == {})
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.get("/queues").status_code == 401)
    assert queue_check_ok, 'queue contract failed'
    response = client.delete("/queues/b1/grants/owner-a/view", headers=headers["owner-b"])
    queue_check_ok = (response.status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (set(listed(client, headers["owner-a"])) == {"a1", "a2"})
    assert queue_check_ok, 'queue contract failed'


def test_list_queues_scoped_identity_and_revocation(directory):
    client, headers = directory
    issued = client.post("/queues/a1/credentials", headers=headers["owner-a"],
                         json={"identity": "worker/1", "rights": ["view", "run"]})
    queue_check_ok = (issued.status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    credential = Credentials(response_json(issued))
    scoped = Credentials({"Authorization": f"Bearer {credential['token']}"})
    # Even live grants on another queue cannot exceed the credential's queue ceiling.
    for queue, owner in (("a2", "owner-a"), ("b1", "owner-b")):
        response = client.post(f"/queues/{queue}/grants", headers=headers[owner],
                               json={"principal": "worker/1", "right": "view"})
        queue_check_ok = (response.status_code == 201)
        assert queue_check_ok, 'queue contract failed'
    response = client.post("/queues/a1/grants", headers=headers["owner-a"],
                           json={"principal": "worker/1", "right": "write"})
    queue_check_ok = (response.status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    rows = listed(client, scoped)
    queue_check_ok = (set(rows) == {"a1"})
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (rows["a1"]["owner"] == "owner-a")
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (rows["a1"]["protocol"] == "goals")
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (rows["a1"]["my_rights"] == ["run", "view"])
    assert queue_check_ok, 'queue contract failed'
    # All live rights removed: the still-valid credential must not disclose a queue.
    for right in ("view", "run", "write"):
        response = client.delete(f"/queues/a1/grants/worker/1/{right}", headers=headers["owner-a"])
        queue_check_ok = (response.status_code == 200)
        assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (listed(client, scoped) == {})
    assert queue_check_ok, 'queue contract failed'
    response = client.delete(f"/queues/a1/credentials/{credential['id']}", headers=headers["owner-a"])
    queue_check_ok = (response.status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.get("/queues", headers=scoped).status_code == 401)
    assert queue_check_ok, 'queue contract failed'


def test_scoped_rights_assertion_rejects_write_leak(directory, monkeypatch):
    import sys
    original = listed
    altered = []
    def with_leak(client, headers):
        rows = original(client, headers)
        queue_check_ok = (rows['a1']['my_rights'] == ['run', 'view'])
        assert queue_check_ok, 'queue contract failed'
        rows['a1']['my_rights'].append('write')
        altered.append('a1')
        return rows
    monkeypatch.setattr(sys.modules[__name__], 'listed', with_leak)
    with pytest.raises(AssertionError):
        test_list_queues_scoped_identity_and_revocation(directory)
    queue_check_ok = (altered == ['a1'])
    assert queue_check_ok, 'queue contract failed'


def test_type_derived_rights_do_not_discover_queues_without_grant(directory):
    from conftest import acc
    client, headers = directory
    created = client.post('/queues', json={'name': 'typed', 'apu_type': 'type'}, headers=headers['owner-b'])
    queue_check_ok = (created.status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (listed(client, headers['type/instance']) == {})
    assert queue_check_ok, 'queue contract failed'
    goal = {'goal': 'type-derived write remains usable', 'acceptance': acc()}
    queue_check_ok = (client.post('/queues/typed/goals', json=goal, headers=headers['type/instance']).status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    grant = client.post('/queues/typed/grants', json={'principal': 'type/instance', 'right': 'view'}, headers=headers['owner-b'])
    queue_check_ok = (grant.status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (set(listed(client, headers['type/instance'])) == {'typed'})
    assert queue_check_ok, 'queue contract failed'
    revoked = client.delete('/queues/typed/grants/type/instance/view', headers=headers['owner-b'])
    queue_check_ok = (revoked.status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (listed(client, headers['type/instance']) == {})
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.post('/queues/typed/goals', json=goal, headers=headers['type/instance']).status_code == 201)
    assert queue_check_ok, 'queue contract failed'


def test_scoped_type_identity_needs_live_discovery_grant(directory):
    client, headers = directory
    queue_check_ok = (client.post('/queues', json={'name': 'typed', 'apu_type': 'type'}, headers=headers['owner-b']).status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    issued = client.post('/queues/typed/credentials', json={'identity': 'type/scoped', 'rights': ['view']}, headers=headers['owner-b'])
    queue_check_ok = (issued.status_code == 201)
    assert queue_check_ok, 'queue contract failed'
    scoped = Credentials({'Authorization': 'Bearer ' + response_json(issued)['token']})
    queue_check_ok = (listed(client, scoped)['typed']['my_rights'] == ['view'])
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (client.delete('/queues/typed/grants/type/scoped/view', headers=headers['owner-b']).status_code == 200)
    assert queue_check_ok, 'queue contract failed'
    queue_check_ok = (listed(client, scoped) == {})
    assert queue_check_ok, 'queue contract failed'
