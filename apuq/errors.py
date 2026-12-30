"""Refusals raised by the queue. Each carries an HTTP-style status for the later API (G006)."""

from __future__ import annotations

from .names import shown


class APUQError(Exception):
    status = 400


class MissingGrant(APUQError):
    """A principal lacks a right on a queue. The message is the contract:
    ``missing grant: <right> on <queue> for <principal>``."""

    status = 403

    def __init__(self, right: str, queue: str, principal: str):
        self.right, self.queue, self.principal = right, queue, principal
        super().__init__(f"missing grant: {right} on {shown(queue, False)} for {shown(principal, False)}")


class RoleRefused(APUQError):
    """A move by someone other than the role the state machine requires; names that role."""

    status = 403

    def __init__(self, action: str, ref: str, role: str, actor: str, why: str = ""):
        self.action, self.ref, self.role, self.actor = action, ref, role, actor
        tail = f" ({why})" if why else ""
        super().__init__(f"refused: {action} on {shown(ref, False)} needs {role}; {shown(actor, False)} is not {role}{tail}")


class StateRefused(APUQError):
    status = 409

    def __init__(self, action: str, ref: str, state: str):
        self.action, self.ref, self.state = action, ref, state
        super().__init__(f"refused: {action} on {ref} in state {state}")


class Conflict(APUQError):
    """A compare-and-set lost: someone else changed the goal first."""

    status = 409


class StaleClaim(Conflict):
    """A worker move presented a claim generation that is no longer the goal's: it comes from an
    earlier execution. Nothing is written."""

    def __init__(self, ref: str, current: int, presented: int):
        self.current, self.presented = current, presented
        super().__init__(f"stale claim: {ref} is at claim generation {current}; "
                         f"this call presented {shown(str(presented), False)}")


class WipFull(APUQError):
    status = 409

    def __init__(self, queue: str, wip: int):
        super().__init__(f"refused: {queue} already holds {wip} goals in_progress (WIP {wip})")


class NotFound(APUQError):
    status = 404


class InvalidGoal(APUQError):
    status = 422


class ResultTooLarge(InvalidGoal):
    """A goal result over the server's limit. 422 like other field validation: the refusal audit
    table accepts only 400/401/403/404/409/422 (docs/design/result-field.md §2)."""
    status = 422


class InvalidGuard(InvalidGoal):
    pass


class RevisionConflict(Conflict):
    """Safe to re-read authorized input and execute again; other conflicts fail closed."""

    def __init__(self, current_revision: int):
        self.current_revision = current_revision
        super().__init__("conversation revision conflict; re-read input and execute again")
