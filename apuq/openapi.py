"""Shared OpenAPI metadata for the HTTP server and published schema."""

from .core import REFUSAL_PAGE_MAX
from .model import MAX_INTEGER, STATES

PUBLIC = {"/healthz"}  # served without a bearer token

# Query parameters the core bounds. FastAPI sees them as plain integers/strings, so their limits are
# added here from the same constants the core enforces; tests/test_openapi.py probes the server at
# and beyond each published bound.
QUERY_BOUNDS = {
    ("/queues/{queue}/refusals", "after"): {"minimum": 0, "maximum": MAX_INTEGER},
    ("/queues/{queue}/refusals", "limit"): {"minimum": 1, "maximum": REFUSAL_PAGE_MAX},
    ("/queues/{queue}/goals", "state"): {"anyOf": [{"type": "string", "enum": list(STATES)},
                                                   {"type": "null"}]},
}

ERROR = {
    "type": "object",
    "required": ["detail", "error"],
    "properties": {
        "detail": {"type": "string", "description": "Human-readable refusal; never echoes a token."},
        "error": {"type": "string", "description": "Refusal class, e.g. MissingGrant, RoleRefused, "
                                                   "StateRefused, Conflict, WipFull, NotFound, InvalidGoal."},
        "missing_grant": {"type": "object", "description": "Only on MissingGrant: the right, queue and "
                          "principal that would have allowed the call.",
                          "properties": {"right": {"type": "string"}, "queue": {"type": "string"},
                                         "principal": {"type": "string"}}},
        "role": {"type": "string", "description": "Only on RoleRefused: the role the call needs."},
    },
}

REFUSALS = {
    "401": "Missing or unknown bearer token (`WWW-Authenticate: Bearer`).",
    "403": "Refused: a missing grant (`missing_grant`) or the wrong role (`role`).",
    "404": "No such queue, goal or credential.",
    "409": "The goal's state, a concurrent change or the queue's WIP limit refuses the call.",
}

DESCRIPTION = """\
APUQ is an owned queue of goals. A worker claims one goal at a time and renews the claim by
heartbeat; a different identity verifies and closes it. The queue's owner grants the rights
(write, propose, verify, view, run) that every other identity needs.

Every call except `/healthz` needs `Authorization: Bearer <token>`. The caller's identity comes
only from the token; a request body can never name another actor. Bootstrap tokens are listed as
SHA-256 digests in the server's token file (`apuq hash-token`); queue-scoped tokens are issued by
the queue owner with `POST /queues/{queue}/credentials`.

A goal is addressed by its ref, `<queue>:<id>`, e.g. `Q:1`. Goal states: """ + ", ".join(STATES) + "."


def enrich(spec: dict) -> dict:
    """Add the documented security, refusals and core query bounds."""
    spec["info"]["description"] = DESCRIPTION
    comps = spec.setdefault("components", {})
    comps.setdefault("schemas", {})["Error"] = ERROR
    comps["securitySchemes"] = {"bearer": {"type": "http", "scheme": "bearer"}}
    spec["security"] = [{"bearer": []}]
    unused = set(QUERY_BOUNDS)
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            for param in op.get("parameters", []):
                bounds = QUERY_BOUNDS.get((path, param["name"])) if param["in"] == "query" else None
                if bounds:
                    unused.discard((path, param["name"]))
                    if "anyOf" in bounds:
                        param["schema"].pop("anyOf", None)
                    param["schema"].update(bounds)
            if path in PUBLIC:
                op["security"] = []
                continue
            refusals = REFUSALS
            if path == "/queues/{queue}/goals/batch":
                op["responses"]["413"] = {"description": "Encoded body exceeds 8 MiB, counted before parsing or writes.", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
            if method == "get" and path == "/queues":
                refusals = {"401": REFUSALS["401"]}
                op["responses"]["200"]["description"] = (
                    "Queues owned by or explicitly granted to the caller, within its credential scope. "
                    "Returns an empty queues list when none are visible.")
            elif method == "get" and path == "/queues/{queue}":
                refusals = {"401": REFUSALS["401"], "403": (
                    "MissingGrant: the caller has no required access, whether or not the queue exists. "
                    "No queue metadata is disclosed.")}
            for code, text in refusals.items():
                op["responses"].setdefault(code, {
                    "description": text,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}})
    if unused:
        raise SystemExit(f"QUERY_BOUNDS names parameters the server does not have: {sorted(unused)}")
    return spec
