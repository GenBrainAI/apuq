"""Typed HTTP response bodies, for the OpenAPI document only: they describe what the handlers
already return and must never change a body. Field order is the wire order. ``extra="forbid"``
makes a field the server returns but a model lacks fail loudly (a 500 and a failing test) instead
of being dropped (tests/test_response_bodies.py)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Health(_Out):
    status: str


class Whoami(_Out):
    identity: str


class Queue(_Out):
    name: str
    owner: str
    domain: str
    apu_type: str | None
    wip: int
    protocol: str


class QueueView(Queue):
    my_rights: list[str]


class Queues(_Out):
    queues: list[QueueView]


class Grant(_Out):
    queue: str
    principal: str
    right: str


class GrantEntry(_Out):
    principal: str
    right: str


class Grants(_Out):
    queue: str
    owner: str
    grants: list[GrantEntry]


class CredentialIssued(_Out):
    id: str
    queue: str
    identity: str
    rights: list[str]
    token: str


class Credential(_Out):
    id: str
    queue: str
    identity: str
    rights: list[str]
    revoked: bool


class Credentials(_Out):
    credentials: list[Credential]


class CredentialRevoked(_Out):
    id: str
    revoked: bool


class RefusalRow(_Out):
    seq: int
    at: str
    identity: str
    queue: str | None
    op: str
    code: int
    reason: str


class Refusals(_Out):
    queue: str
    refusals: list[RefusalRow]


class Goal(_Out):
    """``ref`` then every field of apuq.model.Goal, in its order."""
    ref: str
    queue: str
    id: int
    goal: str
    owner: str
    state: str
    acceptance: list[dict[str, Any]]
    size: str
    priority: int
    guard: list[str]
    brief: str
    constraints: str
    assignee: str | None
    assignee_auto: bool
    verifier: str | None
    origin: str | None
    worker: str | None
    lease_expires: float | None
    evidence: Any
    result: Any
    tokens_used: int
    half_budget_logged: bool
    over_budget: bool
    created_at: str
    version: int
    claim_generation: int
    conversation: str | None
    context_revision: int | None
    instructions: str
    context_refs: list[str]
    continuation_depth: int
    source: dict[str, str] | None


class GoalList(_Out):
    queue: str
    goals: list[Goal]


class GoalSummary(_Out):
    ref: str
    state: str
    worker: str | None
    version: int
    claim_generation: int


class GoalSummaryList(_Out):
    queue: str
    goals: list[GoalSummary]
    hidden: int


class GoalViewList(GoalList):
    hidden: int


class Claimed(_Out):
    goal: Goal | None


class LogEvent(_Out):
    at: str
    queue: str
    goal_id: int | None
    actor: str
    event: str
    detail: dict[str, Any]
    seq: int | None


class GoalLog(_Out):
    ref: str
    log: list[LogEvent]
