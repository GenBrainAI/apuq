"""One name rule for queue names and identities (ceo 19768).

The refusal log (refusals.safe_identity) records an identity only when it is traceable; issue, hash-token, grant and
queue create apply the same rule, so every name that can be made can also be traced in the refusal log and revoked by
its route. A queue name is the same rule over a narrower alphabet (no ':' or '/', which a ref and a path use) and without the
48-run clause, which the refusal log applies to identities only (#94 r2, ceo 14:0xZ).
"""
from __future__ import annotations

import re

IDENTITY = re.compile(r"[A-Za-z0-9_.:/@-]{1,128}\Z")
QUEUE = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
TOKEN_RUN = re.compile(r"[A-Za-z0-9_-]{48,}")  # a bearer is 48+ URL-safe characters: never stored as a name
IDENTITY_RULE = ("1 to 128 of A-Z a-z 0-9 _ . : / @ - (the whole name), with no '.' or '..' path segment and no run "
                 "of 48 or more letters, digits, '_' or '-'")
QUEUE_RULE = "1 to 128 of A-Z a-z 0-9 _ . - (the whole name), not '.' or '..'"


def shown(value, quote=True):
    """A caller value as a message may show it: never one holding a 48+ token run, at most 128 characters (CSO #94
    NIT 1, task-ab8647cd). ``quote=False`` keeps a message that shows the value bare (``missing grant: view on pq``),
    with every non-printable character shown as ``?`` so the value cannot start a line of its own (Q-T9 CSO B1)."""
    if not isinstance(value, str):
        return type(value).__name__
    if TOKEN_RUN.search(value):
        return "(not shown: it holds a run of 48 or more token characters)"
    cut = value[:128]
    if not quote:  # Q-T9 B1 (task-0696db1e): a bare value keeps no newline, carriage return or escape to start a line
        cut = "".join(ch if ch.isprintable() else "?" for ch in cut)
    return (repr(cut) if quote else cut) + ("..." if len(value) > 128 else "")


def redacted(value):
    """A caller value for a structured field: "[redacted]" (the refusal log's marker) when it holds a 48+ token run."""
    return "[redacted]" if not isinstance(value, str) or TOKEN_RUN.search(value) else value


def _problem(name, pattern, rule, token_run):
    if (not isinstance(name, str) or not pattern.fullmatch(name) or (token_run and TOKEN_RUN.search(name))
            or any(part in (".", "..") for part in name.split("/"))):
        return rule
    return None


def identity_problem(name):
    """None when ``name`` is a valid identity, else the rule it breaks. A 48+ run is refused: the refusal log
    redacts it (refusals.safe_identity), so such a holder could not be traced."""
    return _problem(name, IDENTITY, IDENTITY_RULE, True)


def queue_problem(name):
    """None when ``name`` is a valid queue name, else the rule it breaks. No 48-run clause (#94 r2, ceo 14:0xZ): the
    refusal log stores a queue name as given, so the clause traced nothing and refused names valid before #94."""
    return _problem(name, QUEUE, QUEUE_RULE, False)
