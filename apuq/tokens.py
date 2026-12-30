"""The v1 hashed token file as functions: ``apuq hash-token`` and ``apuq server start`` share them (HLD §1).

A token is never stored here, only its SHA-256 digest; no value from a file or a token reaches an error message."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def with_identity(tokens: dict[str, str], identity: str, token: str) -> dict[str, str]:
    """``identity -> digest`` after giving ``identity`` the digest of ``token``. ``tokens`` is ``digest -> identity``
    as ``bearer.load_tokens`` returns it. A digest that already names another identity is refused."""
    value = digest(token)
    if value in tokens and tokens[value] != identity:
        raise ValueError("token already assigned to another identity")
    identities = {name: d for d, name in tokens.items()}
    identities[identity] = value
    return identities


def read_identities(path: Path) -> dict[str, str]:
    """``digest -> identity`` from a v1 file, or ``{}`` when the file does not exist."""
    from .bearer import load_tokens
    if not os.path.lexists(path):
        return {}
    return load_tokens(str(path))


def write_identities(path: Path, identities: dict[str, str]) -> None:
    """Write ``{version: 1, identities}`` to ``path`` with mode 0600, by a temp file in the same directory and
    ``os.replace``, so a reader sees the old file or the new one, never a part."""
    data = (json.dumps({"version": 1, "identities": identities}, sort_keys=True) + "\n").encode("ascii")
    tmp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(8)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
