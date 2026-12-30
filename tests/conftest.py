"""Shared fixtures. Identities are plain strings; ``type/n`` names an APU instance."""

from __future__ import annotations

from importlib.util import find_spec

import pytest

from apuq import APUQ, FakeClock, SQLiteStore

@pytest.fixture(autouse=True)
def pip_cache_in_tmp(tmp_path, monkeypatch):
    """pip's cache goes to the test's tmp_path, never ~/.cache/pip (tests/test_install_clean.py runs pip;
    a child process a test starts inherits it). See tests/test_suite_never_writes_home_pip_cache.py."""
    monkeypatch.setenv("PIP_CACHE_DIR", str(tmp_path / "pip-cache"))


def pytest_sessionstart(session):
    if find_spec("yaml") is None:
        raise pytest.UsageError(
            "APUQ tests require the test extra: python -m pip install -e '.[test]'"
        )


OWNER = "owner-q"
WORKER = "w/1"
VERIFIER = "verifier-v"


def acc(check: str = "run the acceptance") -> list[dict]:
    return [{"check": check}, {"check": "the known-negative is refused", "known_negative": True}]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "apuq.db")


@pytest.fixture
def q(db, clock) -> APUQ:
    """A queue service with queue Q owned by OWNER, worked by APU type ``w``."""
    s = APUQ(SQLiteStore(db), clock=clock)
    s.create_queue("Q", OWNER, domain="test", apu_type="w")
    s.grant(OWNER, "Q", VERIFIER, "verify")
    return s


def in_testing(q: APUQ, worker: str = WORKER, **fields) -> str:
    g = q.add_goal(OWNER, "Q", "a visible outcome", acceptance=acc(), **fields)
    q.claim(worker, g.ref)
    q.evidence(worker, g.ref, {"sha": "abc123"})
    return g.ref


# HTTP (G006): a real `apuq serve` process on a free port, reached over the network with httpx.

OUTSIDER = "principal-p"
# the served goals queue (G014): its owner and the two CEOs it grants write to
MAINTAINER, AGENT_CEO, PEER_CEO = "maintainer", "agent-ceo", "peer-ceo"
HTTP_IDENTITIES = (OWNER, "w/1", "w/2", VERIFIER, OUTSIDER, MAINTAINER, AGENT_CEO, PEER_CEO)


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, url: str, tokens: dict[str, str]):
        self.url = url
        self.token = {identity: token for token, identity in tokens.items()}

    def client(self, identity: str | None = None, token: str | None = None):
        """An httpx client for ``identity`` (its own bearer token), or with a raw ``token``."""
        import httpx

        token = token or (self.token[identity] if identity else None)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.Client(base_url=self.url, headers=headers, timeout=30)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import hashlib
    import json
    import os
    import secrets
    import subprocess
    import sys
    import time

    import httpx

    d = tmp_path_factory.mktemp("http")
    tokens = {secrets.token_urlsafe(48): identity for identity in HTTP_IDENTITIES}
    document = {"version": 1, "identities": {
        identity: hashlib.sha256(token.encode()).hexdigest() for token, identity in tokens.items()}}
    (d / "tokens.json").write_text(json.dumps(document))
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "apuq", "serve", "--db", str(d / "apuq.db"),
         "--tokens", str(d / "tokens.json"), "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    try:
        # Startup took 11.8 s on a loaded verifier host (load 24); 20 s was flaky there.
        start_timeout = float(os.environ.get("APUQ_TEST_SERVE_TIMEOUT", "120"))
        deadline = time.monotonic() + start_timeout
        while True:
            if proc.poll() is not None:
                raise RuntimeError("apuq serve exited before readiness")
            try:
                if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(f"apuq serve did not answer /healthz within {start_timeout:g} s")
            time.sleep(0.1)
        server = Server(url, tokens)
        server.db = str(d / "apuq.db")
        server.token_file_contents = (d / "tokens.json").read_text()
        yield server
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(10)
        output = proc.stdout.read().decode()
        proc.stdout.close()
        assert all(token not in output for token in tokens), "server log exposed a bearer token"


def http_queue(server: Server, name: str, apu_type: str = "w", protocol: str = "goals") -> None:
    """Create queue ``name`` owned by OWNER over HTTP, with VERIFIER holding verify."""
    with server.client(OWNER) as c:
        assert c.post("/queues", json={"name": name, "domain": "test", "apu_type": apu_type, "protocol": protocol}
                      ).status_code == 201
        assert c.post(f"/queues/{name}/grants", json={"principal": VERIFIER, "right": "verify"}
                      ).status_code == 201


def http_goal(server: Server, queue: str, actor: str = OWNER, **fields):
    with server.client(actor) as c:
        return c.post(f"/queues/{queue}/goals",
                      json={"goal": "a visible outcome", "acceptance": acc(), **fields})
