"""The command tree must not load the HTTP server stack (FastAPI, pydantic, starlette) to run a client command.

Before this fix `apuq.cli` imported `apuq.http` at module load for five token helpers, so every `apuq server
status|stop`, `apuq goal add` and `apu ...` call spent ~2.3 s of CPU importing FastAPI and building its pydantic
models before doing any work (3.4 s per `server stop` on the pod, against 0.2 s for a bare interpreter); under pod
load that pushed the server CLI tests past the FULL group cap (apuq #127). Only the server child needs FastAPI.

The budget is the set of modules loaded, not a wall time, so it is deterministic under any load. A wall-time ratio
to `import apuq.http` is advisory only (APUQ_WALL_CHECKS=1), so a loaded FULL never fails on it. KN: `import apuq.http` does load FastAPI, so
the module check is shown to be able to fail."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

HEAVY = ("fastapi", "starlette", "pydantic")


def _loaded(code: str) -> list[str]:
    probe = f"{code}\nimport json, sys\nprint(json.dumps(sorted(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=120, check=True,
                         stdin=subprocess.DEVNULL)
    return [m for m in json.loads(out.stdout.splitlines()[-1]) if m.split(".")[0] in HEAVY]


@pytest.mark.parametrize("code", [
    "import apuq.cli",
    "import apuq.cli.tree",
    "from apuq.cli import build_parser; build_parser()",
    # `server start` reads the existing token file (tokens.read_identities) and the credential check runs in the
    # client too: neither may load the server stack (CSO N1).
    "import json, os, tempfile, pathlib\n"
    "from apuq import tokens\n"
    "p = pathlib.Path(tempfile.mkdtemp()) / 't.json'\n"
    "p.write_text(json.dumps({'version': 1, 'identities': {'owner': 'a' * 64}}))\n"
    "assert tokens.read_identities(p) == {'a' * 64: 'owner'}",
    "from apuq.credentials import Credentials\n"
    "from apuq.bearer import Unauthorized\n"
    "try:\n    Credentials('/nonexistent.db', {}).authenticate('x')\n"
    "except Unauthorized:\n    pass",
])
def test_the_command_tree_loads_no_server_stack(code):
    heavy = _loaded(code)
    assert not heavy, f"{code!r} loaded the HTTP server stack: {sorted({m.split('.')[0] for m in heavy})}"


def test_kn_the_http_module_does_load_the_server_stack():
    assert _loaded("import apuq.http"), "the probe cannot see FastAPI even where it is imported"


def test_the_bearer_helpers_are_the_http_names():
    """apuq.http keeps every name it had: the helpers moved, the public module did not change."""
    from apuq import bearer, http
    for name in ("TOKENS_ENV", "TOKEN_PATTERN", "HASH_PATTERN", "Unauthorized", "validate_token_hashes",
                 "_unique_object", "load_tokens", "authenticate_token"):
        assert getattr(http, name) is getattr(bearer, name), name


@pytest.mark.skipif(sys.platform == "win32", reason="the local server CLI is POSIX")
@pytest.mark.skipif(os.environ.get("APUQ_WALL_CHECKS") != "1",
                    reason="advisory wall-time check; the module-set test is the gate (set APUQ_WALL_CHECKS=1)")
def test_server_status_costs_less_than_loading_the_server_stack(tmp_path):
    """Load-tolerant wall check: `server status` (no server) against `import apuq.http`, interleaved, best of 3, so
    pod load scales both. Before: 2.69 s vs 2.50 s (ratio 1.08). After: 1.01 s vs 1.91 s (0.53)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("APU")}
    env.update(HOME=str(tmp_path), APUQ_HOME=str(tmp_path / "apuq"))

    def timed(*argv):
        start = time.perf_counter()
        proc = subprocess.run([sys.executable, *argv], env=env, capture_output=True, text=True, timeout=120,
                              stdin=subprocess.DEVNULL)
        return time.perf_counter() - start, proc.returncode

    status, server_stack = [], []
    for _ in range(3):
        elapsed, code = timed("-m", "apuq.cli", "server", "status")
        assert code == 7, "control: no server must be exit 7"
        status.append(elapsed)
        server_stack.append(timed("-c", "import apuq.http")[0])
    ratio = min(status) / min(server_stack)
    assert ratio < 0.8, f"`apuq server status` took {min(status):.2f} s, {ratio:.2f}x an `import apuq.http`"
