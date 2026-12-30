"""Local stdio adapter; existing core rules and HTTP token hashing remain authoritative."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .core import APUQ, ref_queue
from .errors import APUQError, MissingGrant, RevisionConflict, RoleRefused, StaleClaim
from .http import Result, Unauthorized, authenticate_token, goal_out, load_tokens
from .store import SQLiteStore
from .names import redacted
from .refusals import _ACTIVE, REASONS


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ListArgs(Arguments):
    queue: str = Field(min_length=1, max_length=128)
    state: str | None = None


class ClaimArgs(Arguments):
    queue: str = Field(min_length=1, max_length=128)


class RefArgs(Arguments):
    ref: str = Field(min_length=1, max_length=256)


class HeartbeatArgs(RefArgs):
    claim_generation: int | None = Field(default=None, ge=0)  # Arguments are strict


class CompleteArgs(RefArgs):
    evidence: dict[str, Any] | str
    result: Result | None = None
    claim_generation: int | None = Field(default=None, ge=0)


class SendArgs(Arguments):
    queue: str = Field(min_length=1, max_length=128)
    goal: str = Field(min_length=1, max_length=100000)
    acceptance: list[dict[str, Any]]
    from_ref: str | None = None
    brief: str = ""
    assignee: str | None = None
    verifier: str | None = None
    size: str = "M"
    priority: int = 3
    constraints: str = ""
    # G088: the HTTP GoalIn conversation binding, validated by core (_validate_goal_context).
    conversation: str | None = None
    context_revision: int | None = Field(default=None, ge=0)
    instructions: str = ""
    context_refs: list[str] = Field(default_factory=list)


class ReleaseArgs(RefArgs):
    note: str = Field(default="", max_length=100000)
    claim_generation: int = Field(ge=0)


class InputArgs(RefArgs):
    claim_generation: int = Field(ge=0)


class ConversationArgs(Arguments):
    queue: str = Field(min_length=1, max_length=128)
    id: str = Field(min_length=1, max_length=128)


class CreateConversationArgs(ConversationArgs):
    # Mirrors HTTP ConversationIn; core validates identifiers, sizes and limits.
    objective: str
    instructions: str = ""
    context: dict[str, str] = Field(default_factory=dict)
    messages: list[dict[str, str]] = Field(default_factory=list)
    required_markers: list[str] = Field(default_factory=list)
    context_budget_chars: int = 64000
    max_followups: int = 16
    max_depth: int = 32


class CommitArgs(RefArgs):
    # Mirrors HTTP CommitIn; the receipt fingerprint covers exactly these fields (no ref).
    commit_id: str = Field(min_length=1, max_length=128)
    claim_generation: int = Field(ge=0)
    expected_revision: int = Field(ge=0)
    response: str
    followups: list[dict[str, Any]] = Field(default_factory=list)
    compaction: dict[str, Any] | None = None


class ReceiptArgs(RefArgs):
    commit_id: str = Field(min_length=1, max_length=128)


TOOLS = {
    "list": (ListArgs, "List local queue goals; requires view (also implied by run/write/verify)."),
    "enqueue": (SendArgs, "Enqueue a goal under the same queue grants as HTTP."),
    "close": (CompleteArgs, "Submit evidence to testing; never self-verify."),
    "claim": (ClaimArgs, "Claim next eligible goal; requires run or write, respects WIP and leases."),
    "heartbeat": (HeartbeatArgs, "Renew your claimed goal lease; requires run and worker ownership."),
    "complete": (CompleteArgs, "Submit evidence to testing; independent verifier acceptance is still required."),
    "send": (SendArgs, "Enqueue work, optionally from a goal you work or own; requires write on the target and run on the source queue (or owning the source goal)."),
    "release": (ReleaseArgs, "Release your claimed goal back to todo; fenced by claim_generation."),
    "input": (InputArgs, "Read the execution input of your live conversation claim at claim_generation."),
    "create_conversation": (CreateConversationArgs, "Create a conversation; requires write on its queue."),
    "conversation": (ConversationArgs, "Read a conversation's revisions and commits; requires write or verify."),
    "commit": (CommitArgs, "Atomically publish a response, follow-ups and optional compaction; submits to testing."),
    "receipt": (ReceiptArgs, "Read a durable commit receipt by commit_id; historical, not current goal state."),
}

# Tools whose authorization is entirely core's: history reads must not inherit execution rights.
CORE_AUTHORIZED = {"create_conversation", "conversation", "receipt"}


def result(data: dict[str, Any], error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(data))],
                                structuredContent=data, isError=error)


class LocalTools:
    def __init__(self, db: str, registry: str, token_file: str, **apuq_options: Any):
        self.db, self.registry, self.token_file = db, registry, token_file
        self.apuq_options = apuq_options

    def actor(self) -> str:
        try:
            # Re-read each invocation: registry removal/rotation affects the next call.
            with Path(self.token_file).open(encoding="ascii") as stream:
                token = stream.read(4099).removesuffix("\n").removesuffix("\r")
            from .credentials import Credentials
            return Credentials(self.db, load_tokens(self.registry)).authenticate(token)
        except (OSError, ValueError, Unauthorized):
            raise Unauthorized("credential unavailable or not issued") from None

    @staticmethod
    def require(s: APUQ, actor: str, queue: str, read: bool = False):
        s.require_access(actor, queue, "view" if read else "write")

    def call(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        store = None
        actor = None
        queue = None
        op = "mcp." + (name if name in TOOLS else "unknown")
        marker = _ACTIVE.set(True)

        def refused(data):
            # Use the same recorder as core/HTTP; never persist raw arguments or detail.
            self.audit(actor, queue, op, data["status"],
                       REASONS.get(data["error"], {
                           "Unauthorized": "unauthenticated",
                           "InvalidArguments": "invalid_arguments",
                           "UnknownTool": "unknown_tool",
                           "NotFound": "not_found",
                       }.get(data["error"], "operation_refused")))
            return result(data, True)

        try:
            actor = self.actor()
            if name not in TOOLS:
                return refused({"error": "UnknownTool", "status": 404, "detail": "unknown tool"})
            args = TOOLS[name][0].model_validate(arguments)
            queue = args.queue if hasattr(args, "queue") else args.ref.rpartition(":")[0]
            name = {"enqueue": "send", "close": "complete"}.get(name, name)
            # Bound transport bodies and reject NaN/infinity before any store mutation.
            if len(json.dumps(args.model_dump(), allow_nan=False)) > 1000000:
                raise ValueError()
            store = SQLiteStore(self.db)
            s = APUQ(store, **self.apuq_options)
            if name == "claim":
                s.require_access(actor, args.queue, "run")
            elif name in {"list", "send"}:
                self.require(s, actor, args.queue, read=name == "list")
            elif name in CORE_AUTHORIZED or name in {"input", "release", "commit"}:
                # core checks per tool: release via fenced_worker (run plus claim owner);
                # input and commit via _execution_lease (write plus claim owner); reads via their core operation
                pass
            else:
                # Grant on the ref's queue by syntax only, before the id is parsed (audit F3).
                s.require_access(actor, ref_queue(args.ref), "run")
            if name == "list":
                visible = []
                for goal in s.goals(args.queue, args.state):
                    try:
                        readable = s.goal_read(actor, goal)
                    except MissingGrant:
                        continue  # match HTTP: omit conversation goals the caller cannot read
                    visible.append(goal_out(readable))
                data = {"queue": args.queue, "goals": visible}
            elif name == "claim":
                g = s.claim_next(actor, args.queue)
                # Defence in depth: the body passes the read boundary, as list does (fails closed).
                data = {"goal": goal_out(s.goal_read(actor, g)) if g else None}
                if g is not None and g.conversation:
                    # HTTP's two-call behaviour: the claim stands; an input refusal is reported
                    # beside it (fixed core text, no context) and the worker releases or retries.
                    try:
                        data["input"] = s.execution_input(actor, g.ref, g.claim_generation)
                    except APUQError as e:
                        data["input"] = None
                        data["input_error"] = self.error_data(e)
                        self.audit(actor, args.queue, "mcp.claim.input", e.status,
                                   REASONS.get(type(e).__name__, "operation_refused"))
            elif name == "release":
                data = {"goal": goal_out(s.release(actor, args.ref, args.note,
                                                   claim_generation=args.claim_generation))}
            elif name == "input":
                data = {"input": s.execution_input(actor, args.ref, args.claim_generation)}
            elif name == "create_conversation":
                data = {"conversation": s.create_conversation(actor, args.queue, **args.model_dump(exclude={"queue"}))}
            elif name == "conversation":
                data = {"conversation": s.get_conversation(actor, f"{args.queue}:{args.id}")}
            elif name == "commit":
                data = {"receipt": s.commit_execution(actor, args.ref, **args.model_dump(exclude={"ref"}))}
            elif name == "receipt":
                data = {"receipt": s.get_commit(actor, args.ref, args.commit_id)}
            elif name == "heartbeat":
                data = {"goal": goal_out(s.heartbeat(actor, args.ref, claim_generation=args.claim_generation))}
            elif name == "complete":
                data = {"goal": goal_out(s.evidence(actor, args.ref, args.evidence,
                                                    args.result.model_dump() if args.result else None,
                                                    claim_generation=args.claim_generation))}
            else:
                fields = args.model_dump(exclude={"queue", "goal", "from_ref"})
                if args.from_ref is not None:
                    # core.send is the one gate on the source for both transports: run on the
                    # source queue or ownership of the source goal, existence-blind (audit F1/F2).
                    g = s.send(actor, args.from_ref, args.queue, args.goal, **fields)
                else:
                    g = s.add_goal(actor, args.queue, args.goal, **fields)
                data = {"goal": goal_out(g)}
            return result(data)
        except Unauthorized:
            return refused({"error": "Unauthorized", "status": 401,
                            "detail": "credential unavailable or not issued"})
        except (ValidationError, ValueError, TypeError):
            return refused({"error": "InvalidArguments", "status": 422, "detail": "invalid tool arguments"})
        except APUQError as e:
            return refused(self.error_data(e))
        except Exception:
            # Never disclose storage paths, credential values or arbitrary library diagnostics.
            return result({"error": "InternalError", "status": 500, "detail": "local queue operation failed"}, True)
        finally:
            _ACTIVE.reset(marker)
            if store is not None:
                store.close()


    @staticmethod
    def error_data(e: APUQError) -> dict[str, Any]:
        # Same typed conflict fields as HTTP's APUQError handler.
        data = {"error": type(e).__name__, "status": e.status, "detail": str(e)}
        if isinstance(e, MissingGrant):
            data["missing_grant"] = {"right": e.right, "queue": redacted(e.queue), "principal": redacted(e.principal)}
        if isinstance(e, RevisionConflict):
            data["current_revision"] = e.current_revision
        if isinstance(e, RoleRefused):
            data["role"] = e.role
        if isinstance(e, StaleClaim):
            data["claim_generation"] = e.current
        return data

    def audit(self, actor, queue, op, code, reason):
        # Invalid credentials must not create a database. Existing stores record refusals.
        if not Path(self.db).is_file():
            return
        store = SQLiteStore(self.db)
        try:
            APUQ(store).record_refusal(actor, queue, op, code, reason)
        finally:
            store.close()


def run(db: str, registry: str, token_file: str) -> int:
    adapter = LocalTools(db, registry, token_file)
    try:
        adapter.actor()
    except Unauthorized:
        adapter.audit(None, None, "mcp.authenticate", 401, "unauthenticated")
        print("apuq mcp: credential unavailable or not issued", file=sys.stderr)
        return 2
    server = Server("apuq")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=description, inputSchema=model.model_json_schema())
                for name, (model, description) in TOOLS.items()]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        # Our strict validation emits fixed errors rather than reflecting arbitrary arguments.
        return adapter.call(name, arguments)

    async def serve():
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    asyncio.run(serve())
    return 0


def mount_http(app, db, credentials, **apuq_options):
    """Stateless MCP requests authenticate on every request using HTTP's authority."""
    from contextlib import asynccontextmanager
    from contextvars import ContextVar
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.responses import JSONResponse

    bearer = ContextVar("apuq_mcp_bearer")

    class HttpTools(LocalTools):
        def actor(self):
            return credentials.authenticate(bearer.get())

    adapter = HttpTools(db, "", "", **apuq_options)
    server = Server("apuq")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, description=description, inputSchema=model.model_json_schema())
                for name, (model, description) in TOOLS.items()]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        return adapter.call(name, arguments)

    manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous(application):
            async with manager.run():
                yield

    app.router.lifespan_context = lifespan

    async def endpoint(scope, receive, send):
        headers = dict(scope.get("headers", []))
        scheme, _, token = headers.get(b"authorization", b"").decode("latin1").partition(" ")
        try:
            if scheme.lower() != "bearer":
                raise Unauthorized()
            credentials.authenticate(token.strip())
        except Unauthorized:
            adapter.audit(None, None, "mcp.authenticate", 401, "unauthenticated")
            await JSONResponse({"error": "Unauthorized", "detail": "credential unavailable or not issued"},
                               status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        marker = bearer.set(token.strip())
        try:
            await manager.handle_request(scope, receive, send)
        finally:
            bearer.reset(marker)

    app.mount("/mcp", endpoint)
