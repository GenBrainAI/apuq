"""Guards are declared predicates (design §4). The queue evaluates them itself and never runs
a command. Predicates about the outside world are answered by an injectable Resolver."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Protocol

from .errors import InvalidGuard
from .model import MAX_INTEGER
from .names import shown

REF = re.compile(r"[A-Za-z0-9_.-]+:([1-9][0-9]{0,18})\Z")  # \Z, not $: no trailing newline; 19 digits at most, then the exact bound below
CALL = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*$")

# name -> arity
PREDICATES = {
    "goal_done": 1,  # goal_done(queue:id)
    "pr_merged": 2,  # pr_merged(repo, n)
    "sha_served": 2,  # sha_served(service, sha)
    "file_exists": 3,  # file_exists(repo, ref, path)
    "after": 1,  # after(utc)
}
LOCAL = {"goal_done", "after"}
EXTERNAL = set(PREDICATES) - LOCAL


@dataclass(frozen=True)
class Predicate:
    name: str
    args: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.name}({', '.join(self.args)})"


class Resolver(Protocol):
    """Answers external predicates (pr_merged, sha_served, file_exists)."""

    def resolve(self, predicate: Predicate) -> bool: ...


class NoResolver:
    """Default: an external fact nobody has confirmed does not hold."""

    def resolve(self, predicate: Predicate) -> bool:
        return False


class StaticResolver:
    """A resolver over a fixed set of facts, e.g. {"pr_merged(GenBrainAI/apuq, 1)"}."""

    def __init__(self, facts: Iterable[str] = ()):
        self.facts = {str(parse(f)) for f in facts}

    def resolve(self, predicate: Predicate) -> bool:
        return str(predicate) in self.facts


def parse_utc(text: str) -> datetime:
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        raise InvalidGuard(f"after(): not an ISO 8601 UTC time: {shown(text)}") from None
    if t.tzinfo is None:
        raise InvalidGuard(f"after(): time must carry a UTC offset: {shown(text)}")
    return t


def parse(text: str) -> Predicate:
    """Parse and validate one predicate. Anything not declared above is refused."""
    if not isinstance(text, str):
        raise InvalidGuard(f"guard predicate must be a string like name(args): {shown(text)}")
    m = CALL.match(text)
    if not m:
        raise InvalidGuard(f"guard predicate is not of the form name(args): {shown(text)}")
    name, raw = m.group(1), m.group(2).strip()
    if name not in PREDICATES:
        raise InvalidGuard(f"unknown guard predicate: {shown(name, False)}")
    args = tuple(a.strip().strip("'\"") for a in raw.split(",")) if raw else ()
    if len(args) != PREDICATES[name] or any(not a for a in args):
        raise InvalidGuard(f"{name} takes {PREDICATES[name]} argument(s), got {len(args)}: {shown(text)}")
    if name == "goal_done":
        ref = REF.fullmatch(args[0])
        if not ref or int(ref.group(1)) > MAX_INTEGER:  # an id no goal can have; the store cannot look it up
            raise InvalidGuard(f"goal_done(): expected queue:id, got {shown(args[0])}")
    if name == "pr_merged" and not args[1].isdigit():
        raise InvalidGuard(f"pr_merged(): PR number must be an integer, got {shown(args[1])}")
    if name == "after":
        parse_utc(args[0])
    return Predicate(name, args)


def parse_all(guard: Iterable[str] | str | None) -> list[Predicate]:
    if guard is None:
        return []
    if isinstance(guard, str):
        guard = [guard]
    return [parse(g) for g in guard]
