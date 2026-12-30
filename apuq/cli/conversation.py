"""``conversation start | say`` (G101 J15 GAP-2 and GAP-3; board seeds/team-apu/2026-12-08-j15-cli-surface-design.md).

Both wrap existing routes over the owner socket, as the selected identity (owner by default): ``start`` is
POST /queues/{Q}/conversations, then POST /queues/{Q}/goals bound to the new conversation (its first turn); ``say``
is that same goal POST for a later turn. Every local input (text, budget, acceptance, conversation id) is checked before any credential
is read or request sent, and the queue's protocol is read before anything is written, so a refused command creates
nothing. A conversation queue's turns can only be added here or through the API: ``goal add`` refuses them."""

from __future__ import annotations

import secrets as _random
from urllib.parse import quote

from ..conversations import IDENTIFIER
from ..names import shown
from . import client
from .goal import _selected, acceptance, invalid
from .out import UNREACHABLE, USAGE, CliError, _cell, note, redact

BUDGET_DEFAULT = 64000  # the server's default context_budget_chars (http.py ConversationIn)
BUDGET_MAX = 1_000_000  # conversations.MAX_PAYLOAD
OBJECTIVE = "Answer the user's turns in this conversation."


def start_args(parser) -> None:
    parser.add_argument("queue", metavar="Q", help="a queue created with --protocol conversation")
    parser.add_argument("text", metavar="TEXT", help="the first turn")
    parser.add_argument("--id", dest="conversation_id", metavar="ID", help="the conversation id (default: c- and 8 hex)")
    parser.add_argument("--objective", metavar="TEXT", help="what the conversation is for (default: answer the turns)")
    parser.add_argument("--context-budget", metavar="CHARS",
                        help=f"the model input limit in characters, 1 to {BUDGET_MAX} (default {BUDGET_DEFAULT})")
    parser.add_argument("--acceptance", metavar="FILE", help="checks for each turn (at least one known_negative)")
    parser.add_argument("-q", "--quiet", action="store_true", help="print the conversation ref only")


def say_args(parser) -> None:
    parser.add_argument("queue", metavar="Q")
    parser.add_argument("conversation_id", metavar="ID", help="the conversation id that start printed")
    parser.add_argument("text", metavar="TEXT", help="the next turn")
    parser.add_argument("--acceptance", metavar="FILE", help="checks for this turn (at least one known_negative)")
    parser.add_argument("-q", "--quiet", action="store_true", help="print the goal ref only")


def _budget(value) -> int:
    if value is None:
        return BUDGET_DEFAULT
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= BUDGET_MAX:
        raise CliError(USAGE, "the conversation was not started", "--context-budget must be 1 to 1000000",
                       ("conversation", "start", "--help"))
    return int(value)


def _text(value, what: str) -> None:
    if not value or not value.strip():
        invalid(f"{what} is empty")


def _local(what: str, checks) -> list:
    """Run the local checks; a refusal names this conversation step, not ``goal input``."""
    try:
        return [check() for check in checks]
    except CliError as e:
        raise CliError(e.code, what, e.because, e.try_) from None


def _conversation_id(value) -> None:
    # The server's rule (conversations.IDENTIFIER), checked before the credential read.
    if not IDENTIFIER.fullmatch(value):
        invalid("the conversation id must be 1 to 128 letters, digits, '_', '.' or '-'")


def _conversation_queue(directory, token, queue: str, what: str) -> None:
    """Refuse a queue that is not a conversation queue before anything is written."""
    answer = client.call_owner(directory, "/queues/" + quote(queue, safe=""), token=token)
    protocol = answer.get("protocol") if isinstance(answer, dict) else None
    if protocol != "conversation":
        raise CliError(USAGE, what,
                       f"queue {shown(queue, False)} uses protocol {shown(str(protocol), False)}; "
                       "use a queue created with --protocol conversation",
                       ("queue", "create", "NEW", "--protocol", "conversation"))


def _add_turn(directory, token, queue: str, ref: str, text: str, checks) -> str:
    goal = client.call_owner(directory, "/queues/" + quote(queue, safe="") + "/goals", token=token, method="POST",
                             body={"goal": text, "acceptance": checks, "conversation": ref},
                             timeout=client.WRITE_TIMEOUT)
    goal_ref = goal.get("ref") if isinstance(goal, dict) else None
    if not isinstance(goal_ref, str):
        raise CliError(UNREACHABLE, "the turn may not have been added", "the server returned an invalid goal receipt")
    return goal_ref


def _turn_refused(e: CliError, queue: str, not_added: str, try_: tuple[str, ...]) -> CliError:
    """The turn's POST failed. Only the server's own refusal (a 4xx, before it stores) means "not added". After the
    send (UNREACHABLE: a timeout, a 5xx, a 2xx without a receipt) the turn may be stored, so the refusal says "may not
    have been added" and points to inspecting the queue, never to a retry that makes a duplicate turn (#144 N1)."""
    if e.code == UNREACHABLE:
        return CliError(e.code, not_added.replace("was not added", "may not have been added"), e.because,
                        ("goal", "list", queue))
    return CliError(e.code, not_added, e.because, try_)


def start(args) -> int:
    cid = args.conversation_id if args.conversation_id is not None else "c-" + _random.token_hex(4)
    *_, budget, checks = _local("the conversation was not started", (
        lambda: _text(args.text, "TEXT"),
        lambda: args.objective is None or _text(args.objective, "--objective"),
        lambda: _conversation_id(cid),
        lambda: _budget(args.context_budget),
        lambda: acceptance(args.acceptance)))
    directory, token = _selected(args)
    _conversation_queue(directory, token, args.queue, "the conversation was not started")
    ref = f"{args.queue}:{cid}"
    try:
        client.call_owner(directory, "/queues/" + quote(args.queue, safe="") + "/conversations", token=token,
                          method="POST", timeout=client.WRITE_TIMEOUT,
                          body={"id": cid, "objective": args.objective or OBJECTIVE,
                                "context_budget_chars": budget})
    except CliError as e:
        raise CliError(e.code, "the conversation was not started", e.because, None) from None
    try:
        goal_ref = _add_turn(directory, token, args.queue, ref, args.text, checks)
    except CliError as e:
        # The conversation exists and there is no delete route: a refused first turn goes in with `say`.
        raise _turn_refused(e, args.queue, "the first turn was not added",
                            ("conversation", "say", args.queue, shown(cid, False), "TEXT", "--acceptance", "FILE")) from None
    if args.quiet:
        print(redact(_cell(ref)))
    else:
        print(redact(f"conversation: {_cell(ref)}\ngoal: {_cell(goal_ref)}"))
        note(f"started conversation {shown(ref, False)}")
    return 0


def say(args) -> int:
    what = "the turn was not added"
    *_, checks = _local(what, (lambda: _text(args.text, "TEXT"), lambda: _conversation_id(args.conversation_id),
                               lambda: acceptance(args.acceptance)))
    directory, token = _selected(args)
    _conversation_queue(directory, token, args.queue, what)
    ref = f"{args.queue}:{args.conversation_id}"
    try:
        goal_ref = _add_turn(directory, token, args.queue, ref, args.text, checks)
    except CliError as e:
        raise _turn_refused(e, args.queue, what, e.try_) from None  # team-bagent N2, #144 N1
    print(redact(_cell(goal_ref) if args.quiet else _cell(goal_ref) + "\t" + _cell(args.text)))
    if not args.quiet:
        note(f"added a turn to {shown(ref, False)}")
    return 0

