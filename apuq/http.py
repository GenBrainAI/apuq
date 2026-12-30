"""The queue over HTTP (goal G006): a FastAPI app over the core, one identity per caller.

The caller's identity comes only from ``Authorization: Bearer <token>``, looked up in a token map
(token -> identity). Handlers translate requests into core calls and the core's refusals into
statuses (``APUQError.status``); no queue rule is decided here.
"""

from __future__ import annotations

import re
import threading
from dataclasses import asdict
from typing import Any, Literal, Mapping

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import __version__
from . import schemas as S
from .core import APUQ, ref_queue
from .errors import APUQError, InvalidGoal, MissingGrant, RoleRefused, RevisionConflict, StaleClaim
from .guards import Resolver
from .model import RESULT_MEDIA_TYPES, WIP, Goal, Queue, ScopedIdentity
from .model import RELEASE_REASONS, release_metadata_problem
from .names import IDENTITY_RULE, identity_problem, redacted, shown
from .store import SQLiteStore
from .bearer import (  # noqa: F401 - re-exported: apuq.http keeps every name it had
    HASH_PATTERN, TOKEN_PATTERN, TOKENS_ENV, Unauthorized, authenticate_token, load_tokens,
    validate_token_hashes, _unique_object)


BATCH_MAX_BYTES = 8 * 1024 * 1024


class BatchBodyLimit:
    """Bound the batch body before FastAPI parses it, including chunked requests.

    Buffer only this route, at most 8 MiB. Do not trust Content-Length alone.
    Reject before any core write, without logging caller-controlled bytes.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        # A mounted application retains the full path; match the same route-relative
        # path as the router, without stripping a merely similar prefix.
        root_path = scope.get("root_path", "")
        if root_path and path.startswith(root_path):
            if path == root_path:
                path = ""
            elif path[len(root_path):].startswith("/"):
                path = path[len(root_path):]
        path = path.rstrip("/")
        is_batch = (scope.get("type") == "http" and scope.get("method") == "POST"
                    and re.fullmatch(r"/queues/[^/]+/goals/batch", path))
        if not is_batch:
            return await self.app(scope, receive, send)
        response = JSONResponse({"detail": "batch body exceeds 8 MiB", "error": "InvalidGoal"}, status_code=413)
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    over = int(value) > BATCH_MAX_BYTES
                except ValueError:
                    over = True
                if over:
                    return await response(scope, receive, send)
        chunks, length = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            length += len(chunk)
            if length > BATCH_MAX_BYTES:
                return await response(scope, receive, send)
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        payload = b"".join(chunks)
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}

        await self.app(scope, bounded_receive, send)


# request bodies

class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QueueIn(_Body):
    name: str
    domain: str = ""
    apu_type: str | None = None
    wip: int = Field(WIP, ge=1)
    protocol: str = "goals"


class GoalIn(_Body):
    goal: str
    acceptance: list[dict[str, Any]]
    size: str = "M"
    priority: int = 3
    guard: list[str] | str | None = None
    brief: str = ""
    constraints: str = ""
    assignee: str | None = None
    verifier: str | None = None
    owner: str | None = None
    conversation: str | None = None
    context_revision: int | None = None
    instructions: str = ""
    context_refs: list[str] = Field(default_factory=list)
    initially_blocked: bool = Field(default=False, strict=True)
    source: dict[str, str] | None = Field(default=None, description="Input row, at most 64 string cells and 16 KiB UTF-8 JSON; key order preserved.")

    @field_validator("source", mode="before")
    @classmethod
    def source_bounds(cls, value):
        from .source import validate_source
        try:
            validate_source(value)
        except InvalidGoal:
            raise ValueError("source must contain at most 64 string cells and 16 KiB of JSON") from None
        return value

    send_from: str | None = None  # queue:id of the caller's goal this one is sent from (origin)


class BatchIn(_Body):
    goals: list[GoalIn] = Field(min_length=1, max_length=1000)


class CredentialIn(_Body):
    identity: str
    rights: list[str]


class GrantIn(_Body):
    principal: str
    right: str


ACTIONS = ("evidence", "pass", "fail", "release", "heartbeat", "block", "unblock", "accept",
           "decline", "override", "cancel", "usage")


class Result(_Body):
    """A goal's output, set by its worker with ``evidence`` (docs/design/result-field.md)."""
    media_type: Literal[RESULT_MEDIA_TYPES]  # type: ignore[valid-type]
    content: Any = Field(description="A string, or any JSON value for application/json.")


class TransitionIn(_Body):
    action: Literal[ACTIONS]  # type: ignore[valid-type]
    note: str = ""
    reason: str = ""
    evidence: Any = None
    result: Result | None = None  # only with action "evidence"
    # Claim fencing: the generation the worker's claim returned; strict, so "1", 1.0 or true is 422.
    claim_generation: int | None = Field(default=None, strict=True, ge=0)
    kind: str | None = None
    tokens: int | None = None
    reason_code: Literal[RELEASE_REASONS] | None = None  # type: ignore[valid-type]
    retry_after: str | None = Field(default=None, description="ISO-8601 UTC timestamp; only for a limit release.")

    @model_validator(mode="after")
    def release_metadata(self):
        if self.action != "release" and (self.reason_code is not None or self.retry_after is not None):
            raise ValueError("reason_code and retry_after are only accepted with release")
        problem = release_metadata_problem(self.reason_code, self.retry_after)
        if problem:
            raise ValueError(problem)
        return self


class ConversationIn(_Body):
    id: str
    objective: str
    instructions: str = ""
    context: dict[str, str] = Field(default_factory=dict)
    messages: list[dict[str, str]] = Field(default_factory=list)
    required_markers: list[str] = Field(default_factory=list)
    context_budget_chars: int = 64000
    max_followups: int = 16
    max_depth: int = 32


class CommitIn(_Body):
    commit_id: str
    claim_generation: int = Field(strict=True)
    expected_revision: int = Field(strict=True)
    response: str
    followups: list[dict[str, Any]] = Field(default_factory=list)
    compaction: dict[str, Any] | None = None


WORKER_ACTIONS = ("heartbeat", "evidence", "release", "block", "usage")  # fenced by claim_generation


# responses

def goal_out(g: Goal) -> dict[str, Any]:
    return {"ref": g.ref, **asdict(g)}


def queue_out(q: Queue) -> dict[str, Any]:
    return asdict(q)


def _error(status: int, e: Exception, **extra: Any) -> JSONResponse:
    return JSONResponse({"detail": str(e), "error": type(e).__name__, **extra}, status_code=status)


def create_app(db_path: str, tokens: Mapping[str, str], resolver: Resolver | None = None,
               enable_mcp: bool = False, **apuq_options: Any) -> FastAPI:
    """An app serving the queue store at ``db_path`` to the identities in ``tokens``.

    Each server thread opens its own SQLiteStore on the file, so concurrent requests race in the
    store's compare-and-set, not behind one connection. ``:memory:`` shares one store instead.
    """
    tokens = validate_token_hashes(tokens)
    if db_path != ":memory:":
        # Finish schema creation/migration before the listener reports readiness.
        # Otherwise the first requests race DDL in their per-thread stores, and
        # health/whoami can succeed before the database is even usable.
        initial_store = SQLiteStore(db_path)
        initial_store.close()
    from .credentials import Credentials
    credentials = Credentials(db_path, tokens)
    local = threading.local()
    shared = APUQ(SQLiteStore(db_path), resolver=resolver, **apuq_options) \
        if db_path == ":memory:" else None

    def service() -> APUQ:
        if shared is not None:
            return shared
        if not hasattr(local, "apuq"):
            local.apuq = APUQ(SQLiteStore(db_path), resolver=resolver, **apuq_options)
        return local.apuq

    def caller(request: Request) -> str:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise Unauthorized("missing bearer token")
        return credentials.authenticate(token)

    app = FastAPI(title="APUQ", version=__version__)

    # Capture FastAPI's builder; enrich its cached schema for every consumer.
    from .openapi import enrich
    raw_openapi = app.openapi

    def openapi() -> dict:
        if app.openapi_schema is None:
            app.openapi_schema = enrich(raw_openapi())
        return app.openapi_schema

    app.openapi = openapi
    app.add_middleware(BatchBodyLimit)

    @app.exception_handler(Unauthorized)
    async def _unauthorized(request: Request, e: Unauthorized) -> JSONResponse:
        # Only fixed known operations and real queue names; never raw body/error text.
        route = getattr(request.scope.get("route"), "path", "")
        queue = request.path_params.get("queue")
        op = None
        if request.method == "POST":
            if route in {"/queues/{queue}/goals", "/queues/{queue}/goals/batch"}:
                op = "enqueue"
            elif route in {"/queues/{queue}/claim", "/goals/{ref}/claim"}:
                op = "claim"
            elif route == "/goals/{ref}/transition":
                try:
                    body = await request.json()
                    op = {"evidence": "close", "pass": "verify", "fail": "verify"}.get(body.get("action"))
                except (ValueError, AttributeError, TypeError):
                    pass
            if "ref" in request.path_params:
                queue = request.path_params["ref"].rpartition(":")[0]
        if op:
            service().record_refusal(None, queue, op, 401, "unauthenticated")
        resp = _error(401, e)
        resp.headers["WWW-Authenticate"] = "Bearer"
        return resp

    @app.exception_handler(APUQError)
    async def _refused(_: Request, e: APUQError) -> JSONResponse:
        extra: dict[str, Any] = {}
        if isinstance(e, MissingGrant):
            extra["missing_grant"] = {"right": e.right, "queue": redacted(e.queue), "principal": redacted(e.principal)}
        elif isinstance(e, RevisionConflict):
            extra["current_revision"] = e.current_revision
        elif isinstance(e, RoleRefused):
            extra["role"] = e.role
        elif isinstance(e, StaleClaim):
            extra["claim_generation"] = e.current
        return _error(e.status, e, **extra)

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(_: Request, e: RequestValidationError) -> JSONResponse:
        # FastAPI's default 422 returns each error's "input" (and "ctx"), i.e. the caller's own value: a bearer pasted
        # into a wrong field, or a malformed body holding one, came back in the body and in proxy logs (task-7b86ae4e).
        # Name the field and the rule only; a caller-chosen key in "loc" (an unknown field) is redacted like a value.
        detail = [{"type": err.get("type"),
                   "loc": [part if not isinstance(part, str) else redacted(part) for part in err.get("loc", ())],
                   "msg": shown(str(err.get("msg", "")), quote=False)} for err in e.errors()]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.get("/healthz", response_model=S.Health)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/whoami", response_model=S.Whoami)
    def whoami(me: str = Depends(caller)) -> dict[str, str]:
        return {"identity": me}

    # queues and grants

    @app.post("/queues/{queue}/credentials", status_code=201, response_model=S.CredentialIssued)
    def issue_credential(queue: str, body: CredentialIn, me: str = Depends(caller)):
        return credentials.issue(me, queue, body.identity, body.rights)

    @app.get("/queues/{queue}/credentials", response_model=S.Credentials)
    def list_credentials(queue: str, me: str = Depends(caller)):
        return {"credentials": credentials.list(me, queue)}

    @app.delete("/queues/{queue}/credentials/{cid}", response_model=S.CredentialRevoked)
    def revoke_credential(queue: str, cid: str, me: str = Depends(caller)):
        return credentials.revoke(me, queue, cid)

    @app.post("/queues", status_code=201, response_model=S.Queue)
    def create_queue(body: QueueIn, me: str = Depends(caller)) -> dict[str, Any]:
        """The caller creates a queue and owns it."""
        if isinstance(me, ScopedIdentity):
            raise RoleRefused("create queue", body.name, "bootstrap identity", me)
        return queue_out(service().create_queue(body.name, me, body.domain, body.apu_type,
                                                body.wip, protocol=body.protocol))

    @app.get("/queues", response_model=S.Queues)
    def list_queues(me: str = Depends(caller)) -> dict[str, Any]:
        """List queues owned by or granted to this identity, within its credential scope."""
        return {"queues": service().visible_queues(me)}

    @app.get("/queues/{queue}", response_model=S.QueueView)
    def get_queue(queue: str, me: str = Depends(caller)) -> dict[str, Any]:
        s = service()
        with s.store.read_transaction():
            if isinstance(me, ScopedIdentity):
                s.require_access(me, queue, "view")
            rights = sorted(s.rights(queue, me))
            if not rights:
                raise MissingGrant("view", queue, me)
            return {**queue_out(s.queue(queue)), "my_rights": rights}

    @app.post("/queues/{queue}/grants", status_code=201, response_model=S.Grant)
    def grant(queue: str, body: GrantIn, me: str = Depends(caller)) -> dict[str, str]:
        service().grant(me, queue, body.principal, body.right)
        return {"queue": queue, "principal": body.principal, "right": body.right}

    @app.delete("/queues/{queue}/grants/{principal:path}/{right}", response_model=S.Grant)
    def revoke(queue: str, principal: str, right: str, me: str = Depends(caller)) -> dict[str, str]:
        service().revoke(me, queue, principal, right)
        return {"queue": queue, "principal": principal, "right": right}

    @app.get("/queues/{queue}/grants", response_model=S.Grants)
    def grants(queue: str, me: str = Depends(caller)) -> dict[str, Any]:
        """The owner sees every grant on the queue; anyone else sees only their own."""
        s = service()
        if isinstance(me, ScopedIdentity):
            s.require_access(me, queue, "view")  # before the lookup (audit F2, B1)
        # Ruling 4 (docs/queue-metadata-visibility.md): a bootstrap caller may learn that a queue
        # exists and who owns it on this grants route; a missing queue is 404.
        # Queue detail no longer has that bootstrap exception (G101, 2026-12-02).
        q = s.queue(queue)
        rows = s.store.grants(queue, None if me == q.owner else me)
        return {"queue": queue, "owner": q.owner,
                "grants": [{"principal": p, "right": r} for p, r in rows]}

    @app.get("/queues/{queue}/refusals", response_model=S.Refusals)
    def refusal_rows(queue: str, after: int = 0, limit: int = 100,
                     me: str = Depends(caller)) -> dict[str, Any]:
        return {"queue": queue, "refusals": service().refusal_rows(me, queue, after, limit)}

    @app.post("/queues/{queue}/conversations", status_code=201)
    def create_conversation(queue: str, body: ConversationIn, me: str = Depends(caller)):
        return service().create_conversation(me, queue, **body.model_dump())

    @app.get("/queues/{queue}/conversations/{name}")
    def get_conversation(queue: str, name: str, me: str = Depends(caller)):
        return service().get_conversation(me, f"{queue}:{name}")

    @app.get("/goals/{ref}/input")
    def execution_input(ref: str, me: str = Depends(caller),
                        claim_generation: str = Query(pattern=r"^(0|[1-9][0-9]*)$",
                                                      description="canonical decimal: 7, not 07, 7.0, ' 7' or true")):
        # The fencing design's query half: only a canonical decimal is a generation.
        return service().execution_input(me, ref, int(claim_generation))

    @app.post("/goals/{ref}/commit")
    def commit_execution(ref: str, body: CommitIn, me: str = Depends(caller)):
        return service().commit_execution(me, ref, **body.model_dump())

    @app.get("/goals/{ref}/commits/{commit_id}")
    def get_commit(ref: str, commit_id: str, me: str = Depends(caller)):
        s = service()
        s.require_read(me, goal_queue(ref))
        return s.get_commit(me, ref, commit_id)

    # goals

    @app.post("/queues/{queue}/goals", status_code=201, response_model=S.Goal)
    def add_goal(queue: str, body: GoalIn, me: str = Depends(caller)) -> dict[str, Any]:
        s = service()
        fields = body.model_dump(exclude={"goal", "send_from"})
        if body.send_from:
            return goal_out(s.send(me, body.send_from, queue, body.goal, **fields))
        return goal_out(s.add_goal(me, queue, body.goal, **fields))

    @app.post("/queues/{queue}/goals/batch", status_code=201, response_model=S.GoalList)
    def add_batch(queue: str, body: BatchIn, me: str = Depends(caller)):
        goals = service().add_goals(me, queue, [g.model_dump() for g in body.goals])
        return {"queue": queue, "goals": [goal_out(g) for g in goals]}

    @app.get("/queues/{queue}/goals", response_model=S.GoalSummaryList | S.GoalViewList)
    def list_goals(queue: str, state: str | None = None,
                   view: Literal["full", "summary"] = "full",
                   me: str = Depends(caller)) -> dict[str, Any]:
        return service().list_goals(me, queue, state, view)

    @app.post("/queues/{queue}/claim", response_model=S.Claimed)
    def claim_next(queue: str, me: str = Depends(caller)) -> dict[str, Any]:
        s = service()
        g = s.claim_next(me, queue)
        # Defence in depth: the body passes the read boundary, as list_goals does (fails closed).
        return {"goal": goal_out(s.goal_read(me, g)) if g else None}

    @app.get("/goals/{ref}", response_model=S.Goal)
    def get_goal(ref: str, me: str = Depends(caller)) -> dict[str, Any]:
        s = service()
        require_goal_access(s, me, ref, "view", None)
        g = s.get(ref)
        return goal_out(s.goal_read(me, g))

    @app.get("/goals/{ref}/log", response_model=S.GoalLog)
    def goal_log(ref: str, me: str = Depends(caller)) -> dict[str, Any]:
        s = service()
        require_goal_access(s, me, ref, "view", None)
        g = s.get(ref)
        s.goal_read(me, g)
        return {"ref": ref, "log": [asdict(e) for e in s.log(ref)]}

    # Authorize the queue before validating the goal id. Keep malformed ids
    # indistinguishable from existing/missing ids for callers without grants.
    goal_queue = ref_queue

    def require_goal_access(s: APUQ, me: str, ref: str, right: str, op: str | None) -> None:
        queue = goal_queue(ref)
        try:
            s.require_access(me, queue, right)
        except MissingGrant:
            # Preserve the core audit contract even when the lookup is refused here.
            # Successful admission continues to core, which records its own failures.
            if op is not None:
                s.record_refusal(me, queue, op, 403, "missing_grant")
            raise

    @app.post("/goals/{ref}/claim", response_model=S.Goal)
    def claim(ref: str, me: str = Depends(caller)) -> dict[str, Any]:
        s = service()
        require_goal_access(s, me, ref, "run", "claim")
        return goal_out(s.goal_read(me, s.claim(me, ref)))

    @app.post("/goals/{ref}/transition", response_model=S.Goal)
    def transition(ref: str, body: TransitionIn, me: str = Depends(caller)) -> dict[str, Any]:
        s, a = service(), body.action
        # Every transition right implies view; action-specific checks remain in core.
        op = {"evidence": "close", "pass": "verify", "fail": "verify"}.get(a)
        require_goal_access(s, me, ref, "view", op)
        s.goal_read(me, s.get(ref))
        if body.result is not None and a != "evidence":
            raise InvalidGoal(f"result is only accepted with evidence, not {a}")
        cg = body.claim_generation
        if cg is not None and a not in WORKER_ACTIONS:
            raise InvalidGoal(f"claim_generation is only accepted on worker actions, not {a}")
        if a == "evidence":
            g = s.evidence(me, ref, body.evidence,
                           body.result.model_dump() if body.result is not None else None,
                           claim_generation=cg)
        elif a == "pass":
            g = s.pass_(me, ref, body.note)
        elif a == "fail":
            g = s.fail(me, ref, body.note)
        elif a == "release":
            g = s.release(me, ref, body.note, claim_generation=cg,
                          reason_code=body.reason_code, retry_after=body.retry_after)
        elif a == "heartbeat":
            g = s.heartbeat(me, ref, claim_generation=cg)
        elif a == "block":
            if body.kind is None:
                raise InvalidGoal("block needs kind (money or credential)")
            g = s.block(me, ref, body.kind, body.note, claim_generation=cg)
        elif a == "unblock":
            g = s.unblock(me, ref, body.note)
        elif a == "accept":
            g = s.accept(me, ref)
        elif a == "decline":
            g = s.decline(me, ref, body.reason)
        elif a == "override":
            g = s.override(me, ref, body.reason)
        elif a == "cancel":
            g = s.cancel(me, ref, body.reason)
        else:  # usage
            if body.tokens is None:
                raise InvalidGoal("usage needs tokens")
            g = s.report_usage(me, ref, body.tokens, claim_generation=cg)
        return goal_out(g)

    if enable_mcp:
        from .mcp_server import mount_http
        mount_http(app, db_path, credentials, **apuq_options)
    return app
