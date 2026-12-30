"""G032 durable execution records. All publication and continuation writes are atomic.

Queue write grants authorize execution; write or verify grants authorize history reads.
No URL/file context is fetched: context references resolve only to immutable supplied content.
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import wraps
from dataclasses import asdict

from .errors import Conflict, InvalidGoal, MissingGrant, NotFound, StateRefused, RevisionConflict, StaleClaim
from .refusals import record_refusals

IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
MAX_FOLLOWUPS = 16
MAX_DEPTH = 32
MAX_PAYLOAD = 1_000_000


def identifier(value, field):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise InvalidGoal(f"{field}: expected 1-128 letters, digits, dot, dash or underscore")
    return value


def encodable(value, field):
    """Refuse a lone UTF-16 surrogate anywhere in a JSON value. JSON escapes it, so the store would
    keep it, but no response holding it can be encoded as UTF-8: every later read would fail."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidGoal(f"{field}: text must be valid Unicode; a lone surrogate is refused") from None
    except (TypeError, ValueError):
        pass  # not JSON at all: the field's own validation names that
    return value


def text(value, field, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise InvalidGoal(f"{field}: non-empty text required")
    if len(value) > MAX_PAYLOAD:
        raise InvalidGoal(f"{field}: content limit exceeded")
    return encodable(value, field)


def fenced_worker(method):
    @wraps(method)
    def wrapped(self, actor, goal_ref, *args, claim_generation=None, **kwargs):
        # The generation is always passed on: the core method fences every goal with it (apuq#33);
        # a conversation goal additionally requires it and a live, accessible lease (apuq#12).
        from .core import ref_queue
        # Grant on the ref's queue (syntax only) before any id parse or lookup (audit F2/F3).
        self.require_access(actor, ref_queue(goal_ref), "run")
        if not self.get(goal_ref).conversation:
            return method(self, actor, goal_ref, *args, claim_generation=claim_generation, **kwargs)
        with self.store.transaction():
            self._execution_lease(actor, goal_ref, claim_generation)
            return method(self, actor, goal_ref, *args, claim_generation=claim_generation, **kwargs)
    return wrapped


class Conversations:
    def require_read(self, actor, queue):
        if not self.rights(queue, actor).intersection({"write", "verify"}):
            raise MissingGrant("write or verify", queue, actor)

    def require_write(self, actor, queue):
        if "write" not in self.rights(queue, actor):
            raise MissingGrant("write", queue, actor)

    def _conversation(self, ref):
        if not isinstance(ref, str) or ref.count(":") != 1:
            raise InvalidGoal("conversation: expected queue:id")
        queue, name = ref.split(":")
        identifier(queue, "queue")
        identifier(name, "conversation id")
        value = self.store.get_record("conversation", ref)
        if value is None:
            raise NotFound("conversation not found")
        return value

    def _require_conversation_grant(self, actor, ref, *, write=False):
        # This check also runs before enqueue reveals its queue protocol.
        if not isinstance(ref, str) or ref.count(":") != 1:
            raise InvalidGoal("conversation: expected queue:id")
        queue = ref.split(":")[0]
        (self.require_write if write else self.require_read)(actor, queue)

    def _conversation_access(self, actor, ref, *, write=False):
        # Check grants BEFORE loading protected records.
        self._require_conversation_grant(actor, ref, write=write)
        c = self._conversation(ref)
        # A conversation aggregates cross-queue receipts. Apply the same read boundary
        # on every route (history, execution input, goal/log and direct receipt).
        for receipt in self.store.list_records("conversation_commit", ref + ":"):
            self.require_read(actor, receipt["goal"].split(":")[0])
            for followup in receipt["followups"]:
                self.require_read(actor, followup["queue"])
        return c

    def create_conversation(self, actor, queue, *, id, objective, instructions,
                            context=None, messages=None, required_markers=None,
                            context_budget_chars=64000, max_followups=16, max_depth=32):
        # A queue name has no length bound, a conversation reference allows 128: check before the write,
        # by the rule every read of the reference applies, or the stored conversation is unreadable.
        identifier(queue, "queue")
        identifier(id, "conversation id")
        text(objective, "objective")
        text(instructions, "instructions", empty=True)
        context = context or {}
        if not isinstance(context, dict):
            raise InvalidGoal("context: object of reference names to text required")
        for name, content in context.items():
            identifier(name, "context ref")
            text(content, "context content")
        messages = messages or []
        if not isinstance(messages, list) or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                or m["role"] not in {"user", "assistant", "system"} for m in messages):
            raise InvalidGoal("messages: role/content objects required")
        for m in messages:
            text(m["content"], "message content")
        required_markers = required_markers or []
        if not isinstance(required_markers, list):
            raise InvalidGoal("required_markers: list required")
        for marker in required_markers:
            text(marker, "required marker")
        for value, field, lower, upper in [(context_budget_chars, "context_budget_chars", 1, MAX_PAYLOAD),
                (max_followups, "max_followups", 0, MAX_FOLLOWUPS), (max_depth, "max_depth", 0, MAX_DEPTH)]:
            if type(value) is not int or not lower <= value <= upper:
                raise InvalidGoal(f"{field}: out of bounds")
        ref = f"{queue}:{id}"
        c = dict(ref=ref, queue=queue, id=id, revision=0, objective=objective,
                 instructions=instructions, context=context, required_markers=required_markers,
                 context_budget_chars=context_budget_chars, max_followups=max_followups, max_depth=max_depth)
        revision = dict(revision=0, messages=messages, summary=None, commit_id=None)
        if len(json.dumps([c, revision], ensure_ascii=False)) > MAX_PAYLOAD:
            raise InvalidGoal("conversation: content limit exceeded")
        with self.store.transaction():
            self.require_write(actor, queue)
            if self.store.get_record("conversation", ref):
                raise Conflict("conversation exists")
            self.store.put_record("conversation", ref, c, insert=True)
            self.store.put_record("revision", f"{ref}:0", revision, insert=True)
            self.store.append(self._event(queue, None, actor, "conversation_created", conversation=ref))
        return self.get_conversation(actor, ref)

    def get_conversation(self, actor, ref):
        with self.store.transaction():
            c = self._conversation_access(actor, ref)
            revisions = sorted(self.store.list_records("revision", ref + ":"), key=lambda r: r["revision"])
            # Immutable revisions and commits are both exposed; compaction never deletes them.
            commits = self.store.list_records("conversation_commit", ref + ":")
            return {**c, "revisions": revisions, "commits": commits}

    def _validate_goal_context(self, actor, conversation, context_refs, *, write=False):
        # Binding a goal (add_goal) needs write: a pending bound goal's goal and instructions become required
        # markers of every compaction and must fit the budget on every commit.
        c = self._conversation_access(actor, conversation, write=write)
        if not isinstance(context_refs, list):
            raise InvalidGoal("context_refs: list required")
        for key in context_refs:
            identifier(key, "context ref")
            if key not in c["context"]:
                raise InvalidGoal("required context reference not found")
        return c

    def goal_read(self, actor, goal):
        if goal.conversation:
            self.require_read(actor, goal.queue)
            self._conversation_access(actor, goal.conversation)
        return goal

    def execution_input(self, actor, goal_ref, claim_generation):
        with self.store.transaction():
            g = self._execution_lease(actor, goal_ref, claim_generation)
            if not g.conversation:
                raise InvalidGoal("goal has no conversation")
            c = self._validate_goal_context(actor, g.conversation, g.context_refs)
            r = self.store.get_record("revision", f"{g.conversation}:{c['revision']}")
            if r is None:
                raise Conflict("required conversation revision missing")
            return self._input_payload(g, c, r)

    def _input_payload(self, g, c, r):
        value = self._input_measured(g, c, r)
        if value["input_chars"] > c["context_budget_chars"]:
            raise InvalidGoal("required input exceeds context_budget_chars; explicit compaction required")
        return value

    def _input_measured(self, g, c, r):
        # Size-only: the payload, its size and the recommendation, without the budget refusal (CSO-2 B2).
        # Task instructions and referenced material are never replaced by a summary.
        value = dict(goal=g.goal, instructions=g.instructions, brief=g.brief,
                     constraints=g.constraints, conversation=g.conversation,
                     revision=r["revision"], claim_generation=g.claim_generation,
                     objective=c["objective"], conversation_instructions=c["instructions"],
                     context={key: c["context"][key] for key in g.context_refs},
                     summary=r["summary"], messages=r["messages"])
        value["input_chars"] = len(json.dumps(value, ensure_ascii=False, sort_keys=True))
        value["context_budget_chars"] = c["context_budget_chars"]
        value["compaction_recommended"] = value["input_chars"] >= int(c["context_budget_chars"] * .7)
        return value

    def _execution_lease(self, actor, goal_ref, generation):
        from .core import ref_queue
        # Derive the queue from syntax, never from a protected goal lookup; rights() is existence-blind.
        self.require_write(actor, ref_queue(goal_ref))
        g = self.get(goal_ref)
        if g.conversation:
            self._conversation_access(actor, g.conversation, write=True)
        if type(generation) is not int or generation != g.claim_generation:
            # Required on a conversation goal (an omitted one is refused too); the same 409 StaleClaim,
            # with the current generation, as apuq#33 gives every goal.
            raise StaleClaim(g.ref, g.claim_generation, generation)
        self._require_worker("execution", actor, g, generation)
        if g.state != "in_progress" or g.lease_expires is None or g.lease_expires <= self._epoch():
            raise Conflict("execution lease is not live")
        return g

    def get_commit(self, actor, goal_ref, commit_id):
        from .core import ref_queue
        identifier(commit_id, "commit_id")
        with self.store.transaction():
            self.require_read(actor, ref_queue(goal_ref))
            g = self.get(goal_ref)
            if g.conversation:
                self._conversation_access(actor, g.conversation)
            result = self.store.get_record("commit", f"{goal_ref}:{commit_id}")
            if result is None:
                raise NotFound("commit not found")
            # Read-back has the same follow-up authorization boundary as first publication.
            for follow in result["result"]["followups"]:
                self.require_read(actor, follow["queue"])
            return result["result"]

    # A commit is a worker move: its 403/409 refusals (StaleClaim included) are audited like close's.
    @record_refusals('commit', 'goal_ref', reference=True)
    def commit_execution(self, actor, goal_ref, *, commit_id, claim_generation, expected_revision,
                         response, followups=None, compaction=None):
        from .core import ref_queue
        identifier(commit_id, "commit_id")
        text(response, "response")
        followups = [] if followups is None else followups
        if not isinstance(followups, list) or len(followups) > MAX_FOLLOWUPS:
            raise InvalidGoal("followups: bounded list required")
        request = dict(commit_id=commit_id, claim_generation=claim_generation,
                       expected_revision=expected_revision, response=response,
                       followups=followups, compaction=compaction)
        try:
            encoded = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise InvalidGoal("commit: finite JSON values required") from None
        if len(encoded) > MAX_PAYLOAD:
            raise InvalidGoal("commit: content limit exceeded")
        encodable(request, "commit")
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        with self.store.transaction():
            # Check write from the ref's syntax before any goal lookup, so existing, missing and malformed
            # ids, and missing queues, answer alike (rights() is existence-blind).
            self.require_write(actor, ref_queue(goal_ref))
            g = self.get(goal_ref)
            if not g.conversation:
                raise InvalidGoal("goal has no conversation")
            c = self._conversation_access(actor, g.conversation, write=True)
            previous = self.store.get_record("commit", f"{goal_ref}:{commit_id}")
            if previous:
                if previous["actor"] != actor or previous["fingerprint"] != fingerprint:
                    raise Conflict("commit_id already used for a different request or actor")
                return self.get_commit(actor, goal_ref, commit_id)
            g = self._execution_lease(actor, goal_ref, claim_generation)
            if g.over_budget:
                raise InvalidGoal("execution token budget exceeded")
            if self.store.get_record("execution", f"{goal_ref}:{claim_generation}"):
                raise Conflict("execution already published")
            if type(expected_revision) is not int or expected_revision != c["revision"]:
                raise RevisionConflict(c["revision"])
            self._validate_goal_context(actor, g.conversation, g.context_refs)
            if len(followups) > c["max_followups"] or (followups and g.continuation_depth >= c["max_depth"]):
                raise InvalidGoal("continuation limit exceeded")
            old = self.store.get_record("revision", f"{g.conversation}:{c['revision']}")
            if old is None:
                raise Conflict("required conversation revision missing")
            revision = c["revision"] + 1
            # The turn's own text joins the history before its answer, so a later turn sees what was asked
            # (G101 J15 S1): before, only the answer was kept and the user's words lived in the goal alone.
            # Only an owner's turn (start or say: no origin, depth 0) is a user turn. A follow-up was written by
            # the model in an earlier commit; its text stays out of the history so model words never carry user
            # authority. Revisions committed before S1 hold assistant-only history.
            owner_turn = g.origin is None and g.continuation_depth == 0
            messages = [*old["messages"], *([{"role": "user", "content": g.goal}] if owner_turn else []),
                        {"role": "assistant", "content": response}]
            summary = old["summary"]
            created = []
            # Nested add_goal writes share this transaction; one refused follow-up rolls back all.
            for f in followups:
                if not isinstance(f, dict) or not {"queue", "goal", "acceptance"} <= set(f):
                    raise InvalidGoal("followup: queue, goal and acceptance required")
                if set(f) - {"queue", "goal", "acceptance", "instructions", "context_refs", "assignee", "verifier", "priority", "size", "constraints"}:
                    raise InvalidGoal("followup: unknown field")
                identifier(f["queue"], "followup queue")
                for name in ("instructions", "constraints"):
                    if name in f:
                        text(f[name], f"followup {name}", empty=True)
                for name in ("assignee", "verifier"):
                    if f.get(name) is not None:
                        text(f[name], f"followup {name}")
                self.require_write(actor, f["queue"])
                fields = {k: v for k, v in f.items() if k not in {"queue", "goal"}}
                child = self.add_goal(actor, f["queue"], f["goal"], **fields,
                                      conversation=g.conversation, context_revision=revision,
                                      origin=g.ref, continuation_depth=g.continuation_depth + 1,
                                      _publishing_revision=revision)
                created.append({"ref": child.ref, "queue": child.queue})
            if compaction is not None:
                if not isinstance(compaction, dict) or set(compaction) != {"requested_by_model", "summary"} or compaction["requested_by_model"] is not True:
                    raise InvalidGoal("compaction: explicit requested_by_model=true and summary required")
                summary = text(compaction["summary"], "compaction summary")
                # Required markers are declared constraints, not a claim of semantic equivalence.
                required = list(c["required_markers"])
                for binding in self.store.list_records("conversation_goal", g.conversation + ":"):
                    task = self.get(binding["ref"])
                    if task.ref != g.ref and task.state not in {"done", "declined", "cancelled"}:
                        required.extend([task.goal, task.instructions])
                if any(marker and marker not in summary for marker in required):
                    raise InvalidGoal("compaction omits a required marker or pending instruction")
                before_size = len(json.dumps({"summary": old["summary"], "messages": messages}, ensure_ascii=False))
                after_size = len(json.dumps({"summary": summary, "messages": []}, ensure_ascii=False))
                if after_size >= before_size:
                    raise InvalidGoal("compaction must reduce history size")
                messages = []
                preserved = dict(objective=c["objective"], instructions=c["instructions"],
                                 context=c["context"], summary=summary)
                if len(json.dumps(preserved, ensure_ascii=False)) > c["context_budget_chars"]:
                    raise InvalidGoal("compaction exceeds context_budget_chars")
            # S2 (J15 GAP-4): keep the size and recommendation of the input this worker was given. The revision is
            # fixed by expected_revision, so this is the same input /input answered or refused. Size-only: an input
            # already over budget is the case /input sends to compaction, so measuring it must not refuse (CSO-2 B2).
            seen = self._input_measured(g, c, old)
            record = dict(revision=revision, messages=messages, summary=summary, commit_id=commit_id,
                          source_revision=expected_revision, response=response, goal=g.ref,
                          actor=actor, compacted=compaction is not None, input_chars=seen["input_chars"],
                          compaction_recommended=seen["compaction_recommended"])
            # Reject publication that would strand the next task behind the hard budget.
            # The worker can ask its model for compaction while its original input still fits.
            self._input_payload(g, c, record)
            for binding in self.store.list_records("conversation_goal", g.conversation + ":"):
                pending = self.get(binding["ref"])
                if pending.ref != g.ref and pending.state not in {"done", "declined", "cancelled"}:
                    self._input_payload(pending, c, record)
            self.store.put_record("revision", f"{g.conversation}:{revision}", record, insert=True)
            self.store.put_record("conversation", g.conversation, {**c, "revision": revision})
            result = dict(commit_id=commit_id, actor=actor, request_sha256=fingerprint, goal=g.ref, conversation=g.conversation,
                          revision=revision, claim_generation=claim_generation,
                          response=response, followups=created, state="testing")
            self._move(g, {"state": "testing", "evidence": {"commit_id": commit_id,
                        "conversation": g.conversation, "revision": revision}, "lease_expires": None},
                       [self._event(g.queue, g.id, actor, "execution_committed", commit_id=commit_id,
                                    conversation=g.conversation, revision=revision, followups=created)])
            self.store.put_record("commit", f"{goal_ref}:{commit_id}",
                                  {"actor": actor, "fingerprint": fingerprint, "result": result}, insert=True)
            self.store.put_record("execution", f"{goal_ref}:{claim_generation}", result, insert=True)
            self.store.put_record("conversation_commit", f"{g.conversation}:{revision:012d}", result, insert=True)
            return result
