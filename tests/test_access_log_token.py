"""`apuq serve` must not write a token carried in a URL to its log (task-a4bb6493; apuq #96 CSO r1 NIT 1).

uvicorn's default access log prints the request line, so GET /goals/<token>:1 or /queues/<token> wrote the token
to the server's stdout. The control shows that an ordinary request is still logged.
"""

from __future__ import annotations

import hashlib
import http
import json
import os
import secrets
import subprocess
import sys
import time

import pytest

from conftest import OWNER, _free_port
from quiet_env import QuietEnv, quiet_start

BEARER = "Ab" * 32                          # 64 token characters
SEEN = BEARER[:48]                          # any 48-run of it is the leak


def _websocket_upgrade(port: int, path: str) -> None:
    import socket
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        s.recv(4096)


@pytest.fixture
def served_output(tmp_path):
    import httpx

    token = secrets.token_urlsafe(48)
    (tmp_path / "tokens.json").write_text(json.dumps(
        {"version": 1, "identities": {OWNER: hashlib.sha256(token.encode()).hexdigest()}}))
    port = _free_port()
    with quiet_start():
        proc = subprocess.Popen(
            [sys.executable, "-m", "apuq", "serve", "--db", str(tmp_path / "apuq.db"),
             "--tokens", str(tmp_path / "tokens.json"), "--host", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=QuietEnv({**os.environ, "PYTHONUNBUFFERED": "1"}))
    url = f"http://127.0.0.1:{port}"

    def run(paths):
        try:
            deadline = time.monotonic() + float(os.environ.get("APUQ_TEST_SERVE_TIMEOUT", "120"))
            while True:
                assert proc.poll() is None, "apuq serve exited before readiness"
                try:
                    if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                assert time.monotonic() < deadline, "apuq serve did not answer /healthz"
                time.sleep(0.1)
            with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
                for p in paths:
                    if p.startswith("WS "):
                        _websocket_upgrade(port, p[3:])
                    else:
                        c.get(p)
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)
        output = proc.stdout.read().decode()
        proc.stdout.close()
        return output

    return run


def test_access_log_does_not_write_a_token_from_the_url(served_output):
    out = served_output([f"/goals/{BEARER}:1", f"/queues/{BEARER}", f"/queues/Q/refusals?after={BEARER}",
                         "/queues/Q"])
    assert SEEN not in out, "the server log holds a 48-run from a request URL"
    assert '"GET /queues/Q HTTP/1.1"' in out, "control: an ordinary request line is no longer logged"
    assert '"GET /queues/[redacted] HTTP/1.1" 403' in out, "the redacted request line is not logged"


def test_control_access_log_still_writes_an_ordinary_request(served_output):
    out = served_output(["/queues/Q", "/queues/zz"])
    assert '"GET /queues/Q HTTP/1.1"' in out and '"GET /queues/zz HTTP/1.1"' in out, out[-400:]


FORGED = "%0A1.2.3.4:5%20-%20%22GET%20/FORGED%20HTTP/1.1%22%20200"


def test_access_log_redaction_does_not_decode_a_forged_line(served_output):
    """secrev REVISE da057282 B1: the redacted line must stay encoded, so %0A / %22 beside a token run cannot
    become a real newline or quote in the log."""
    out = served_output([f"/queues/{BEARER}{FORGED}", f"/queues/Q{FORGED}"])
    assert SEEN not in out, "the server log holds a 48-run from a request URL"
    assert not any(line.startswith("1.2.3.4") for line in out.splitlines()), "a forged access line was logged"
    assert '"GET /FORGED' not in out, "a decoded quote from the URL reached the log"
    assert "/queues/Q%0A1.2.3.4" in out, "control: a %0A with no token run is no longer logged encoded"


def test_websocket_upgrade_log_does_not_write_a_token(served_output):
    """apuq #97 CSO r1 B1: uvicorn logs a refused websocket upgrade through uvicorn.error on the default handler,
    with the path whole, so the filter must sit there too."""
    out = served_output([f"WS /ws/{BEARER}", f"WS /ws/{BEARER}{FORGED}", "WS /ws/plain"])
    assert SEEN not in out, "the server log holds a 48-run from a websocket path"
    assert not any(line.startswith("1.2.3.4") for line in out.splitlines()), "a forged line was logged"
    assert "/ws/plain" in out, "control: an ordinary websocket line is no longer logged"


OTHER = "Kl" * 32                           # a second 64-run, sent percent-encoded
OTHER_ENC = "".join(f"%{ord(c):02X}" for c in OTHER)


def _fully_decoded(out: str) -> str:
    from urllib.parse import unquote
    for _ in range(3):
        out = unquote(out)
    return out


def test_a_plain_run_does_not_stop_the_decode_of_an_encoded_run(served_output):
    """apuq #97 CSO r2 B1 / secrev 20186: the decode loop stopped at the first plain run, so a percent-encoded run
    in the same line stayed encoded (and gained a %25 layer). Both orders, HTTP and websocket."""
    out = served_output([f"/queues/{BEARER}?after={OTHER_ENC}", f"/x/{OTHER_ENC}/{BEARER}",
                         f"WS /ws/{BEARER}/{OTHER_ENC}", f"WS /ws/{OTHER_ENC}/{BEARER}"])
    deep = _fully_decoded(out)
    assert SEEN not in deep and OTHER[:48] not in deep, "a 48-run is left in the log after decoding it 3 times"
    assert "%2541" not in out, "an encoded run was double-encoded instead of redacted"
    assert '"GET /queues/[redacted]?after=[redacted] HTTP/1.1"' in out, "the redacted request line is not logged"


def test_fail_closed_keeps_the_arg_count():
    """apuq #97 CSO r2 NIT 1: on fail-closed each str arg becomes [unloggable] and the tuple keeps its length, so
    uvicorn's AccessFormatter (which reads args by position) does not raise a logging error."""
    import logging
    from unittest import mock

    from apuq import cli
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", f"/queues/{BEARER}", "1.1", 200), None)
    with mock.patch.object(cli, "_without_token", side_effect=ValueError("boom")):
        assert cli.NoTokenInAccessLog().filter(record) is True
    assert record.args == ("[unloggable]",) * 4 + (200,)
    assert SEEN not in record.getMessage()


def _encoded(text: str, depth: int) -> str:
    for _ in range(depth):
        text = "".join(f"%{ord(c):02X}" for c in text) if not text.startswith("%") else text.replace("%", "%25")
    return text


def _decoded_10(text: str) -> str:
    from urllib.parse import unquote
    for _ in range(10):
        text = unquote(text)
    return text


@pytest.mark.parametrize("depth", [6, 7])
def test_a_run_encoded_past_the_decode_bound_fails_closed(served_output, depth):
    """apuq #97 CSO r3 B1: when the 5-round decode bound runs out before the fixed point, the line must fail closed.
    A 6x run alone was logged unchanged, and beside a plain run it came out 2x. HTTP and websocket, with and
    without a plain run; the control line is still logged."""
    deep = _encoded(OTHER, depth)
    out = served_output([f"/queues/Q?after={deep}", f"/queues/{BEARER}?after={deep}", f"/x/{deep}",
                         f"WS /ws/{deep}", f"WS /ws/{BEARER}/{deep}", "/queues/Q"])
    left = _decoded_10(out)
    assert SEEN not in left and OTHER[:48] not in left, "a 48-run is left in the log after decoding it 10 times"
    assert '"GET /queues/Q HTTP/1.1"' in out, "control: an ordinary request line is no longer logged"


@pytest.mark.parametrize("depth", [6, 7])
@pytest.mark.parametrize("plain", ["", f"/{BEARER}"], ids=["alone", "beside-plain"])
def test_without_token_fails_closed_past_the_decode_bound(depth, plain):
    """apuq #97 CSO r3 B1, at the function: past the bound the text is replaced, never returned part-decoded."""
    from apuq import cli
    got = cli._without_token(f"/queues{plain}?after={_encoded(OTHER, depth)}")
    assert OTHER[:48] not in _decoded_10(got) and SEEN not in _decoded_10(got), "a run survives past the bound"


class _Holds:
    """An arg whose str() is a token run: a non-str arg the fail-closed path must not render (apuq #97 secrev N4)."""

    def __str__(self) -> str:
        return f"/queues/{BEARER}"


class _RaisingInt(int):
    """An int subclass whose own __int__ and __index__ raise with a token: fail-closed must call neither
    (apuq #103 CSO N1, #103 r2 NIT 2)."""

    def __int__(self) -> int:
        raise ValueError(f"/queues/{BEARER}")

    def __index__(self) -> int:
        raise ValueError(f"/queues/{BEARER}")


@pytest.mark.parametrize("status", [200, http.HTTPStatus.OK, _RaisingInt(200)],
                         ids=["int", "int-subclass", "int-subclass-raising-int"])
@pytest.mark.parametrize("arg", [f"/queues/{BEARER}".encode(), _Holds(), [f"/queues/{BEARER}"], 3.5],
                         ids=["bytes", "object", "list", "float"])
def test_fail_closed_does_not_render_a_non_str_arg(arg, status):
    """apuq #97 secrev N4: on fail-closed a non-str arg passed through, so bytes or an object whose str() is a token
    reached the log. Every arg except an int becomes [unloggable]; the int status stays, as uvicorn's %d needs it."""
    import logging
    from unittest import mock

    from apuq import cli
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", arg, "1.1", status), None)
    with mock.patch.object(cli, "_without_token", side_effect=ValueError("boom")):
        assert cli.NoTokenInAccessLog().filter(record) is True
    assert record.args[2] == "[unloggable]", "a non-str arg passed the fail-closed path unchanged"
    assert record.args[4] == 200 and type(record.args[4]) is int, "the status must stay a plain int for uvicorn's %d"
    assert SEEN not in record.getMessage()


def test_fail_closed_record_with_a_token_in_msg_still_renders():
    """apuq #101 CSO NIT 3: when the fail-closed path replaces msg with [unloggable record] it kept the args, so
    getMessage raised "not all arguments converted" and the logging error path printed the record instead."""
    import logging
    from unittest import mock

    from apuq import cli
    record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, f"/queues/{BEARER} %s", ("x",), None)
    with mock.patch.object(cli, "_without_token", side_effect=ValueError("boom")):
        assert cli.NoTokenInAccessLog().filter(record) is True
    assert record.getMessage() == "[unloggable record]", "the replaced record does not render on its own"
