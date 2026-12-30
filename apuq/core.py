"""The queue rules (design §3-§6) over a Store.

Every method takes the acting identity as ``actor``. A move by the wrong role is refused and the
refusal names the role it needed; a write without a grant names the missing grant.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from dataclasses import asdict
from typing import Any, Iterable

from . import guards as G
from .clock import Clock, SystemClock
from .conversations import Conversations, encodable, text, fenced_worker
from .model import ScopedIdentity, effective_rights
from .model import release_metadata_problem
from .errors import (Conflict, InvalidGoal, MissingGrant, NotFound, ResultTooLarge, RoleRefused,
                     StaleClaim, StateRefused, WipFull)
from .model import (BLOCK_KINDS, HEARTBEAT_SECONDS, LEASE_SECONDS, MAX_INTEGER, MAX_RESULT_BYTES, RESULT_MEDIA_TYPES, RIGHTS,
                    PROTOCOLS, SIZES, STATES, SYSTEM, TERMINAL, WIP, Event, Goal, Queue, apu_type)
from .store import Cas, Store
from .refusals import IDENTITY_RULE, QUEUE_RULE, identity_problem, queue_problem, record_refusals, safe_identity, shown

REFUSAL_PAGE_MAX = 1000  # largest page GET /queues/{queue}/refusals returns
QUEUE_NAME = re.compile(r"[A-Za-z0-9_.-]+\Z")  # refs only, lenient on purpose: a ref still reaches a queue stored before names.py's rule


def _validate_state_filter(state: str | None) -> None:
    if state is not None and state not in STATES:
        raise InvalidGoal(f"invalid state filter: {shown(state)}; valid states: {', '.join(STATES)}")


def ref_queue(text: str) -> str:
    """The queue part of a goal ref, by syntax only (no store read). Every caller-supplied ref goes
    through this, then the grant check on that queue, and only then the full ``parse_ref``: so a caller
    without the grant gets one answer for an existing, missing or malformed goal id (audit F3)."""
    queue, sep, _ = text.rpartition(":") if isinstance(text, str) else ("", "", "")
    if not sep or not QUEUE_NAME.fullmatch(queue):
        raise NotFound(f"not a goal reference (queue:id): {shown(text)}")
    return queue


def parse_ref(text: str) -> tuple[str, int]:
    queue, sep, goal_id = text.rpartition(":")
    # Durable commit/execution records use the supplied ref as their key.
    # Accept only the spelling emitted by Goal.ref, never integer aliases.
    # An id beyond SQLite's INTEGER names no goal; the store would raise OverflowError on it.
    if (not sep or not QUEUE_NAME.fullmatch(queue)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", goal_id) or int(goal_id) > MAX_INTEGER):
        raise NotFound(f"not a goal reference (queue:id): {shown(text)}")
    return queue, int(goal_id)


def result_bytes(result: Any) -> bytes:
    """The canonical encoding a result's size limit and logged sha256 are computed over."""
    return json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def result_sha256(result: Any) -> str | None:
    return hashlib.sha256(result_bytes(result)).hexdigest() if result is not None else None


def answer_record(answer: Any) -> dict[str, Any]:
    """D8: strings use their UTF-8 bytes; other answers use canonical JSON."""
    try:
        data = answer.encode("utf-8") if isinstance(answer, str) else result_bytes(answer)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise InvalidGoal("evidence.answer must be valid UTF-8 text or finite JSON") from None
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


class APUQ(Conversations):
    def __init__(self, store: Store, clock: Clock | None = None, resolver: G.Resolver | None = None,
                 lease_seconds: float = LEASE_SECONDS, heartbeat_seconds: float = HEARTBEAT_SECONDS,
                 max_result_bytes: int = MAX_RESULT_BYTES, require_claim_generation: bool = False):
        self.store = store
        self.clock = clock or SystemClock()
        self.resolver = resolver or G.NoResolver()
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.max_result_bytes = max_result_bytes
        self.require_claim_generation = require_claim_generation  # release N+1 default: True

    def record_refusal(self, actor, queue, op, code, reason):
        # Only a real queue name (by the queue rule: a 48-run is valid, #94 r2) is persisted;
        # attacker-controlled path fragments and malformed references never become audit metadata.
        if not isinstance(queue, str) or queue_problem(queue) or self.store.get_queue(queue) is None:
            queue = None
        self.store.append_refusal(self._at(), safe_identity(actor), queue, op, code, reason)

    def refusal_rows(self, actor, queue, after=0, limit=100):
        # The bounds are published in docs/api/openapi.yaml (tools/gen-openapi.py, QUERY_BOUNDS).
        self._owner_queue('read refusals', actor, queue)
        if type(after) is not int or not 0 <= after <= MAX_INTEGER or type(limit) is not int or not 1 <= limit <= REFUSAL_PAGE_MAX:
            raise InvalidGoal(f'refusal cursor must be between 0 and {MAX_INTEGER} and limit between 1 and {REFUSAL_PAGE_MAX}')
        return self.store.refusals(queue, after, limit)

    # helpers

    def _now(self) -> datetime:
        return self.clock.now().astimezone(timezone.utc)

    def _at(self) -> str:
        return self._now().isoformat(timespec="microseconds")

    def _epoch(self) -> float:
        return self._now().timestamp()

    def _event(self, queue: str, goal_id: int | None, actor: str, name: str, **detail: Any) -> Event:
        # Every note, reason and evidence value reaches the log through here, before the write it belongs to.
        return Event(self._at(), queue, goal_id, actor, name, encodable(detail, name))

    def queue(self, name: str) -> Queue:
        q = self.store.get_queue(name)
        if q is None:
            raise NotFound(f"no such queue: {shown(name, False)}")
        return q

    def get(self, goal_ref: str) -> Goal:
        queue, goal_id = parse_ref(goal_ref)
        g = self.store.get_goal(queue, goal_id)
        if g is None:
            raise NotFound(f"no such goal: {goal_ref}")
        return g

    def goals(self, queue: str, state: str | None = None) -> list[Goal]:
        _validate_state_filter(state)
        return self.store.list_goals(queue, state)

    def list_goals(self, actor: str, queue: str, state: str | None = None,
                   view: str = "full") -> dict[str, Any]:
        """Count unreadable goals without exposing their refs, in the same read snapshot.

        Summary projection follows the full goal_read boundary, including receipt queues.
        Batch creation deliberately keeps its existing response shape.
        """
        with self.store.read_transaction():
            self.require_access(actor, queue, "view")
            if view not in ("full", "summary"):
                raise InvalidGoal("view must be full or summary")
            visible, hidden = [], 0
            for goal in self.goals(queue, state):
                try:
                    readable = self.goal_read(actor, goal)
                except MissingGrant:
                    hidden += 1
                    continue
                if view == "summary":
                    visible.append({k: getattr(readable, k) for k in
                                    ("ref", "state", "worker", "version", "claim_generation")})
                else:
                    visible.append({"ref": readable.ref, **asdict(readable)})
            return {"queue": queue, "goals": visible, "hidden": hidden}

    def count(self, queue: str, state: str | None = None) -> int:
        _validate_state_filter(state)
        return self.store.count_goals(queue, state)

    def log(self, goal_ref: str | None = None, queue: str | None = None) -> list[Event]:
        if goal_ref is not None:
            queue, goal_id = parse_ref(goal_ref)
            return self.store.log(queue, goal_id)
        return self.store.log(queue)

    def _is_owner(self, actor: str, q: Queue, g: Goal | None = None) -> bool:
        return not isinstance(actor, ScopedIdentity) and (actor == q.owner or (g is not None and actor == g.owner))

    def _require_owner(self, action: str, actor: str, q: Queue, g: Goal | None = None) -> None:
        if not self._is_owner(actor, q, g):
            raise RoleRefused(action, g.ref if g else q.name, "owner", actor)

    def _owner_queue(self, action: str, actor: str, queue: str) -> Queue:
        """The queue, for its owner. Anyone else gets the same RoleRefused whether the queue exists
        or not (audit F2): the owner check never answers 404 for a missing queue."""
        q = self.store.get_queue(queue) if isinstance(queue, str) else None
        if q is None or not self._is_owner(actor, q):
            raise RoleRefused(action, queue, "owner", actor)
        return q

    def _require_worker(self, action: str, actor: str, g: Goal,
                        claim_generation: int | None = None) -> None:
        """Identity, then claim generation; the caller checks
        state after. An omitted generation passes unless require_claim_generation is set."""
        self.require_access(actor, g.queue, "run")
        if g.worker != actor:
            raise RoleRefused(action, g.ref, "worker", actor,
                              f"the worker is {shown(g.worker, False)}" if g.worker else "no worker holds it")
        if claim_generation is None:
            if self.require_claim_generation:
                raise InvalidGoal(f"claim_generation is required for {action}")
            return
        if type(claim_generation) is not int or claim_generation < 0:
            raise InvalidGoal("claim_generation must be a non-negative integer")
        if claim_generation != g.claim_generation:
            raise StaleClaim(g.ref, g.claim_generation, claim_generation)

    def _move(self, g: Goal, changes: dict[str, Any], events: list[Event],
              wip_limit: int | None = None) -> Goal:
        result = self.store.cas_update(g.queue, g.id, g.version, changes, events, wip_limit)
        if result is Cas.CONFLICT:
            raise Conflict(f"conflict: {g.ref} changed since version {g.version}")
        if result is Cas.WIP_FULL:
            raise WipFull(g.queue, wip_limit or 0)
        return self.get(g.ref)

    @staticmethod
    def _release_fields(g: Goal) -> dict[str, Any]:
        """Fields cleared when a claim ends without the goal being finished."""
        out: dict[str, Any] = {"state": "todo", "worker": None, "lease_expires": None}
        if g.assignee_auto:
            out.update(assignee=None, assignee_auto=False)
        return out

    # queues and grants (§6)

    def create_queue(self, name: str, owner: str, domain: str = "", apu_type: str | None = None,
                     wip: int = WIP, protocol: str = "goals") -> Queue:
        if protocol not in PROTOCOLS:
            raise InvalidGoal(f"protocol must be one of {shown(PROTOCOLS)}: {shown(protocol)}")
        if queue_problem(name):  # names.py: the refusal log's rule, so every queue made can be traced
            raise InvalidGoal(f"queue name must be {QUEUE_RULE}: {shown(name)}")
        if type(wip) is int and wip > MAX_INTEGER:
            raise InvalidGoal(f"wip must be at most {MAX_INTEGER}")
        if self.store.get_queue(name) is not None:
            raise Conflict(f"queue exists: {shown(name, False)}")
        q = Queue(name, owner, domain, apu_type, wip, protocol)
        self.store.create_queue(q, self._event(name, None, owner, "queue_created", owner=owner,
                                               domain=domain, apu_type=apu_type, wip=wip, protocol=protocol))
        return q

    def visible_queues(self, actor: str) -> list[dict[str, Any]]:
        """Queue metadata only where the caller holds rights, within a scoped ceiling."""
        from dataclasses import asdict

        with self.store.read_transaction():
            visible = []
            for q in self.store.list_queues():
                # Discovery requires ownership or an explicit live grant. Type-derived
                # write remains usable for operations, but does not discover queues.
                if actor != q.owner and not self.store.grants(q.name, actor):
                    continue
                rights = self.rights(q.name, actor)
                if rights:
                    visible.append({**asdict(q), "my_rights": sorted(rights)})
            return visible

    def rights(self, queue: str, principal: str) -> set[str]:
        # Existence-blind (audit F2, 2026-11-17): a missing queue grants nothing, so every
        # require_access answers it with the same MissingGrant as an existing queue without the
        # grant. The scoped-credential queue check comes first and holds on a missing queue too.
        if isinstance(principal, ScopedIdentity) and principal.queue != queue:
            return set()
        q = self.store.get_queue(queue) if isinstance(queue, str) else None
        if q is None:
            return set()
        if principal == q.owner and not isinstance(principal, ScopedIdentity):
            return set(RIGHTS)
        have = {right for _, right in self.store.grants(queue, principal)}
        if q.apu_type and apu_type(principal) == q.apu_type:
            have.add("write")  # an APU type's own instances hold write on its own queue
        if isinstance(principal, ScopedIdentity):
            return effective_rights(have) & effective_rights(principal.rights)
        return have

    def require_access(self, actor: str, queue: str, right: str) -> None:
        if right not in effective_rights(self.rights(queue, actor)):
            raise MissingGrant(right, queue, actor)

    def grant(self, actor: str, queue: str, principal: str, right: str) -> None:
        self._owner_queue("grant", actor, queue)
        if right not in RIGHTS or identity_problem(principal):  # names.py: grant only a traceable principal
            raise InvalidGoal(f"right must be one of {RIGHTS}: {shown(right)}" if right not in RIGHTS else f"principal must be {IDENTITY_RULE}: {shown(principal)}")
        self.store.add_grant(queue, principal, right,
                             self._event(queue, None, actor, "grant", principal=principal, right=right))

    def revoke(self, actor: str, queue: str, principal: str, right: str) -> None:
        self._owner_queue("revoke", actor, queue)
        self.store.remove_grant(queue, principal, right,
                                self._event(queue, None, actor, "revoke", principal=principal,
                                            right=right))

    # writing (§2, §6)

    @record_refusals('enqueue', 'queue', reference=False)
    def add_goal(self, actor: str, queue: str, goal: str, *, acceptance: list[dict[str, Any]],
                 size: str = "M", priority: int = 3, guard: Iterable[str] | str | None = None,
                 brief: str = "", constraints: str = "", assignee: str | None = None,
                 verifier: str | None = None, owner: str | None = None,
                 origin: str | None = None, conversation: str | None = None,
                 context_revision: int | None = None, instructions: str = "",
                 context_refs: list[str] | None = None, continuation_depth: int = 0,
                 _publishing_revision: int | None = None, initially_blocked: bool = False,
                 source: dict[str, str] | None = None) -> Goal:
        # Context binding and goal creation share a transaction, including follow-up commits.
        with self.store.transaction():
            return self._add_goal(actor, queue, goal, acceptance=acceptance, size=size,
                priority=priority, guard=guard, brief=brief, constraints=constraints,
                assignee=assignee, verifier=verifier, owner=owner, origin=origin,
                conversation=conversation, context_revision=context_revision,
                instructions=instructions, context_refs=context_refs,
                continuation_depth=continuation_depth, _publishing_revision=_publishing_revision,
                initially_blocked=initially_blocked, source=source)

    def _add_goal(self, actor, queue, goal, *, acceptance, size, priority, guard, brief,
                  constraints, assignee, verifier, owner, origin, conversation, context_revision,
                  instructions, context_refs, continuation_depth, _publishing_revision, initially_blocked, source):
        rights = self.rights(queue, actor)  # the grant decision before any queue lookup (audit F2)
        if "write" in rights:
            state = "todo"
        elif "propose" in rights:
            state = "proposed"
        else:
            raise MissingGrant("write", queue, actor)
        if type(initially_blocked) is not bool:
            raise InvalidGoal("initially_blocked must be a boolean")
        if initially_blocked:
            if "write" not in rights:
                raise MissingGrant("write", queue, actor)
            state = "blocked"

        if conversation == "":
            conversation = None  # empty legacy bindings are ordinary goals
        q = self.queue(queue)
        if owner is None or owner == q.owner:
            owner = q.owner
        elif actor != q.owner:
            raise RoleRefused("name an owner", queue, "owner", actor)
        elif "write" not in self.rights(queue, owner):
            raise MissingGrant("write", queue, owner)  # the named owner must be a writer
        if conversation:
            self._require_conversation_grant(actor, conversation, write=True)
        if (q.protocol == "mixed"
                or (q.protocol == "goals" and conversation is not None)
                or (q.protocol == "conversation" and not conversation)):
            raise InvalidGoal(f"queue protocol {shown(q.protocol)} refuses this goal's conversation binding")

        if not isinstance(goal, str) or not goal.strip():
            raise InvalidGoal("goal: one sentence naming the visible outcome is required")
        if size not in SIZES:
            raise InvalidGoal(f"size must be one of {sorted(SIZES)}: {shown(size)}")
        if not isinstance(priority, int) or isinstance(priority, bool) or not 1 <= priority <= 5:
            raise InvalidGoal(f"priority must be an integer 1-5: {shown(priority)}")
        from .source import validate_source
        validate_source(source)
        checks = self._validate_acceptance(acceptance)
        predicates = G.parse_all(guard)
        if verifier and assignee and apu_type(verifier) == apu_type(assignee):
            raise InvalidGoal(f"verifier {shown(verifier, False)} must not be the assignee {shown(assignee, False)} or its APU")
        if origin is not None:
            parse_ref(origin)

        text(instructions, "instructions", empty=True)
        context_refs = [] if context_refs is None else context_refs
        if conversation:
            c = self._validate_goal_context(actor, conversation, context_refs, write=True)
            if context_revision is None:
                context_revision = c["revision"]
            allowed = c["revision"] if _publishing_revision is None else _publishing_revision
            if type(context_revision) is not int or context_revision != allowed:
                raise Conflict("conversation revision conflict")
        elif context_refs or context_revision is not None:
            raise InvalidGoal("conversation required for context references/revision")
        if type(continuation_depth) is not int or continuation_depth < 0:
            raise InvalidGoal("invalid continuation depth")
        values = dict(queue=queue, goal=goal.strip(), owner=owner, state=state, acceptance=checks,
                      size=size, priority=priority, guard=[str(p) for p in predicates], brief=brief,
                      constraints=constraints, assignee=assignee, assignee_auto=False,
                      verifier=verifier, origin=origin, worker=None, lease_expires=None,
                      evidence=None, result=None, tokens_used=0, half_budget_logged=False, over_budget=False,
                      created_at=self._at(), version=1, claim_generation=0,
                      conversation=conversation, context_revision=context_revision,
                      instructions=instructions, context_refs=context_refs,
                      continuation_depth=continuation_depth, source=source)
        encodable(values, "goal")  # goal, acceptance, guard, brief, constraints, assignee, ...: before the insert
        for field, value in (("assignee", assignee), ("verifier", verifier)):
            if value is not None and identity_problem(value):  # names.py: the rule issue and grant use (task-30151850)
                raise InvalidGoal(f"{field} must be {IDENTITY_RULE}: {shown(value)}")
        detail = {"state": state, "goal": values["goal"]}
        if origin:
            detail["origin"] = origin
        result = self.store.insert_goal(values, "created", actor, self._at(), detail)
        if conversation:
            self.store.put_record("conversation_goal", f"{conversation}:{result.ref}",
                                  {"ref": result.ref}, insert=True)
        return result

    @record_refusals('enqueue', 'queue', reference=False)
    def add_goals(self, actor: str, queue: str, goals: list[dict]) -> list[Goal]:
        """Publish a bounded batch atomically; audit refusals after the rollback."""
        with self.store.transaction():
            rights = self.rights(queue, actor)
            if not rights.intersection({"write", "propose"}):
                raise MissingGrant("write", queue, actor)
            if not isinstance(goals, list) or not 1 <= len(goals) <= 1000:
                raise InvalidGoal("batch requires 1 to 1000 goals")
            results = []
            for item in goals:
                if not isinstance(item, dict):
                    raise InvalidGoal("batch entries must be goal objects")
                fields = dict(item)
                send_from = fields.pop("send_from", None)
                if send_from:  # match the single-goal HTTP endpoint: empty means no origin
                    results.append(self.send(actor, send_from, queue, **fields))
                else:
                    results.append(self.add_goal(actor, queue, **fields))
            return results

    @staticmethod
    def _validate_acceptance(acceptance: Any) -> list[dict[str, Any]]:
        if not isinstance(acceptance, list) or not acceptance:
            raise InvalidGoal("acceptance: a list of checks another identity can run is required")
        out = []
        for i, a in enumerate(acceptance):
            if not isinstance(a, dict) or not isinstance(a.get("check"), str) or not a["check"].strip():
                raise InvalidGoal(f"acceptance[{i}]: expected {{check: str, known_negative?: bool}}")
            if not isinstance(a.get("known_negative", False), bool):
                raise InvalidGoal(f"acceptance[{i}].known_negative must be true or false")
            out.append({"check": a["check"], "known_negative": a.get("known_negative", False)})
        if not any(a["known_negative"] for a in out):
            raise InvalidGoal("acceptance: at least one check must be known_negative: true")
        return out

    def _require_send_source(self, actor: str, from_ref: str) -> None:
        """Existence-blind source check (audit F1, 2026-11-17): a caller with no run right on the
        source queue, who does not own the source goal, gets one MissingGrant whether the queue or
        goal exists or the id is malformed. Only the ref's syntax (queue name) is checked first."""
        queue = ref_queue(from_ref)
        if self.store.get_queue(queue) is not None:
            if "run" in effective_rights(self.rights(queue, actor)):
                return
            if not isinstance(actor, ScopedIdentity):
                try:
                    g = self.store.get_goal(*parse_ref(from_ref))
                except NotFound:
                    g = None
                if g is not None and g.owner == actor:
                    return
        raise MissingGrant("run", queue, actor)

    @record_refusals('enqueue', 'to_queue', reference=False)
    def send(self, actor: str, from_ref: str, to_queue: str, goal: str, **fields: Any) -> Goal:
        """Cross-queue send: a goal in queue A sends a goal into queue B. It lands by the sender's
        own grant on B (todo, proposed or refused) and carries ``origin: A:id``."""
        self._require_send_source(actor, from_ref)
        src = self.get(from_ref)
        src_q = self.queue(src.queue)
        if src.conversation:
            raise InvalidGoal("conversation task requires atomic execution commit for followups")
        if actor != src.worker and not self._is_owner(actor, src_q, src):
            raise RoleRefused("send", src.ref, "worker or owner", actor)
        if src.state in TERMINAL:
            raise StateRefused("send", src.ref, src.state)
        sent = self.add_goal(actor, to_queue, goal, origin=src.ref, **fields)
        self.store.append(self._event(src.queue, src.id, actor, "sent", to=sent.ref,
                                      state=sent.state))
        return sent

    def accept(self, actor: str, goal_ref: str) -> Goal:
        g, q = self._load(goal_ref)
        self._require_owner("accept", actor, q, g)
        if g.state != "proposed":
            raise StateRefused("accept", g.ref, g.state)
        return self._move(g, {"state": "todo"}, [self._event(g.queue, g.id, actor, "accept")])

    def decline(self, actor: str, goal_ref: str, reason: str = "") -> Goal:
        g, q = self._load(goal_ref)
        self._require_owner("decline", actor, q, g)
        if g.state != "proposed":
            raise StateRefused("decline", g.ref, g.state)
        return self._move(g, {"state": "declined"},
                          [self._event(g.queue, g.id, actor, "decline", reason=reason)])

    def _load(self, goal_ref: str) -> tuple[Goal, Queue]:
        g = self.get(goal_ref)
        return g, self.queue(g.queue)

    # guards (§4)

    def guard_holds(self, g: Goal) -> bool:
        try:
            return all(self._holds(G.parse(p)) for p in g.guard)
        except G.InvalidGuard:
            return False  # a stored guard today's rules refuse never holds; it must not stop every claim

    def _holds(self, p: G.Predicate) -> bool:
        if p.name == "goal_done":
            queue, goal_id = parse_ref(p.args[0])
            other = self.store.get_goal(queue, goal_id)
            return other is not None and other.state == "done"
        if p.name == "after":
            return self._now() >= G.parse_utc(p.args[0])
        return bool(self.resolver.resolve(p))

    # leases (§5)

    def sweep(self, queue: str) -> list[str]:
        """Return every in_progress goal whose lease has expired to todo, logging each.
        Called before every claim and worker move; may also be run on a timer."""
        now = self._epoch()
        expired = []
        for g in self.store.list_goals(queue, "in_progress"):
            if g.lease_expires is not None and g.lease_expires <= now:
                ev = self._event(g.queue, g.id, SYSTEM, "lease_expired", worker=g.worker,
                                 lease_expires=g.lease_expires)
                if self.store.cas_update(g.queue, g.id, g.version, self._release_fields(g),
                                         [ev]) is Cas.OK:
                    expired.append(g.ref)
        return expired

    def _claimable_by(self, actor: str, g: Goal) -> bool:
        if g.assignee and g.assignee != actor and g.assignee != apu_type(actor):
            return False
        if g.verifier and apu_type(g.verifier) == apu_type(actor):
            return False  # the verifier never works the goal it closes
        if g.conversation:
            # Claim requires what execution requires (CSO ruling 2026-11-27): input, heartbeat and
            # release on a conversation goal need write on the goal's queue, not only run.
            try:
                self.require_write(actor, g.queue)
                self._conversation_access(actor, g.conversation, write=True)
            except MissingGrant:
                return False
        return self.guard_holds(g)

    def _claim_changes(self, actor: str, g: Goal) -> dict[str, Any]:
        changes: dict[str, Any] = {"state": "in_progress", "worker": actor,
                                   "lease_expires": self._epoch() + self.lease_seconds,
                                   "claim_generation": g.claim_generation + 1}
        if g.conversation:
            c = self._validate_goal_context(actor, g.conversation, g.context_refs)
            changes["context_revision"] = c["revision"]
        if not g.assignee:
            changes.update(assignee=actor, assignee_auto=True)
        return changes

    @record_refusals('claim', 'queue', reference=False)
    def claim_next(self, actor: str, queue: str) -> Goal | None:
        """Give the worker the highest-priority, then oldest, todo whose guard holds.
        Returns None if nothing is claimable or the queue is at its WIP limit."""
        self.require_access(actor, queue, "run")  # grant before lookup (audit F2)
        q = self.queue(queue)
        self.sweep(queue)
        for g in self.store.list_goals(queue, "todo"):
            if not self._claimable_by(actor, g):
                continue
            ev = self._event(g.queue, g.id, actor, "claim", lease_seconds=self.lease_seconds,
                             claim_generation=g.claim_generation + 1)
            result = self.store.cas_update(g.queue, g.id, g.version, self._claim_changes(actor, g),
                                           [ev], wip_limit=q.wip)
            if result is Cas.OK:
                return self.get(g.ref)
            if result is Cas.WIP_FULL:
                return None
            # Cas.CONFLICT: another worker took it first; try the next one
        return None

    @record_refusals('claim', 'goal_ref', reference=True)
    def claim(self, actor: str, goal_ref: str) -> Goal:
        g, q = self._load(goal_ref)
        self.require_access(actor, q.name, "run")
        if g.conversation:
            # Before any sweep, state check or event: first the refusal goal_read gives this caller
            # (a by-ref claim reveals no more than GET), then write on T and C, as execution needs.
            self.goal_read(actor, g)
            self.require_write(actor, g.queue)
            self._conversation_access(actor, g.conversation, write=True)
        self.sweep(q.name)
        g = self.get(goal_ref)
        if g.state != "todo":
            raise StateRefused("claim", g.ref, g.state)
        if not self._claimable_by(actor, g):
            raise RoleRefused("claim", g.ref, "a worker it is claimable by", actor,
                              "assignee, verifier or guard excludes it")
        ev = self._event(g.queue, g.id, actor, "claim", lease_seconds=self.lease_seconds,
                         claim_generation=g.claim_generation + 1)
        return self._move(g, self._claim_changes(actor, g), [ev], wip_limit=q.wip)

    @record_refusals('heartbeat', 'goal_ref', reference=True)
    @fenced_worker
    def heartbeat(self, actor: str, goal_ref: str, claim_generation: int | None = None) -> Goal:
        g = self._worker_goal("heartbeat", actor, goal_ref, claim_generation)
        expires = self._epoch() + self.lease_seconds
        return self._move(g, {"lease_expires": expires},
                          [self._event(g.queue, g.id, actor, "heartbeat", lease_expires=expires,
                                       claim_generation=claim_generation)])

    @record_refusals('release', 'goal_ref', reference=True)
    @fenced_worker
    def release(self, actor: str, goal_ref: str, note: str = "",
                claim_generation: int | None = None, *, reason_code: str | None = None,
                retry_after: str | None = None) -> Goal:
        g = self._worker_goal("release", actor, goal_ref, claim_generation)
        problem = release_metadata_problem(reason_code, retry_after)
        if problem:
            raise InvalidGoal(problem)
        detail = {"note": note, "claim_generation": claim_generation}
        if reason_code is not None:
            detail["reason_code"] = reason_code
        if retry_after is not None:
            detail["retry_after"] = retry_after
        return self._move(g, self._release_fields(g),
                          [self._event(g.queue, g.id, actor, "release", **detail)])

    def _worker_goal(self, action: str, actor: str, goal_ref: str,
                     claim_generation: int | None = None) -> Goal:
        g, q = self._load(goal_ref)
        self.sweep(q.name)
        g = self.get(goal_ref)
        self._require_worker(action, actor, g, claim_generation)
        if g.state != "in_progress":
            raise StateRefused(action, g.ref, g.state)
        return g

    # close (§5)

    @record_refusals('close', 'goal_ref', reference=True)
    def evidence(self, actor: str, goal_ref: str, evidence: Any, result: Any = None,
                 claim_generation: int | None = None) -> Goal:
        """Worker hands the goal to testing with evidence (sha, URL, command output) and, optionally,
        its ``result``, which replaces any earlier one. The log keeps the result's size and sha256,
        never its content (docs/design/result-field.md)."""
        g = self._worker_goal("evidence", actor, goal_ref, claim_generation)
        if g.conversation:
            raise InvalidGoal("conversation task requires atomic execution commit")
        if not evidence:
            raise InvalidGoal("evidence is required (sha, URL, command output)")
        detail: dict[str, Any] = {"evidence": evidence, "claim_generation": claim_generation}
        if isinstance(evidence, dict) and "answer" in evidence:
            detail["evidence"] = {**evidence, "answer": answer_record(evidence["answer"])}
            # Distinguish a new summary from a historical answer that itself had
            # bytes/sha256 keys. Old events stay append-only and are never migrated.
            detail["evidence_answer_digest"] = True
        if result is not None:
            detail["result"] = self._result_record(result)
        elif g.result is not None:
            detail["result"] = None  # this evidence clears the earlier result; the log shows it
        return self._move(g, {"state": "testing", "evidence": evidence, "result": result,
                              "lease_expires": None},
                          [self._event(g.queue, g.id, actor, "evidence", **detail)])

    def _result_record(self, result: Any) -> dict[str, Any]:
        """Validate a result and return what the log records about it: media type, bytes, sha256
        of its canonical UTF-8 JSON encoding (``result_bytes``)."""
        if not isinstance(result, dict) or set(result) != {"media_type", "content"}:
            raise InvalidGoal("result must be an object with exactly media_type and content")
        media_type, content = result["media_type"], result["content"]
        if media_type not in RESULT_MEDIA_TYPES:
            raise InvalidGoal(f"result media_type must be one of {RESULT_MEDIA_TYPES}")
        if content is None:
            raise InvalidGoal("result content is required")
        if media_type != "application/json" and not isinstance(content, str):
            raise InvalidGoal(f"result content for {media_type} must be a string")
        try:
            data = result_bytes(result)
        except ValueError:
            raise InvalidGoal("result must be finite JSON") from None
        if len(data) > self.max_result_bytes:
            raise ResultTooLarge(f"result is {len(data)} bytes; the limit is {self.max_result_bytes}")
        return {"media_type": media_type, "bytes": len(data), "sha256": result_sha256(result)}

    @record_refusals('block', 'goal_ref', reference=True)
    @fenced_worker
    def block(self, actor: str, goal_ref: str, kind: str, note: str = "",
              claim_generation: int | None = None) -> Goal:
        g = self._worker_goal("block", actor, goal_ref, claim_generation)
        if kind not in BLOCK_KINDS:
            raise InvalidGoal(f"block kind must be one of {BLOCK_KINDS}: {shown(kind)}")
        return self._move(g, {"state": "blocked"},
                          [self._event(g.queue, g.id, actor, "block", kind=kind, note=note,
                                       claim_generation=claim_generation)])

    def unblock(self, actor: str, goal_ref: str, note: str = "") -> Goal:
        """Owner, once the money/credential lands: back to in_progress if the lease is live
        (and the queue has a WIP slot), else to todo."""
        g, q = self._load(goal_ref)
        self._require_owner("unblock", actor, q, g)
        if g.state != "blocked":
            raise StateRefused("unblock", g.ref, g.state)
        live = g.lease_expires is not None and g.lease_expires > self._epoch()
        if live:
            ev = self._event(g.queue, g.id, actor, "unblock", to="in_progress", note=note)
            result = self.store.cas_update(g.queue, g.id, g.version, {"state": "in_progress"}, [ev],
                                           wip_limit=q.wip)
            if result is Cas.OK:
                return self.get(g.ref)
            if result is Cas.CONFLICT:
                raise Conflict(f"conflict: {g.ref} changed since version {g.version}")
        return self._move(g, self._release_fields(g),
                          [self._event(g.queue, g.id, actor, "unblock", to="todo", note=note)])

    def _require_verifier(self, action: str, actor: str, g: Goal) -> None:
        if isinstance(actor, ScopedIdentity):
            self.require_access(actor, g.queue, "verify")
        worker = g.worker or ""
        if actor == worker or apu_type(actor) == apu_type(worker):
            raise RoleRefused(action, g.ref, "verifier", actor,
                              f"the verifier must differ from worker {shown(worker, False)} and its APU "
                              f"{shown(apu_type(worker), False)}")
        if g.verifier:
            if actor != g.verifier:
                raise RoleRefused(action, g.ref, "verifier", actor, f"the verifier is {shown(g.verifier, False)}")
        elif "verify" not in self.rights(g.queue, actor):
            raise MissingGrant("verify", g.queue, actor)

    @record_refusals('verify', 'goal_ref', reference=True)
    def pass_(self, actor: str, goal_ref: str, note: str = "") -> Goal:
        """Verifier, after running the acceptance itself, closes the goal."""
        g = self.get(goal_ref)
        self._require_verifier("pass", actor, g)
        if g.state != "testing":
            raise StateRefused("pass", g.ref, g.state)
        done = self._move(g, {"state": "done"}, [self._event(g.queue, g.id, actor, "pass", note=note,
                                                                result_sha256=result_sha256(g.result))])
        self._notify_origin(done, actor)
        return done

    @record_refusals('verify', 'goal_ref', reference=True)
    def fail(self, actor: str, goal_ref: str, note: str = "") -> Goal:
        """Verifier sends the goal back to its worker with a fresh lease."""
        g = self.get(goal_ref)
        self._require_verifier("fail", actor, g)
        if g.state != "testing":
            raise StateRefused("fail", g.ref, g.state)
        if g.conversation:
            # The rejected response remains immutable history; correcting it requires a
            # fresh claim and therefore a new fenced execution generation.
            return self._move(g, {**self._release_fields(g), "evidence": None},
                              [self._event(g.queue, g.id, actor, "fail", note=note, to="todo")])
        return self._move(g, {"state": "in_progress",
                              "lease_expires": self._epoch() + self.lease_seconds},
                          [self._event(g.queue, g.id, actor, "fail", note=note)])

    def override(self, actor: str, goal_ref: str, reason: str) -> Goal:
        """Owner moves testing/in_progress to done; the reason is logged."""
        g, q = self._load(goal_ref)
        self._require_owner("override", actor, q, g)
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidGoal("override needs a reason; it is logged")
        if g.state not in ("testing", "in_progress"):
            raise StateRefused("override", g.ref, g.state)
        done = self._move(g, {"state": "done", "lease_expires": None},
                          [self._event(g.queue, g.id, actor, "override", reason=reason.strip(),
                                       result_sha256=result_sha256(g.result),
                                       from_state=g.state)])
        self._notify_origin(done, actor)
        return done

    def cancel(self, actor: str, goal_ref: str, reason: str = "") -> Goal:
        g, q = self._load(goal_ref)
        extra: dict[str, Any] = {}
        if not self._is_owner(actor, q, g):
            # The owner of a conversation's queue may cancel a goal bound to that conversation in any queue:
            # a pending bound goal shapes every compaction and commit there.
            conv_queue = g.conversation.split(":")[0] if g.conversation else None
            if conv_queue is None or not self._is_owner(actor, self.queue(conv_queue)):
                self._require_owner("cancel", actor, q, g)
            extra["as"] = "conversation owner"
        if g.state in TERMINAL:
            raise StateRefused("cancel", g.ref, g.state)
        return self._move(g, {"state": "cancelled", "lease_expires": None},
                          [self._event(g.queue, g.id, actor, "cancel", reason=reason,
                                       from_state=g.state, **extra)])

    def _notify_origin(self, done: Goal, actor: str) -> None:
        """When a sent goal is done in B, A's goal is notified (a goal_done(B:id) guard in A
        now holds)."""
        if not done.origin:
            return
        queue, goal_id = parse_ref(done.origin)
        if self.store.get_goal(queue, goal_id) is not None:
            self.store.append(self._event(queue, goal_id, actor, "sent_goal_done", goal=done.ref))

    # budget (§5)

    @record_refusals('usage', 'goal_ref', reference=True)
    @fenced_worker
    def report_usage(self, actor: str, goal_ref: str, tokens: int,
                     claim_generation: int | None = None) -> Goal:
        g = self.get(goal_ref)
        self._require_worker("report usage", actor, g, claim_generation)
        if not isinstance(tokens, int) or tokens < 0:
            raise InvalidGoal(f"tokens must be a non-negative integer: {shown(tokens)}")
        used = g.tokens_used + tokens
        if used > MAX_INTEGER:
            raise InvalidGoal(f"tokens: the goal's total would exceed {MAX_INTEGER}")
        changes: dict[str, Any] = {"tokens_used": used}
        events = [self._event(g.queue, g.id, actor, "usage", tokens=tokens, total=used,
                              budget=g.budget, claim_generation=claim_generation)]
        if not g.half_budget_logged and g.evidence is None and used * 2 >= g.budget:
            changes["half_budget_logged"] = True
            events.append(self._event(g.queue, g.id, actor, "progress", note="half budget, no evidence",
                                      total=used, budget=g.budget))
        if not g.over_budget and used > g.budget:
            changes["over_budget"] = True
            events.append(self._event(g.queue, g.id, actor, "over_budget", total=used,
                                      budget=g.budget))
        return self._move(g, changes, events)
