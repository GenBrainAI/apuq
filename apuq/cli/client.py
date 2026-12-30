"""HTTP to the APUQ server named by the local record (HLD §1, §4 Target). REST only; no db reads.

P0 has one target source, the server record, checked by ``local.record_problem`` before any credential is read:
no record is exit 7, never an implicit URL (apuq #117 CSO B5). No proxy and no redirect is followed, so a bearer
or a control key goes only to the recorded loopback server. A credential is a ``secrets.Secret`` and is revealed
only inside the header call, so no frame's locals hold it (CSO B4). ``server status`` and ``server stop`` send their
credentials only over ``call_owner``: the owner-only socket in the checked 0700 local dir, which no other user can
bind, so no listener that took over the TCP port can receive them (r2 C1)."""

from __future__ import annotations

import http.client
import json
import re
import socket
import urllib.error
import urllib.request

from ..names import shown
from . import local
from .out import NO, NOT_FOUND, UNREACHABLE, CliError, exit_for_status
from .secrets import OWNER

NO_SERVER = "no APUQ server is running"
BEARER = "Authorization"
CONTROL_HEADER = "X-APUQ-Control"
SHUTDOWN_PATH = "/_apuq/local/shutdown"  # serverproc's owner-socket-only shutdown route
# SQLite permits a writer to wait 30 seconds. Queue creation must allow that
# legitimate wait plus response processing, without retrying an ambiguous write.
WRITE_TIMEOUT = 35.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a 3xx is answered as an HTTPError: never re-sent, with or without its headers


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def resolve_target() -> str:
    record = local.read_record(local.local_dir() / "server.json")
    if not record:
        raise CliError(UNREACHABLE, "there is no APUQ server to ask", NO_SERVER, ("server", "start"))
    problem = local.record_problem(record)
    if problem:
        raise CliError(NO, "the server record is refused", f"server.json {problem}", ("server", "stop"))
    return record.url


def call(url: str, path: str, token=None, method: str = "GET", timeout: float = 5.0, control=None) -> dict:
    """The JSON answer of ``method url+path``. ``token`` (bearer) and ``control`` are ``secrets.Secret``s. A refusal
    becomes a CliError by the HLD §6 table, its detail redacted; a failure is raised outside urllib's frames."""
    request = urllib.request.Request(url + path, method=method, data=b"" if method == "POST" else None)
    if token is not None:
        request.add_unredirected_header(BEARER, "Bearer " + token.reveal())
    if control is not None:
        request.add_unredirected_header(CONTROL_HEADER, control.reveal())
    failure = None
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        failure = (e.code, _detail(e))
    except (urllib.error.URLError, OSError, ValueError):
        failure = None
    del request
    if failure is None:
        raise CliError(UNREACHABLE, "the APUQ server does not answer", f"nothing answers at {shown(url, False)}",
                       ("server", "status"))
    code, detail = failure
    raise CliError(exit_for_status(code), "the APUQ server refused the request",
                   shown(detail, False) if isinstance(detail, str) else f"the server answered {shown(str(code), False)}")


def _detail(error) -> str | None:
    try:
        body = json.load(error)
    except Exception:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail if isinstance(detail, str) else None


class _OwnerConnection(http.client.HTTPConnection):
    """HTTP over the owner-only Unix socket. It never reconnects by itself and follows no redirect."""

    def __init__(self, directory, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._directory = directory

    def connect(self):
        """Connect by the short name inside the checked dir, so any APUQ_HOME length works (AF_UNIX limit)."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            with local.in_dir(self._directory):
                sock.connect(local.SOCKET_NAME)
        except (OSError, CliError):
            sock.close()
            raise OSError("the owner socket cannot be connected") from None
        self.sock = sock


def call_owner(directory, path: str, token=None, method: str = "GET", timeout: float = 5.0, control=None,
               body: dict | None = None) -> dict:
    """The JSON answer of ``method path`` over ``server.sock`` in ``directory`` (r2 C1). ``token`` and ``control``
    are ``secrets.Secret``s revealed only into the header call; ``body`` is sent as JSON; a 3xx is a refusal, never
    followed; a failure is raised outside every frame that held a credential."""
    local.check_owner_socket(directory)
    payload = b"" if body is None else json.dumps(body).encode()
    connection = _OwnerConnection(directory, timeout)
    failure = None
    try:
        connection.putrequest(method, path, skip_accept_encoding=True)
        if token is not None:
            connection.putheader(BEARER, "Bearer " + token.reveal())
        if control is not None:
            connection.putheader(CONTROL_HEADER, control.reveal())
        if body is not None:
            connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(payload)))
        connection.endheaders(payload or None)
        response = connection.getresponse()
        status = response.status
        if 200 <= status < 300:
            return json.load(response)
        failure = (status, _detail(response))
    except (OSError, ValueError, http.client.HTTPException):
        failure = None
    finally:
        connection.close()
    del connection
    if failure is None:
        raise CliError(UNREACHABLE, "the APUQ server does not answer", "nothing answers on the server socket",
                       ("server", "status"))
    code, detail = failure
    if code == 403 and isinstance(detail, str) and path != "/queues":
        missing = _owner_missing_queue(directory, token, detail)
        if missing is not None:
            raise missing
    raise CliError(exit_for_status(code), "the APUQ server refused the request",
                   shown(detail, False) if isinstance(detail, str) else f"the server answered {shown(str(code), False)}")


def _owner_missing_queue(directory, token, detail: str) -> CliError | None:
    """The server answers a missing queue like one without a grant (audit F2). For the local owner identity only,
    a refused queue that is not in the owner's OWN queue list is reported as missing: the list shows only what the
    owner already sees, so this probes nothing. Any other identity keeps the server's missing grant."""
    m = re.fullmatch(r"missing grant: \w+ on (\S+) for (\S+)", detail)
    if m is None or m.group(2) != OWNER:
        return None
    listed = call_owner(directory, "/queues", token=token).get("queues") or []
    if any(shown(q.get("name", ""), False) == m.group(1) for q in listed if isinstance(q, dict)):
        return None
    return CliError(NOT_FOUND, "the APUQ server refused the request", f"no queue named {shown(m.group(1), False)}", ("queue", "list"))


def selected_identity(identity: str):
    """Validate the live target before reading a selected local credential."""
    from . import secrets
    from .server import _live_record
    directory = local.local_dir()
    _live_record(directory)
    return directory, secrets.read_token(identity, directory)


def issue_worker(queue: str, identity: str, rights=("view", "run")) -> None:
    """Revoke earlier issues of this worker, issue its scoped bearer, and store it without returning plaintext.

    The APU worker launcher serializes worker-name allocation. A store failure revokes the new issue before
    propagating the failure; callers must never launch the worker unless this function returns successfully.
    """
    from urllib.parse import quote
    from . import secrets
    from .out import AUTH
    secrets._check_identity(identity, worker=True)
    if tuple(rights) not in (("view", "run"), ("view", "run", "write")):
        raise CliError(AUTH, "the worker rights are refused", "worker rights must be view, run (and optionally write)")
    directory, owner = selected_identity(secrets.OWNER)
    path = '/queues/' + quote(queue, safe='') + '/credentials'
    previous = call_owner(directory, path, token=owner).get('credentials')
    if not isinstance(previous, list):
        raise CliError(UNREACHABLE, "the server returned invalid credentials", "no credential list was returned")
    for row in previous:
        if row.get('identity') == identity and not row.get('revoked'):
            call_owner(directory, path + '/' + quote(row['id'], safe=''), token=owner, method='DELETE')
    issued = _issued_secret(call_owner(directory, path, token=owner, method='POST',
                                      body={'identity': identity, 'rights': list(rights)}))
    cid, token = issued
    try:
        secrets.store_worker_token(identity, token, directory)
    except CliError:
        call_owner(directory, path + '/' + quote(cid, safe=''), token=owner, method='DELETE')
        raise


def _issued_secret(answer):
    """Drop the raw response before any validation can raise and expose it through locals."""
    from .secrets import Secret
    token = Secret(answer.get('token')) if isinstance(answer, dict) else Secret(None)
    cid = answer.get('id') if isinstance(answer, dict) else None
    answer = None
    if not isinstance(cid, str) or not isinstance(token.reveal(), str):
        raise CliError(UNREACHABLE, "the server returned an invalid credential", "no credential receipt was returned")
    return cid, token
