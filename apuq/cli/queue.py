"""``queue create | list`` (HLD §3 rows ``queue create`` and ``queue list``, §5, §6; D1, D5).

Both run as the selected stored identity (owner by default) against the local server, over the owner-only socket (``client.call_owner``): P0's
one target is the local server record (HLD §4), so the owner bearer never goes over TCP. The record is checked
before the token is read (apuq #117 CSO B5). ``mixed`` is a protocol only migration derives; it is never chosen.

``queue create Q --if-not-exists`` answers a 409 by reading ``GET /queues/{Q}``: your own queue with the same
protocol is exit 0; another protocol is exit 5 naming it; a queue you cannot see (the server answers a missing queue
and one without rights with the same 403) is exit 5 ``queue Q exists or you have no rights to it``, never naming an
owner."""

from __future__ import annotations

import sys
from urllib.parse import quote

from ..names import shown
from . import client, local, secrets
from .out import AUTH, CONFLICT, NOT_FOUND, UNREACHABLE, CliError, _cell, note, redact, render

CREATABLE = ("goals", "conversation")  # PROTOCOLS minus 'mixed' (apuq/core.py), which migration alone derives
COLUMNS = ("name", "owner", "protocol", "my_rights")
REFUSAL_COLUMNS = ("seq", "at", "op", "identity", "code", "reason")
REFUSAL_PAGE = 100  # GET /queues/{Q}/refusals limit per request; the server's own maximum is larger
REFUSAL_PAGES = 1000  # at most this many pages (100 000 rows) in one listing


def create_args(parser) -> None:
    parser.add_argument("queue", metavar="Q", help="the new queue's name")
    parser.add_argument("--protocol", choices=CREATABLE, default="goals",
                        help="goals (default) or conversation")
    parser.add_argument("--if-not-exists", action="store_true",
                        help="exit 0 when you already own Q with the same protocol")


def list_args(parser) -> None:
    parser.add_argument("-q", "--quiet", action="store_true", help="print queue names only")


def refusals_args(parser) -> None:
    parser.add_argument("queue", metavar="Q", help="a queue you own")
    parser.add_argument("-q", "--quiet", action="store_true", help="print sequence numbers only")


def _owner():
    """The local dir and the owner token, read only after the server record is checked (apuq #117 CSO B5)."""
    from .server import _live_record
    directory = local.local_dir()
    _live_record(directory)
    return directory, secrets.read_token(secrets.OWNER, directory)


def create(args) -> int:
    directory, token = _selected(args)
    name = args.queue
    try:
        client.call_owner(directory, "/queues", token=token, method="POST",
                          body={"name": name, "protocol": args.protocol}, timeout=client.WRITE_TIMEOUT)
    except CliError as e:
        if e.code != CONFLICT:
            raise
        if not args.if_not_exists:
            raise CliError(CONFLICT, "the queue was not created", e.because,
                           ("queue", "create", name, "--protocol", args.protocol, "--if-not-exists")) from None
        _check_existing(directory, token, name, args.protocol)
        note(f"queue {shown(name, False)} already exists with protocol {shown(args.protocol, False)}")
        return 0
    note(f"created queue {shown(name, False)} with protocol {shown(args.protocol, False)}")
    return 0


def _check_existing(directory, token, name: str, protocol: str) -> None:
    """--if-not-exists after a 409: exit 0 only for your own queue with the same protocol."""
    blind = CliError(CONFLICT, "the queue was not created",
                     f"queue {shown(name, False)} exists or you have no rights to it",
                     ("queue", "list"))
    try:
        queue = client.call_owner(directory, "/queues/" + quote(name, safe=""), token=token)
    except CliError as e:
        if e.code in (AUTH, NOT_FOUND):  # 403 or 404: never say which, never name an owner
            raise blind from None
        raise
    me = client.call_owner(directory, "/whoami", token=token).get("identity")
    if not isinstance(queue, dict) or queue.get("owner") != me or not local.valid_identity(me):
        raise blind
    if queue.get("protocol") != protocol:
        raise CliError(CONFLICT, "the queue was not created",
                       f"queue {shown(name, False)} exists with protocol {shown(_protocol(queue), False)}, "
                       f"not {shown(protocol, False)}", ("queue", "list"))


def _protocol(queue: dict) -> str:
    value = queue.get("protocol")
    return value if value in (*CREATABLE, "mixed") else "(unknown)"


def _rights(value) -> list:
    """A queue's my_rights: missing is none; anything but a list of strings is a malformed answer, exit 7 as a 5xx is
    (CSO NIT-Q2 on ab0b1225: [1] raised an uncaught TypeError, "view" printed v,i,e,w)."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(r, str) for r in value):
        raise CliError(UNREACHABLE, "the server answered a malformed queue list",
                       "a queue's my_rights is not a list of names", ("server", "status"))
    return value


def list_(args) -> int:
    directory, token = _selected(args)
    answer = client.call_owner(directory, "/queues", token=token)
    queues = answer.get("queues") if isinstance(answer, dict) else None
    if not isinstance(queues, list):
        # a malformed answer is a server fault: exit 7, as a 5xx is (out.exit_for_status; CSO NIT-3 on Q-T2b)
        raise CliError(UNREACHABLE, "the server answered no queue list", "GET /queues returned no queues field",
                       ("server", "status"))
    rows = [{"name": q.get("name"), "owner": q.get("owner"), "protocol": q.get("protocol"),
             "my_rights": ",".join(_rights(q.get("my_rights"))) or "-"} for q in queues if isinstance(q, dict)]
    if not rows and not args.quiet:
        note("no queues")
        return 0
    render(rows, COLUMNS, "ids" if args.quiet else "table", sys.stdout)
    return 0


def _refusal_row(row) -> dict:
    keys = ("seq", "at", "identity", "op", "code", "reason")
    if (not isinstance(row, dict) or type(row.get("seq")) is not int or type(row.get("code")) is not int
            or any(not isinstance(row.get(k), str) for k in ("at", "identity", "op", "reason"))):
        raise CliError(UNREACHABLE, "the server answered a malformed refusal list",
                       "a refusal row lacks seq, at, identity, op, code or reason", ("server", "status"))
    return {k: redact(_cell(row[k])) for k in keys}


def refusals(args) -> int:
    """``queue refusals Q``: every refusal row recorded on Q, oldest first (GET /queues/{Q}/refusals, owner only).
    A stale worker's heartbeat or commit shows here as op heartbeat/commit, code 409 (J15 GAP-5)."""
    directory, token = _selected(args)
    rows, after = [], 0
    for _ in range(REFUSAL_PAGES):
        answer = client.call_owner(directory, "/queues/" + quote(args.queue, safe="")
                                   + f"/refusals?after={after}&limit={REFUSAL_PAGE}", token=token)
        page = answer.get("refusals") if isinstance(answer, dict) else None
        if not isinstance(page, list):
            raise CliError(UNREACHABLE, "the server answered no refusal list",
                           "GET refusals returned no refusals field", ("server", "status"))
        checked = [_refusal_row(row) for row in page]
        rows.extend(checked)
        if len(page) < REFUSAL_PAGE:
            break
        after = page[-1]["seq"]
    else:
        note(f"showing the first {len(rows)} refusals")
    if not rows and not args.quiet:
        note("no refusals")
        return 0
    render(rows, REFUSAL_COLUMNS, "ids" if args.quiet else "table", sys.stdout)
    return 0


def _selected(args):
    identity = getattr(args, "identity", secrets.OWNER)
    if identity == secrets.OWNER:
        return _owner()
    return client.selected_identity(identity)
