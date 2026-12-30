"""The goal record (design §2) and the other rows the store keeps."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import re
from typing import Any

STATES = ("proposed", "todo", "in_progress", "testing", "blocked", "done", "declined", "cancelled")
TERMINAL = ("done", "declined", "cancelled")
RIGHTS = ("write", "propose", "verify", "view", "run")
PROTOCOLS = ("goals", "conversation")  # mixed is derived only when migrating old queues
SIZES = {"S": 100_000, "M": 300_000, "L": 1_000_000}  # token budget per size
BLOCK_KINDS = ("money", "credential")
RELEASE_REASONS = ("limit", "harness_error", "timeout", "stopped")


def release_metadata_problem(reason_code, retry_after) -> str | None:
    """Shared wire/library validation, with no caller values in diagnostics."""
    if reason_code is not None and (not isinstance(reason_code, str) or reason_code not in RELEASE_REASONS):
        return "reason_code must be limit, harness_error, timeout or stopped"
    if retry_after is None:
        return None
    if reason_code != "limit":
        return "retry_after is only accepted with reason_code limit"
    if isinstance(retry_after, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", retry_after):
        try:
            if datetime.fromisoformat(retry_after.replace("Z", "+00:00")).utcoffset() == timedelta(0):
                return None
        except ValueError:
            pass
    return "retry_after must be an ISO-8601 UTC timestamp"

WIP = 3
MAX_INTEGER = 2**63 - 1  # the largest INTEGER SQLite stores; a larger id, cursor or count is refused as input
LEASE_SECONDS = 600
HEARTBEAT_SECONDS = 120
MAX_RESULT_BYTES = 256 * 1024  # default limit on a goal's result, canonical UTF-8 JSON
RESULT_MEDIA_TYPES = ("text/plain", "text/markdown", "application/json", "text/uri-list")
SYSTEM = "apuq"  # actor recorded for moves the queue makes itself (lease expiry)


def apu_type(principal: str) -> str:
    """An APU instance is named ``<type>/<instance>``; a bare name is its own type."""
    return principal.split("/", 1)[0]


def ref(queue: str, goal_id: int) -> str:
    return f"{queue}:{goal_id}"


@dataclass(frozen=True)
class Queue:
    name: str
    owner: str
    domain: str = ""
    apu_type: str | None = None
    wip: int = WIP
    protocol: str = "goals"


@dataclass(frozen=True)
class Goal:
    queue: str
    id: int
    goal: str
    owner: str
    state: str
    acceptance: list[dict[str, Any]]
    size: str = "M"
    priority: int = 3
    guard: list[str] = field(default_factory=list)
    brief: str = ""
    constraints: str = ""
    assignee: str | None = None
    assignee_auto: bool = False  # set at claim, so cleared again when the claim ends
    verifier: str | None = None
    origin: str | None = None
    worker: str | None = None
    lease_expires: float | None = None  # epoch seconds
    evidence: Any = None
    result: Any = None  # {"media_type", "content"}, set by the worker with evidence
    tokens_used: int = 0
    half_budget_logged: bool = False
    over_budget: bool = False
    created_at: str = ""
    version: int = 1
    claim_generation: int = 0  # bumped by every claim; worker moves must present it (claim fencing)
    conversation: str | None = None
    context_revision: int | None = None
    instructions: str = ""
    context_refs: list[str] = field(default_factory=list)
    continuation_depth: int = 0
    source: dict[str, str] | None = None

    @property
    def ref(self) -> str:
        return ref(self.queue, self.id)

    @property
    def budget(self) -> int:
        return SIZES[self.size]


@dataclass(frozen=True)
class Event:
    """One append-only log entry: one per change, with the actor's identity."""

    at: str
    queue: str
    goal_id: int | None
    actor: str
    event: str
    detail: dict[str, Any] = field(default_factory=dict)
    seq: int | None = None

    @property
    def ref(self) -> str | None:
        return None if self.goal_id is None else ref(self.queue, self.goal_id)


class ScopedIdentity(str):
    """Authenticated issued identity with a queue/right ceiling, never owner authority."""
    def __new__(cls, identity, queue, rights):
        value = super().__new__(cls, identity)
        value.queue = queue
        value.rights = frozenset(rights)
        return value


def effective_rights(rights):
    rights = set(rights)
    if 'write' in rights:
        rights.update({'run', 'view'})
    if rights & {'run', 'verify'}:
        rights.add('view')
    return rights
