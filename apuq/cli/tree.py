"""The command table: the one place a P0 tree command is declared (HLD §1, §5).

``apuq`` mounts it into its parser; ``apu`` mounts the same rows, so both run the same handlers. Only rows up to
the build's phase are registered. The old commands (serve, refusals, mcp, hash-token) keep their argparse code."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import conversation, conversation_show, export, goal, help as help_, queue, server, watch
from .out import INTERRUPTED, CliError, emit

PHASE = "P0"


@dataclass(frozen=True)
class Command:
    noun: str
    verb: str
    phase: str
    handler: Callable
    summary: str
    add_args: Callable
    usage: str = ""
    examples: tuple[str, ...] = ()
    see_also: tuple[str, ...] = ()

    @property
    def purpose(self):
        return self.summary


NOUNS = {"server": "start, stop and inspect this machine's APUQ server",
         "queue": "create and list queues, and read their refusals", "goal": "add, watch and read goal answers",
         "conversation": "start a conversation, add its turns, and inspect its revisions, input sizes and "
                         "compaction (protocol conversation queues)",
         "help": "read static help topics"}
COMMANDS = (
    Command("goal", "result", "P0", export.result, "print a goal answer", export.result_args,
            "goal result REF [--identity NAME]",
            ("goal result stocks:1", "goal result stocks:1 --identity reviewer"),
            ("goal watch", "goal export", "help exit-codes")),
    Command("goal", "export", "P0", export.export, "export answers and report omitted goals", export.export_args,
            "goal export Q [--state answered|done|all] [--format csv|jsonl|md] [--identity NAME]",
            ("goal export stocks", "goal export stocks --state all --format jsonl", "goal export stocks --format md"),
            ("goal result", "goal list", "help exit-codes")),
    Command("goal", "watch", "P0", watch.watch, "watch goal changes and answers", watch.add_args,
            "goal watch Q [--until-done] [--lines N] [--save DIR] [--identity NAME]",
            ("goal watch stocks --until-done", "goal watch stocks --lines 1 --save answers"),
            ("goal result", "goal export", "help exit-codes")),
    Command("goal", "add", "P0", goal.add, "add goals atomically from text or a file", goal.add_args,
            "goal add Q [TEXT] --acceptance FILE [--from FILE --template TEMPLATE] [-q] [--identity NAME]",
            ("goal add stocks 'Summarize the report' --acceptance checks.yaml",
             "goal add stocks --from stocks.csv --template 'Summarize {ticker}' --acceptance checks.yaml"),
            ("goal list", "goal watch", "queue create")),
    Command("goal", "list", "P0", goal.list_, "list goals by state", goal.list_args,
            "goal list Q [--state STATE] [-q] [--identity NAME]",
            ("goal list stocks", "goal list stocks --state testing -q"),
            ("goal watch", "goal export")),
    Command("goal", "logs", "P0", goal.logs, "read events without exposing answer text", goal.logs_args,
            "goal logs REF [--identity NAME]",
            ("goal logs stocks:1", "goal logs stocks:1 --identity reviewer"),
            ("goal result", "goal watch")),
    Command("server", "start", "P0", server.start, "start the local APUQ server (keeps the owner token)", server.start_args,
            "server start [--detach] [--port PORT] [--reset-owner] [--lease-seconds N]",
            ("server start", "server start --detach --port 8080"),
            ("server status", "server stop")),
    Command("server", "stop", "P0", server.stop, "stop the local APUQ server", server.no_args,
            "server stop", ("server status", "server stop"), ("server start", "server status")),
    Command("server", "status", "P0", server.status, "show the local server's URL, pid, version and identity", server.no_args,
            "server status", ("server start --detach", "server status"), ("server start", "server stop")),
    Command("queue", "create", "P0", queue.create, "create a queue you own", queue.create_args,
            "queue create Q [--protocol goals|conversation] [--if-not-exists] [--identity NAME]",
            ("queue create stocks", "queue create notes --protocol conversation"), ("queue list", "goal add")),
    Command("queue", "list", "P0", queue.list_, "list queues you own or hold a grant on", queue.list_args,
            "queue list [-q] [--identity NAME]",
            ("queue list", "queue list -q --identity reviewer"), ("queue create", "goal list")),
    Command("queue", "refusals", "P0", queue.refusals, "the refused requests recorded on a queue you own",
            queue.refusals_args,
            "queue refusals Q [-q] [--identity NAME]",
            ("queue refusals stocks", "queue refusals stocks -q"), ("queue list", "goal logs")),
    Command("conversation", "start", "P0", conversation.start, "start a conversation with its first turn",
            conversation.start_args,
            "conversation start Q TEXT --acceptance FILE [--id ID] [--objective TEXT] [--context-budget CHARS]"
            " [-q] [--identity NAME]",
            ("conversation start notes 'Plan the trip' --acceptance checks.yaml",
             "conversation start notes 'Plan the trip' --acceptance checks.yaml --id c-trip -q"),
            ("conversation say", "queue create", "goal watch")),
    Command("conversation", "say", "P0", conversation.say, "add the next turn to a conversation",
            conversation.say_args,
            "conversation say Q ID TEXT --acceptance FILE [-q] [--identity NAME]",
            ("conversation say notes c-trip 'Now add a budget' --acceptance checks.yaml",
             "conversation say notes c-trip 'Shorter, please' --acceptance checks.yaml -q"),
            ("conversation start", "goal watch")),
    Command("conversation", "show", "P0", conversation_show.show,
            "a conversation's revisions: goal, input size, compaction recommended and done",
            conversation_show.show_args,
            "conversation show Q ID [--summary] [--identity NAME]",
            ("conversation show notes c-trip", "conversation show notes c-trip --summary"),
            ("conversation say", "goal watch")),
    Command("help", "", "P0", help_.topic, "read static help topics without opening a server", help_.topic_args,
            "help [TOPIC]", ("help", "help exit-codes"), ("goal watch", "server status")),
)

ALIASES = {c.verb: c for c in COMMANDS if c.noun == "goal" and c.verb in {"add", "watch", "result", "export"}}

def _configure(parser, command, prog, *, alias=False):
    help_.configure_command(parser, command, prog)
    # argparse formats usage with `usage % {"prog": ...}`, so a literal '%' in a row is escaped (A-T9 CSO N3).
    full = f"{prog} {command.usage}".replace("%", "%%")
    if ALIASES.get(command.verb) is command:
        short = f"{prog} {command.usage.removeprefix('goal ')}".replace("%", "%%")
        parser.usage = (short + "\n       " + full) if alias else (full + "\n       " + short)
    else:
        parser.usage = full
    command.add_args(parser)
    if command.noun in ("queue", "goal", "conversation"):
        parser.add_argument("--identity", default="owner", metavar="NAME",
                            help="use this stored identity (default: owner)")
    parser.set_defaults(_command=command, _prog=prog)

def mount(subparsers, prog: str, *, topics=None, shortcuts=True) -> None:
    """Add every registered noun and verb to ``subparsers`` (an argparse subparsers action).

    ``shortcuts`` adds the top-level aliases ``add watch result export``; they are ``apu``-only (PRD §3), so
    ``apuq`` mounts with ``shortcuts=False``."""
    topics = help_.registry(topics)
    for noun, summary in NOUNS.items():
        rows = [c for c in COMMANDS if c.noun == noun and c.phase <= PHASE]
        if not rows:
            continue
        noun_parser = subparsers.add_parser(noun, help=summary, description=summary)
        if len(rows) == 1 and not rows[0].verb:
            _configure(noun_parser, rows[0], prog)
            noun_parser.set_defaults(_help_topics=topics)
            continue
        verbs = noun_parser.add_subparsers(dest=f"{noun}_verb", required=True, metavar="VERB")
        for command in rows:
            verb_parser = verbs.add_parser(command.verb, help=command.summary, description=command.summary)
            _configure(verb_parser, command, prog)
    for alias, command in ALIASES.items() if shortcuts else ():
        if command.phase > PHASE:
            continue
        parser = subparsers.add_parser(alias, help=command.summary, description=command.summary,
                                       usage=f"{prog} {alias} ... | {prog} goal {alias} ...")
        _configure(parser, command, prog, alias=True)


def dispatch(args) -> int:
    """Run the parsed command; a CliError prints error/because/try on stderr and becomes its exit code."""
    try:
        return args._command.handler(args) or 0
    except CliError as e:
        emit(e, args._prog)
        return e.code
    except KeyboardInterrupt:
        return INTERRUPTED
