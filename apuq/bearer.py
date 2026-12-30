"""The bearer-token file and check shared by the HTTP server, MCP and the command line.

Moved unchanged from apuq/http.py so a client command (``apuq server status``, ``apu ...``) can read and check a
token file without importing FastAPI and pydantic, which only the server child needs; apuq.http re-exports every
name here. No file value or token reaches an error message."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import warnings
from typing import Mapping

from .names import IDENTITY_RULE, identity_problem

TOKENS_ENV = "APUQ_TOKENS"  # path to a versioned, hashed token file
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{48,4096}\Z")
HASH_PATTERN = re.compile(r"[0-9a-f]{64}\Z")


class Unauthorized(Exception):
    pass


def validate_token_hashes(tokens: Mapping[str, str]) -> dict[str, str]:
    """Validate a digest-to-identity map without including any supplied value in errors."""
    if not tokens or any(not isinstance(digest, str) or not HASH_PATTERN.fullmatch(digest)
                         or not isinstance(identity, str) or not identity.strip()
                         for digest, identity in tokens.items()):
        raise ValueError("invalid token hashes: expected SHA-256 digests and non-empty identities")
    if len(set(tokens.values())) != len(tokens):
        raise ValueError("invalid token hashes: each identity must have one digest")
    untraceable = sum(1 for identity in tokens.values() if identity_problem(identity))
    if untraceable:  # warn, never refuse: a legacy file must still start (CSO #94 NIT 2); no identity is named
        warnings.warn(f"{untraceable} bootstrap identit{'y' if untraceable == 1 else 'ies'} in the tokens file break the "
                      f"identity rule ({IDENTITY_RULE}); their refusals are recorded as [redacted]. Rename them.",
                      UserWarning, stacklevel=2)
    return dict(tokens)


def _unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("invalid tokens file: duplicate JSON key")
        out[key] = value
    return out


def load_tokens(path: str | None = None) -> dict[str, str]:
    """Load v1 {version: 1, identities: {identity: sha256}}; return digest -> identity.

    Legacy plaintext files are refused. No file values are included in errors.
    """
    path = path or os.environ.get(TOKENS_ENV)
    if not path:
        raise ValueError(f"no token file: pass --tokens or set ${TOKENS_ENV}")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError("invalid tokens file: expected UTF-8 JSON") from None
    if not isinstance(data, dict) or set(data) != {"version", "identities"}:
        raise ValueError("unsupported tokens file format: plaintext maps are refused; use apuq hash-token")
    if type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("unsupported tokens file version: expected 1")
    rows = data["identities"]
    if not isinstance(rows, dict) or not rows:
        raise ValueError("invalid tokens file: identities must be a non-empty object")
    tokens = {}
    for identity, digest in rows.items():
        if not isinstance(digest, str) or not HASH_PATTERN.fullmatch(digest):
            raise ValueError("invalid tokens file: expected SHA-256 digest for each identity")
        if digest in tokens:
            raise ValueError("invalid tokens file: a digest cannot identify multiple identities")
        tokens[digest] = identity
    return validate_token_hashes(tokens)


def authenticate_token(token: str, tokens: Mapping[str, str]) -> str:
    """Shared HTTP/MCP bearer identity check; never echo credential material."""
    if not TOKEN_PATTERN.fullmatch(token):
        raise Unauthorized("unknown bearer token")
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    found = None
    for known, identity in tokens.items():
        if hmac.compare_digest(known, digest):
            found = identity
    if found is None:
        raise Unauthorized("unknown bearer token")
    return found
