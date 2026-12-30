"""``server start | stop | status`` (HLD §4, §8).

``server stop`` signals no process: it sends the per-instance control key from the 0600 record over the owner-only
socket, and the server ends itself (apuq #117 CSO B1, r2 C1). ``status`` sends the owner bearer only over that
socket too. Start, stop and stale-record cleanup hold the lifecycle lock, so a second start waits for the first and
cannot change the owner token while it runs (CSO B7). ``start`` binds the port before it touches the owner token,
and a failed digest write puts the previous token back (r2 C5). Every command checks the platform first: on Windows
nothing is read or written (CSO B8)."""

from __future__ import annotations

import errno
import os
import signal
import socket
import subprocess
import sys
import time

from .. import tokens as tokens_file
from ..model import LEASE_SECONDS
from ..names import shown
from . import client, local, secrets
from .client import SHUTDOWN_PATH  # not from serverproc: that module loads FastAPI
from .out import CONFLICT, NO, UNREACHABLE, USAGE, CliError, note

DEFAULT_PORT = 8787
START_WAIT = 15.0
STOP_WAIT = 20.0
START_REAP_WAIT = 5.0  # SIGTERM to SIGKILL for a child whose start failed (task-0826e6e4)
LEASE_RANGE = (60, 3600)  # --lease-seconds bounds; the server's default is model.LEASE_SECONDS (600)


def start_args(parser) -> None:
    parser.add_argument("--detach", action="store_true", help="run the server in the background and return")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"loopback port (default {DEFAULT_PORT})")
    parser.add_argument("--reset-owner", action="store_true",
                        help="make a new owner token and digest (the server must be stopped)")
    parser.add_argument("--lease-seconds", type=int, default=None, metavar="N",
                        help=f"how long a claim lasts without a heartbeat, {LEASE_RANGE[0]} to {LEASE_RANGE[1]} "
                             f"(default {LEASE_SECONDS}); a claim not renewed in time goes back to the queue")


def no_args(parser) -> None:
    pass


def _posix_only() -> None:
    if sys.platform == "win32":
        raise CliError(NO, "server commands are not built for Windows yet",
                       "the server lock and stop rule need POSIX lockf, which Windows lacks",
                       "run the APUQ server on macOS or Linux in P0")


def _running(directory) -> bool:
    lock = directory / "server.lock"
    return os.path.lexists(lock) and local.lock_held(lock, private=False)


def _reserve(port: int) -> socket.socket:
    """The bound, listening TCP socket the child will serve (passed as ``--fd``), taken before the owner token
    changes, so a busy port rotates nothing (r2 C5)."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn binds: TIME_WAIT is not busy
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(2048)
    except OSError as e:
        sock.close()
        if e.errno == errno.EADDRINUSE:
            raise CliError(CONFLICT, "the server did not start", f"port {shown(str(port), False)} is in use",
                           ("server", "start", "--detach", "--port", str(port % 65535 + 1))) from None
        raise CliError(NO, "the server did not start", f"port {shown(str(port), False)} cannot be bound",
                       ("server", "start", "--help")) from None
    return sock


def start(args) -> int:
    _posix_only()
    if not 0 < args.port < 65536:
        raise CliError(USAGE, "the port is invalid", "--port must be 1 to 65535", ("server", "start", "--help"))
    lease = getattr(args, "lease_seconds", None)
    if lease is not None and not LEASE_RANGE[0] <= lease <= LEASE_RANGE[1]:
        raise CliError(USAGE, "the lease is invalid", f"--lease-seconds must be {LEASE_RANGE[0]} to {LEASE_RANGE[1]}",
                       ("server", "start", "--help"))
    directory = local.local_dir(create=True)
    log = directory / "server.log"
    with local.lifecycle(directory):
        if _running(directory):
            if args.reset_owner:
                raise CliError(CONFLICT, "the owner token was not reset",
                               "the APUQ server is running, and it loads the token digests only at start",
                               ("server", "stop"))
            if lease is not None:
                raise CliError(CONFLICT, "the lease was not changed",
                               "the APUQ server is running, and it takes --lease-seconds only at start",
                               ("server", "stop"))
            note("an APUQ server is already running")
            _print_status(sys.stderr)
            return 0
        log_fd = local.open_private_append(log)
        listener = None
        try:
            listener = _reserve(args.port)
            _store_owner(directory, args.reset_owner)
            fd = listener.fileno()
            command = [sys.executable, "-m", "apuq.cli.serverproc", "--port", str(args.port), "--fd", str(fd),
                       "--prog", args._prog]
            if lease is not None:
                command += ["--lease-seconds", str(lease)]
            if args.detach:
                proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log_fd, stderr=subprocess.STDOUT,
                                        start_new_session=True, close_fds=True, pass_fds=(fd,))
            else:
                proc = subprocess.Popen(command, close_fds=True, pass_fds=(fd,))
        finally:
            os.close(log_fd)
            if listener is not None:
                listener.close()  # the child holds its own copy
        try:
            _wait_published(directory, proc, log)
        except BaseException:
            if proc.returncode is None:  # detached too: a child left running here has no owner (task-0826e6e4)
                _reap(directory, proc)
            raise
    if args.detach:
        _print_status(sys.stdout)
        return 0
    try:
        return proc.wait()
    except KeyboardInterrupt:
        if proc.returncode is None:
            proc.send_signal(signal.SIGTERM)
        proc.wait()
        return 130


def _store_owner(directory, reset: bool) -> None:
    """Keep the owner token (keychain or file) first, then write its digest; the token stays a Secret (CSO B4).
    The token and its digest change as a pair: if the digest cannot be written, the previous token is put back
    (r2 C5), so the store never pairs a new token with the old digest."""
    path = directory / "tokens.json"
    try:
        known = tokens_file.read_identities(path)
    except (OSError, ValueError):
        raise CliError(NO, "the tokens file cannot be read", f"{shown(str(path))} is not a v1 tokens file",
                       ("server", "start", "--reset-owner")) from None
    previous = secrets.previous_owner(directory)
    token, failed = None, False
    try:
        token = secrets.owner_token(reset=reset, digest_exists=secrets.OWNER in known.values(), directory=directory)
    except CliError:
        raise
    except Exception:
        failed = True
    if failed:  # raised here, outside the frame that held the token (CSO B4); the token write is temp + rename
        raise CliError(NO, "the owner token was not stored", "the owner token cannot be written; the previous "
                       "owner token is kept", ("server", "start"))
    try:
        identities = tokens_file.with_identity(known, secrets.OWNER, token.reveal())
        clash = False
    except ValueError:
        clash = True
    if clash:
        secrets.restore_owner(previous, directory)  # a clash is refused before any digest write
        raise CliError(CONFLICT, "the owner token was not stored", "that token already names another identity",
                       ("server", "start", "--reset-owner"))
    if identities == {name: d for d, name in known.items()}:
        return
    failed = False
    try:
        tokens_file.write_identities(path, identities)  # only after the token is stored (HLD §4)
    except Exception:
        failed = True
    if failed:
        if secrets.restore_owner(previous, directory):
            raise CliError(NO, "the owner token was not stored", f"{shown(str(path))} cannot be written; the "
                           "previous owner token is kept", ("server", "start"))
        # The token and its digest live in two stores, so no order makes the pair atomic. The next start repairs it:
        # it keeps the stored token and writes that token's digest before any server runs (r2 C5, re-read D3).
        raise CliError(NO, "the owner token and its digest differ",
                       f"{shown(str(path))} cannot be written and the previous owner token could not be put back; "
                       "no server runs until the next `apuq server start` writes the stored token's digest",
                       ("server", "start"))


def _reap(directory, proc) -> None:
    """Stop and reap the one child this start spawned and holds, after its start failed: SIGTERM, then SIGKILL
    after START_REAP_WAIT. Signals go to that Popen only, never a group, 0 or -1. A record it published is
    removed only when it names this child, under the lifecycle lock the caller holds."""
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=START_REAP_WAIT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    path = directory / "server.json"
    try:
        record = local.read_record(path)
    except CliError:
        record = None
    if record is not None and record.pid == proc.pid:
        local.remove_if_instance(path, record.instance)


def _wait_published(directory, proc, log) -> None:
    """Wait until the child holds the lock, has published its record and answers /healthz."""
    deadline = time.monotonic() + START_WAIT
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            raise CliError(CONFLICT if code == CONFLICT else UNREACHABLE, "the server did not start",
                           f"the server process exited with {shown(str(code), False)}; its log is {shown(str(log))}",
                           ("server", "status"))
        try:
            record = local.read_record(directory / "server.json")
        except CliError:
            record = None
        if record and record.pid == proc.pid and not local.record_problem(record):
            try:
                client.call_owner(directory, "/healthz", timeout=1)
                return
            except CliError:
                pass
        time.sleep(0.1)
    raise CliError(UNREACHABLE, "the server did not answer in time",
                   f"/healthz did not answer within {int(START_WAIT)} s; its log is {shown(str(log))}",
                   ("server", "status"))


def _live_record(directory) -> local.ServerRecord:
    """The record of the running server, checked before any credential is read (CSO B5): the lock is held, the
    record is one serverproc writes, and its pid is the lock holder's. No record, or a free lock, is exit 7, and
    a stale record is removed under the lifecycle lock."""
    record_path = directory / "server.json"
    record = local.read_record(record_path)
    if record is None:
        raise CliError(UNREACHABLE, "no APUQ server answers", client.NO_SERVER, ("server", "start"))
    if not _running(directory):
        with local.lifecycle(directory):
            if not _running(directory):
                stale = local.read_record(record_path)
                if stale is not None and stale.instance == record.instance:
                    local.remove(record_path)
        raise CliError(UNREACHABLE, "no APUQ server answers", client.NO_SERVER, ("server", "start"))
    problem = local.record_problem(record)
    owner = local.read_lock_owner(directory / "server.lock", private=False)
    if problem is None and (owner is None or owner[0] != record.pid):
        problem = "its pid is not the server lock holder"
    if problem:
        raise CliError(NO, "the server record is refused", f"server.json {problem}", ("server", "stop"))
    return record


def _print_status(stream) -> None:
    directory = local.local_dir()
    record = _live_record(directory)
    client.call_owner(directory, "/healthz")
    identity = client.call_owner(directory, "/whoami", token=secrets.read_token(secrets.OWNER, directory)).get(
        "identity")
    if not local.valid_identity(identity):
        raise CliError(NO, "the server answered an invalid identity", "/whoami returned a name the identity rule "
                       "refuses", ("server", "stop"))
    print(f"url: {record.url}\npid: {record.pid}\nversion: {shown(str(record.version), False)}\n"
          f"identity: {identity}", file=stream)


def status(args) -> int:
    _posix_only()
    _print_status(sys.stdout)
    return 0


def stop(args) -> int:
    _posix_only()
    directory = local.local_dir()
    if not os.path.lexists(directory):
        # Never started here: no local dir, so no server and no lifecycle lock to take (task-f02323ef). Stop is
        # idempotent: the same answer as a local dir with no server running, and nothing is created.
        note(f"{client.NO_SERVER}; nothing to stop")
        return 0
    record_path, lock = directory / "server.json", directory / "server.lock"
    with local.lifecycle(directory):
        record = local.read_record(record_path)
        if not _running(directory):
            if record is not None:
                local.remove_if_instance(record_path, record.instance)
            note(f"{client.NO_SERVER}; nothing to stop")
            return 0
        if record is None:
            raise CliError(NO, "the server was not stopped", "the server lock is held but there is no server record",
                           ("server", "status"))
        record = _live_record(directory)
        client.call_owner(directory, SHUTDOWN_PATH, method="POST", control=record.control)
        deadline = time.monotonic() + STOP_WAIT
        while local.lock_held(lock, private=False):
            if time.monotonic() > deadline:
                raise CliError(NO, "the server did not stop",
                               f"server.lock is still held after {int(STOP_WAIT)} s", ("server", "status"))
            time.sleep(0.1)
        local.remove_if_instance(record_path, record.instance)
    note("the APUQ server stopped")
    return 0
