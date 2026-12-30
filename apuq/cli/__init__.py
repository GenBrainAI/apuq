"""``apuq serve --db <path> --tokens <file> [--host H] [--port P]``: the queue over HTTP.

Also the G101 command tree (``apuq server start|stop|status``, apuq/cli/tree.py); the old commands
(serve, refusals, mcp, hash-token) keep their argparse code here unchanged until P1 (HLD §1, §5)."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import sqlite3

from .. import __version__
from ..bearer import TOKENS_ENV, TOKEN_PATTERN, load_tokens, authenticate_token, Unauthorized
from ..model import MAX_RESULT_BYTES
from ..tokens import with_identity
from ..names import IDENTITY_RULE, TOKEN_RUN, identity_problem, shown


# The old commands keep their argparse code, and their no-echo refusal, until P1 (HLD §1, §5): they take token
# files and stdin tokens, so a misplaced value of any length is never printed back (test_hashed_tokens).
LEGACY = ("serve", "refusals", "mcp", "hash-token")


class _QuietParser(argparse.ArgumentParser):
    """Names no argument value at all: the server child's internal parser (CSO #117 checklist), never a user's."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "apuq: invalid arguments; use --help; supply tokens only on stdin\n")


class _Parser(_QuietParser):
    """The user-facing parser: an argparse refusal names its values, with every token-shaped run replaced, then
    ``try: <cmd> --help`` and, for an unknown command, ``did you mean`` (HLD §6 "Parser errors", T9/G03, G04)."""

    def error(self, message):
        if getattr(self, "quiet", False):
            return super().error(message)  # an old command (LEGACY): names no value until P1 (HLD §1)
        from .out import emit, parser_error, shown_value
        # A-T9 CSO N2: the one other argparse message that quotes a raw value (`-q=VALUE` on a flag).
        explicit = re.fullmatch(r"(argument \S+: ignored explicit argument )('.*'|\".*\")", message, re.S)
        if explicit:
            import ast
            try:  # ceo CSO N2 (115c388): a quoted run that is no literal is never shown
                message = explicit.group(1) + shown_value(ast.literal_eval(explicit.group(2)))
            except Exception:  # secrev r7 NIT1: also RecursionError/MemoryError on a deep run
                message = explicit.group(1) + "'[redacted]'"
        choices = [name for action in self._actions if isinstance(action, argparse._SubParsersAction)
                   for name in action.choices]
        emit(parser_error(self.prog, message, choices), self.prog.split()[0])
        self.exit(2)

    def _check_value(self, action, value):
        # A-T9 CSO N2: argparse names an invalid choice with %r and no cap; show it through shown_value (capped at
        # 128, a credential or token run replaced, N1) in argparse's own words, which parser_error's did-you-mean reads.
        if action.choices is not None and value not in action.choices:
            from .out import secret_option, shown_value
            secret = any(secret_option(o) for o in action.option_strings)
            choices = ", ".join(map(repr, action.choices))
            raise argparse.ArgumentError(action, f"invalid choice: {shown_value(str(value), secret)} (choose from {choices})")

    def _get_value(self, action, arg_string):
        # A-T9 CSO N2: an invalid typed value, capped and redacted the same way; an ArgumentTypeError's own text,
        # which argparse prints unquoted, is never shown (Q-T9 peer NIT 1).
        try:
            return super()._get_value(action, arg_string)
        except argparse.ArgumentError:
            from .out import secret_option, shown_value
            secret = any(secret_option(o) for o in action.option_strings)
            # Peer NIT 2: argparse's own names for int and float, never a private callable name (_lines).
            kind = {int: "int ", float: "float "}.get(action.type, "")
            raise argparse.ArgumentError(action, f"invalid {kind}value: {shown_value(arg_string, secret)}") from None

    def parse_known_args(self, args=None, namespace=None):
        # Peer B1: the outermost parse records the values masked_argv hides (a secret option's value, a credential
        # shape) so shown_value hides them in every message, whichever action took them; nested parses reuse it.
        from .out import _HIDDEN, hidden_values
        if _HIDDEN.get() is not None:
            return super().parse_known_args(args, namespace)
        words = list(sys.argv[1:] if args is None else args)
        token = _HIDDEN.set(hidden_values(words))
        try:
            return super().parse_known_args(words, namespace)
        finally:
            _HIDDEN.reset(token)

    def parse_args(self, args=None, namespace=None):
        # Extra words are refused by the root parser after the subcommand parsed; name the deepest command in the
        # try: line (``apuq queue list --help``), not the root.
        namespace, extras = self.parse_known_args(args, namespace)
        if extras and getattr(namespace, "command", None) in LEGACY:
            super().error("unrecognized arguments")  # the old commands keep their no-echo refusal until P1
        if extras:
            command = getattr(namespace, "_command", None)
            if command is not None:
                path = " ".join(w for w in (namespace._prog, command.noun, command.verb) if w)
            elif isinstance(getattr(namespace, "command", None), str):
                path = f"{self.prog} {namespace.command}"
            else:
                path = self.prog
            from .out import emit, masked_argv, parser_error, redact
            # Q-T9 CSO B1: raw argv, so credentials (A-T9 N1) and token runs redacted first (T9 e2), then shown():
            # no newline, capped (N2).
            words = " ".join(masked_argv(extras))
            emit(parser_error(path, "unrecognized arguments: " + shown(redact(words), False)), self.prog)
            self.exit(2)
        return namespace


class _PrintVersion(argparse.Action):
    """``--version``. argparse's own version action prints through the parser's formatter, and ours (help.py)
    shows only help pages, so the version was silently left out."""

    def __call__(self, parser, namespace, values, option_string=None):
        print(__version__)
        parser.exit(0)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="apuq")
    parser.add_argument("--version", action=_PrintVersion, nargs=0, help="show program's version number and exit")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="serve a queue store over HTTP")
    serve.add_argument("--db", required=True, help="SQLite file holding the queues")
    serve.add_argument("--tokens", default=None,
                       help=f"v1 hashed token JSON file (default: ${TOKENS_ENV})")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--require-claim-generation", action="store_true",
                       help="refuse worker moves that omit claim_generation (release N+1 default)")
    serve.add_argument("--max-result-bytes", type=int, default=MAX_RESULT_BYTES,
                       help=f"largest goal result accepted, in bytes (default {MAX_RESULT_BYTES})")
    refusals = sub.add_parser("refusals", help="read queue refusal rows as owner; bearer token on stdin")
    refusals.add_argument("--db", required=True)
    refusals.add_argument("--tokens", required=True)
    refusals.add_argument("--queue", required=True)
    refusals.add_argument("--after", type=int, default=0)
    refusals.add_argument("--limit", type=int, default=100)
    serve.add_argument("--mcp", action="store_true", help="also serve authenticated MCP at /mcp/; requires apuq[mcp]")
    mcp = sub.add_parser("mcp", help="local grant-scoped MCP server over stdio")
    mcp.add_argument("--db", required=True, help="owner-managed local SQLite queue store")
    mcp.add_argument("--tokens", required=True, help="owner-managed v1 hashed token registry")
    mcp.add_argument("--token-file", required=True, help="private caller bearer file; never put the token in argv")
    hash_token = sub.add_parser("hash-token", help="read a token from stdin; emit a v1 hashed token file")
    hash_token.add_argument("--identity", required=True)
    hash_token.add_argument("--tokens", help="existing v1 file to extend or rotate (output goes to stdout)")
    for name in LEGACY:
        sub.choices[name].quiet = True
    from . import tree
    tree.mount(sub, prog="apuq", shortcuts=False)  # the shortcuts are apu-only (PRD §3)
    from .help import configure_root
    parser.description = "APUQ: manage local queues and read agent outcomes."
    configure_root(parser, {})
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "_command", None) is not None:
        from . import tree
        return tree.dispatch(args)

    if args.command == "hash-token":
        try:
            if identity_problem(args.identity):  # names.py: the same rule as issue, grant and the refusal log
                raise ValueError(f"identity must be {IDENTITY_RULE}: {shown(args.identity)}")
            token = sys.stdin.read(4099).removesuffix("\n").removesuffix("\r")
            if not TOKEN_PATTERN.fullmatch(token):
                raise ValueError("token must contain 48 to 4096 ASCII letters, digits, '_' or '-' (optional final newline)")
            tokens = load_tokens(args.tokens) if args.tokens else {}
            identities = with_identity(tokens, args.identity, token)
            print(json.dumps({"version": 1, "identities": identities}, sort_keys=True))
        except (OSError, ValueError) as e:
            detail = "cannot read token input or file" if isinstance(e, (OSError, UnicodeError)) else str(e)
            print(f"apuq hash-token: {detail}", file=sys.stderr)
            return 2
        return 0

    if args.command == "refusals":
        from ..core import APUQ
        from ..errors import APUQError
        from ..store import SQLiteStore
        store = None
        try:
            token = sys.stdin.read(4099).removesuffix("\n").removesuffix("\r")
            actor = authenticate_token(token, load_tokens(args.tokens))
            store = SQLiteStore(args.db, read_only=True)
            rows = APUQ(store).refusal_rows(actor, args.queue, args.after, args.limit)
            print(json.dumps({"queue": args.queue, "refusals": rows}))
            return 0
        except (OSError, ValueError, Unauthorized, APUQError, sqlite3.Error):
            print("apuq refusals: authentication, owner access or store read refused", file=sys.stderr)
            return 2
        finally:
            if store is not None:
                store.close()
    if args.command == "mcp":
        try:
            from ..mcp_server import run
        except ImportError:
            print("apuq mcp: install apuq[mcp]", file=sys.stderr)
            return 2
        return run(args.db, args.tokens, args.token_file)

    import uvicorn

    from ..http import create_app

    try:
        tokens = load_tokens(args.tokens)
    except (OSError, ValueError) as e:
        detail = "cannot read tokens file" if isinstance(e, OSError) else str(e)
        print(f"apuq serve: {detail}", file=sys.stderr)
        return 2
    if args.mcp:
        if args.host not in {"127.0.0.1", "::1", "localhost"}:
            print("apuq serve: stage-1 MCP requires a loopback host", file=sys.stderr)
            return 2
        try:
            import mcp  # noqa: F401
        except ImportError:
            print("apuq serve: install apuq[mcp]", file=sys.stderr)
            return 2
    if args.max_result_bytes < 1:
        print("apuq serve: --max-result-bytes must be at least 1", file=sys.stderr)
        return 2
    app = create_app(args.db, tokens, enable_mcp=args.mcp, max_result_bytes=args.max_result_bytes,
                     require_claim_generation=args.require_claim_generation)
    uvicorn.run(app, host=args.host, port=args.port, log_config=serve_log_config())
    return 0



class NoTokenInAccessLog(logging.Filter):
    """uvicorn's access log prints the request line, so a token in a URL (GET /goals/<token>:1) reached stdout
    (task-a4bb6493). A 48+ run of token characters in any argument, after percent-decoding, becomes [redacted]; an
    argument that held a run is then fully re-encoded, and an argument without one is logged as before.
    exc_info (a traceback) is NOT scrubbed: the filter sees only msg and args. Non-str args pass through unscrubbed;
    today that is only the trace-level scope dict, unreachable because `serve` has no --log-level (apuq #97 CSO r3 NIT 2).
    A run encoded deeper than the 5-round decode bound fails closed as [unloggable] (CSO r3 B1); on that path every
    arg except an int is replaced, and any int is kept, converted to a plain int (secrev N4, #103 CSO N2). It sits on
    both uvicorn handlers: a refused websocket upgrade logs its path through uvicorn.error on the default handler
    (apuq #97 CSO r1 B1)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple):
                # uvicorn's AccessFormatter reads record.args by position, so keep the tuple, scrubbed.
                record.args = tuple(_without_token(a) if isinstance(a, str) else a for a in record.args)
                if isinstance(record.msg, str):
                    # Format strings in record.msg are constants of uvicorn, so the %s -> %25s re-encode and its
                    # "not all arguments converted" error cannot be reached (apuq #97 CSO r3 NIT 1).
                    record.msg = _without_token(record.msg)
            else:
                # Any other shape (a mapping, a single object): scrub the rendered message and drop the args.
                record.msg, record.args = _without_token(record.getMessage()), ()
        except Exception:
            # Fail closed: a record we cannot scrub is logged without its content. Keep the arg count (uvicorn's
            # AccessFormatter reads args by position, and args=() makes it raise a logging error; apuq #97 CSO r2 NIT 1).
            if isinstance(record.args, tuple):
                # Only an int survives (the %d status), converted to a plain int so an int subclass such as
                # HTTPStatus.OK still formats; int.__int__, so a subclass's own __int__ or __str__ never runs and
                # cannot raise a token out of filter() (#103 CSO N1). The real type decides, not isinstance, which
                # reads a.__class__ that an object can fake (#103 r2 CSO NIT 1). Any other arg, str or not, may
                # render a token: bytes, a list, or an object whose str() holds one (apuq #97 secrev N4, #101 NIT 1).
                record.args = tuple(int.__int__(a) if issubclass(type(a), int) else "[unloggable]"
                                    for a in record.args)
                if isinstance(record.msg, str) and TOKEN_RUN.search(record.msg):
                    # The replacement has no placeholders, so drop the args too (apuq #101 CSO NIT 3).
                    record.msg, record.args = "[unloggable record]", ()
            else:
                record.msg, record.args = "[unloggable record]", ()
        return True


def _without_token(text: str) -> str:
    from urllib.parse import unquote
    # Decode to a fixed point, at most 5 rounds, so %2541... (double-encoded) is still seen (apuq #97 CSO r1 NIT,
    # r2 NIT 2). Never stop early on a plain run: an encoded run elsewhere in the text would stay encoded (r2 B1).
    decoded = text
    for _ in range(5):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    else:
        # The bound ran out: if one more round would still change the text, a run may hide below it, so fail closed.
        # Keep the bound: an unbounded decode costs CPU on every request (apuq #97 CSO r3 B1).
        if unquote(decoded) != decoded:
            return "[unloggable]"
    if not TOKEN_RUN.search(decoded):
        return text
    # Re-encode after the substitution: the decoded text may hold a newline or quote from the URL (%0A, %22), and
    # writing it raw would forge a log line (secrev REVISE da057282 B1). Only printable ASCII other than " and %
    # is written as itself.
    return re.sub(r'[^\x21-\x7e]|["%]', lambda m: "".join(f"%{b:02X}" for b in m.group().encode()),
                  TOKEN_RUN.sub("[redacted]", decoded))


def serve_log_config() -> dict:
    """uvicorn's own logging config with NoTokenInAccessLog on the access AND default handlers.

    Any future flag that changes the log config (a --log-config, --access-log, a JSON formatter) must keep this
    filter on every handler that can print a request path (apuq #97 CSO r1 NIT). The filter passes non-str args
    through; a --log-level (trace logs the scope dict) needs them scrubbed first (apuq #97 CSO r3 NIT 2)."""
    import copy
    from uvicorn.config import LOGGING_CONFIG
    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["no_token"] = {"()": NoTokenInAccessLog}
    for handler in ("access", "default"):
        config["handlers"][handler].setdefault("filters", []).append("no_token")
    return config
