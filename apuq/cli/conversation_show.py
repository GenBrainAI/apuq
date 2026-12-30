"""``conversation show Q ID [--summary]``.

It reads ``GET /queues/{Q}/conversations/{ID}`` as the selected identity (owner by default) over the owner-only
socket, and prints a header (ref, revision, context_budget_chars) and one row per revision: the goal that made it,
its actor, its message count, the size of the input that goal's worker was given, whether that input crossed 70% of
the budget (``recommended``), whether the commit compacted, and the summary's length. Message text is never printed;
``--summary`` adds the latest revision's summary, every non-printable character shown as ``?``. A revision committed
before S2 has no input size or recommendation and prints ``-``. The server needs write or verify on Q (403 is exit
4); an unknown conversation is exit 3; a malformed answer is exit 7."""

from __future__ import annotations

import sys
from urllib.parse import quote

from ..conversations import IDENTIFIER
from ..names import shown
from . import client
from .out import UNREACHABLE, USAGE, CliError, _cell, redact, render

COLUMNS = ("revision", "goal", "by", "messages", "input_chars", "recommended", "compacted", "summary_chars")


def show_args(parser) -> None:
    parser.add_argument("queue", metavar="Q", help="the conversation's queue")
    parser.add_argument("id", metavar="ID", help="the conversation id")
    parser.add_argument("--summary", action="store_true", help="also print the latest committed summary text")


def _bad() -> CliError:
    return CliError(UNREACHABLE, "the server answered a malformed conversation",
                    "GET conversation returned no valid revision list", ("server", "status"))


def _yes_no(value) -> str:
    return "-" if value is None else ("yes" if value is True else "no" if value is False else "?")


def _row(revision) -> dict:
    if not isinstance(revision, dict) or type(revision.get("revision")) is not int:
        raise _bad()
    messages, summary = revision.get("messages", []), revision.get("summary")
    if not isinstance(messages, list) or not (summary is None or isinstance(summary, str)):
        raise _bad()
    size = revision.get("input_chars")
    return {"revision": revision["revision"], "goal": revision.get("goal"), "by": revision.get("actor"),
            "messages": str(len(messages)), "input_chars": size if type(size) is int else None,
            "recommended": _yes_no(revision.get("compaction_recommended")),
            "compacted": _yes_no(revision.get("compacted")),
            "summary_chars": None if summary is None else len(summary)}  # "" is 0 chars, not missing (#141 N2)


def show(args) -> int:
    for value, field in ((args.queue, "queue"), (args.id, "conversation id")):
        if not IDENTIFIER.fullmatch(value):
            raise CliError(USAGE, "the conversation reference is invalid",
                           f"{field} {shown(value, False)} must be 1-128 letters, digits, dot, dash or underscore",
                           ("conversation", "show", "--help"))
    directory, token = _selected(args)
    answer = client.call_owner(directory, "/queues/" + quote(args.queue, safe="") + "/conversations/"
                               + quote(args.id, safe=""), token=token)
    if (not isinstance(answer, dict) or not isinstance(answer.get("ref"), str)
            or type(answer.get("revision")) is not int or type(answer.get("context_budget_chars")) is not int
            or not isinstance(answer.get("revisions"), list)):
        raise _bad()
    rows = sorted((_row(r) for r in answer["revisions"]), key=lambda r: r["revision"])  # all checked before output
    cells = [{k: redact(_cell(v)) for k, v in r.items()} for r in rows]  # every cell redacted, as queue refusals (N1)
    latest = None  # no revisions: --summary prints "-", never the empty list (peer NIT, a6e370e2b)
    if rows:
        latest = [r for r in answer["revisions"] if r["revision"] == rows[-1]["revision"]][0].get("summary")
    print(f"ref: {redact(_cell(answer['ref']))}\nrevision: {answer['revision']}\n"
          f"context_budget_chars: {answer['context_budget_chars']}")
    render(cells, COLUMNS, "table", sys.stdout)
    if args.summary:
        print(f"summary: {redact(_cell(latest))}")
    return 0


def _selected(args):
    from .queue import _selected as selected
    return selected(args)
