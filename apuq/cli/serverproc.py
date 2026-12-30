"""The APUQ server process: ``python -m apuq.cli.serverproc --port P [--fd N]`` (a module, not a CLI verb; HLD §8).

It takes ``server.lock`` for its life and gets its TCP listener before anything is published: the one ``server
start`` bound and passed as ``--fd`` (bound before the owner token could change, r2 C5), or one it binds itself. It
binds the owner-only socket ``server.sock``, makes a per-instance id and a 48-character control key, and only then
writes ``server.json`` (url, pid, db, tokens path, version, instance, control; mode 0600 in the owner-only local dir;
r2 C1, C4). It serves ``create_app`` with uvicorn on both sockets. ``server stop`` never signals a pid: it sends the
control key over ``server.sock`` to ``/_apuq/local/shutdown``, which answers only on that socket, and this process
ends itself within ``DRAIN`` seconds even with a request in flight (apuq #117 CSO B1, r2 C8). On the way out it
removes the record and the socket only while they are still its own (CSO B7). A held lock is exit 5."""

from __future__ import annotations

import errno
import hmac
import os
import secrets as _random
import socket
import sys
import threading
import time

from fastapi import Request  # module level: the route annotation is a string under __future__ annotations
from fastapi.responses import JSONResponse

from .. import __version__
from . import local
from .client import CONTROL_HEADER, SHUTDOWN_PATH
from .out import CONFLICT, NO, USAGE, CliError, emit
from .secrets import Secret

DRAIN = 5  # seconds a shutdown waits for requests in flight; below server.STOP_WAIT (r2 C8)
FORCE = DRAIN + 3  # after this, the process ends even if a worker thread is still inside a write (re-read D1)
CLEANUP_WAIT = 2  # how long the forced end waits for a cleanup the main thread is already running (CSO r4 NIT 1)
_hard_exit = os._exit


class _Once:
    """Run ``fn`` once, by the main thread or the deadline timer, whichever is first. A caller that finds it already
    running waits up to ``wait`` seconds for it to finish, so the forced end never cuts a cleanup in half and leaves
    server.json or server.sock behind (CSO r4 NIT 1 on #117)."""

    def __init__(self, fn):
        self._fn, self._lock, self._done = fn, threading.Lock(), threading.Event()

    def __call__(self, wait: float = 0.0) -> None:
        if self._lock.acquire(blocking=False):
            try:
                self._fn()
            finally:
                self._done.set()
        elif wait:
            self._done.wait(wait)


def _flush() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001 - a closed or broken stream must not stop the forced end
            pass


def _end_after(seconds: float, cleanup) -> None:
    """A daemon timer: ``seconds`` after an authorized shutdown, remove this instance's record and socket and end
    the process. Uvicorn's drain cancels only asyncio tasks; a sync route runs in a worker thread that nothing can
    cancel, and such a thread (a write waiting on SQLite, say) would otherwise keep server.lock past the CLI's wait.
    An open SQLite transaction is rolled back by SQLite itself when the process ends."""
    def fire():
        time.sleep(seconds)
        try:
            cleanup(wait=CLEANUP_WAIT)
        except BaseException as e:  # noqa: BLE001 - the process ends either way; say why its files may remain
            try:
                sys.stderr.write(f"apuq: the shutdown cleanup failed ({type(e).__name__}); "
                                 "server.json or server.sock may remain until the next start\n")
            except Exception:  # noqa: BLE001 - a broken stderr must not stop the forced end
                pass
        finally:
            _flush()  # os._exit skips the interpreter's flush; keep server.log's last lines (CSO r4 NIT 2)
            _hard_exit(0)
    threading.Thread(target=fire, name="apuq-shutdown-deadline", daemon=True).start()


def _on_owner_socket(request) -> bool:
    """True when the request came over the Unix socket. uvicorn gives every TCP connection a client
    ``(host, port)`` and a server ``(host, port)``. A Unix connection has no client address, and its server is
    ``(path, None)`` with asyncio but None under uvloop (ceo 23:2xZ), so only the TCP shape is tested."""
    client, server = request.scope.get("client"), request.scope.get("server")
    tcp_server = isinstance(server, (tuple, list)) and len(server) == 2 and isinstance(server[1], int)
    return client is None and not tcp_server


def add_shutdown_route(app, control: Secret, stop) -> None:
    """``POST /_apuq/local/shutdown`` over ``server.sock`` with header ``X-APUQ-Control: <key>``: compare_digest
    with this instance's key, then ``stop()``. A TCP caller, or a wrong key, gets the same 403 and nothing changes.
    The key is never logged (the access log prints only the request line)."""
    @app.post(SHUTDOWN_PATH, include_in_schema=False)
    def shutdown(request: Request):
        given = request.headers.get(CONTROL_HEADER, "").encode("ascii", "replace")
        if not hmac.compare_digest(given, control.reveal().encode("ascii")) or not _on_owner_socket(request):
            return JSONResponse({"detail": "refused", "error": "Forbidden"}, status_code=403)
        stop()
        return {"status": "stopping"}


def _listener(host: str, port: int, fd: int | None) -> socket.socket:
    if fd is not None:
        return socket.socket(fileno=fd)
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as e:
        sock.close()
        busy = e.errno == errno.EADDRINUSE
        raise CliError(CONFLICT if busy else NO, "the server did not start",
                       "its port is in use" if busy else "its port cannot be bound", ("server", "status")) from None
    sock.listen(2048)
    return sock


def main(argv: list[str] | None = None) -> int:
    from . import _QuietParser  # names no rejected value (pre-relay checklist: unredacted argparse errors)

    parser = _QuietParser(prog="apuq.cli.serverproc")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--fd", type=int, default=None)
    parser.add_argument("--prog", default="apuq")
    parser.add_argument("--lease-seconds", type=int, default=None)
    args = parser.parse_args(argv)
    from .server import LEASE_RANGE  # re-checked here too: this module can be run without `server start`
    if args.lease_seconds is not None and not LEASE_RANGE[0] <= args.lease_seconds <= LEASE_RANGE[1]:
        emit(CliError(USAGE, "the lease is invalid", f"--lease-seconds must be {LEASE_RANGE[0]} to {LEASE_RANGE[1]}",
                      ("server", "start", "--help")), args.prog)
        return USAGE
    host = "127.0.0.1"
    sockets: list[socket.socket] = []
    owner_inode = None
    try:
        directory = local.local_dir()
        local.take_lock(directory / "server.lock", "the APUQ server", private=False)
        sockets.append(_listener(host, args.port, args.fd))
        owner, owner_inode = local.bind_owner_socket(directory)
        sockets.append(owner)
    except CliError as e:
        for sock in sockets:
            sock.close()
        emit(e, args.prog)
        return e.code
    import uvicorn  # lazily, as `apuq serve` does (tests replace sys.modules['uvicorn'])

    from ..http import create_app, load_tokens
    from . import serve_log_config
    tokens_path, db_path, record_path = directory / "tokens.json", directory / "apuq.db", directory / "server.json"
    instance, control = _random.token_hex(16), Secret(_random.token_urlsafe(36))  # 48 characters (r2 C4)
    record = local.ServerRecord(url=f"http://{host}:{args.port}", pid=os.getpid(), db=str(db_path),
                                tokens=str(tokens_path), version=__version__, instance=instance, control=control)
    def remove() -> None:
        local.remove_if_instance(record_path, instance)
        local.remove_owner_socket(directory, owner_inode)
    cleanup = _Once(remove)  # once, by the main thread or the deadline timer, whichever is first

    try:
        options = {} if args.lease_seconds is None else {"lease_seconds": args.lease_seconds}
        app = create_app(str(db_path), load_tokens(str(tokens_path)), **options)
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=args.port, log_config=serve_log_config(),
                                               timeout_graceful_shutdown=DRAIN))

        def stop() -> None:
            server.should_exit = True
            _end_after(FORCE, cleanup)

        add_shutdown_route(app, control, stop)
        local.publish_record(record_path, record)  # after both sockets are bound (r2 C1)
        server.run(sockets=sockets)
    except CliError as e:
        emit(e, args.prog)
        return e.code
    finally:
        for sock in sockets:
            sock.close()
        cleanup(wait=CLEANUP_WAIT)  # if the deadline timer is mid-cleanup, let it finish (CSO NIT 1 on 79ce9aa2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
