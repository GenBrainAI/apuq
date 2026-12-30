"""T9/G01 and G04 (APUQ half): walk the registered `apuq` parser against the PRD §3 grammar and the P0 set, and
suggest the closest registered path for an unknown command (apu docs/plans/cli/units/T9.acceptance.md)."""

from __future__ import annotations

import argparse
import contextlib
import io

import pytest

from apuq.cli import build_parser, main
from apuq.cli import tree

# PRD §3: apuq's top level is exactly these, plus --version and the deprecated aliases of §4 until announced.
# `conversation` (start | say): G101 maintainer decision 2026-12-08 17:5xZ (GAP-2, GAP-3 are T10 blockers for J15), P0.
TOP_LEVEL = {"server", "queue", "goal", "access", "conversation", "mcp", "help", "version"}
DEPRECATED = {"serve", "hash-token", "refusals"}
COMMON_VERBS = {"create", "list", "show", "update", "delete", "start", "stop", "status", "add", "remove", "watch", "logs"}
NOUN_VERBS = {"agent": {"register", "grant", "revoke", "fetch", "examples"},
              "goal": {"result", "export", "cancel", "retry", "verify"},
              "queue": {"refusals"},  # J15 GAP-5 (ceo 2026-12-08 17:4xZ, board 770634ae0), P0 in apuq #141
              "conversation": {"say"},
              "access": {"grant", "revoke", "hash-token"},
              "deploy": {"plan", "apply", "destroy"}, "context": {"use"},
              "auth": {"login", "logout"}, "config": {"get", "set"}}
# PRD §5 row P0, the APUQ half (the queue tree both programs mount); `help` is the static topic reader.
P0_SET = {("server", "start"), ("server", "stop"), ("server", "status"), ("queue", "create"), ("queue", "list"),
          ("goal", "add"), ("goal", "list"), ("goal", "result"), ("goal", "export"), ("goal", "watch"),
          ("goal", "logs"), ("conversation", "start"), ("conversation", "say"), ("help", ""),
          ("queue", "refusals"), ("conversation", "show")}  # J15 GAP-5 and GAP-4 (board 770634ae0), apuq #141


def _choices(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    found = {}
    for action in parser._actions:  # noqa: SLF001 - the walk reads argparse's registered subparsers
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            found.update(action.choices)
    return found


def _walk():
    """(noun, verb) for every registered noun-verb leaf of the tree, and each noun's parser."""
    top = _choices(build_parser())
    leaves = set()
    for noun, parser in top.items():
        if noun in DEPRECATED or noun in {"mcp"}:
            continue
        verbs = _choices(parser)
        leaves.update((noun, verb) for verb in verbs) if verbs else leaves.add((noun, ""))
    return top, leaves


def test_top_level_names_are_the_prd_allowlist():
    top, _ = _walk()
    extra = sorted(set(top) - TOP_LEVEL - DEPRECATED)
    assert not extra, f"top-level names outside the PRD §3 allowlist: {extra}"


def test_every_verb_is_common_or_listed_for_its_noun():
    _, leaves = _walk()
    bad = sorted((n, v) for n, v in leaves if v and v not in COMMON_VERBS | NOUN_VERBS.get(n, set()))
    assert not bad, f"verbs outside the PRD §3 lists: {bad}"


def test_every_row_has_a_phase_and_p0_equals_the_p0_set():
    assert all(c.phase in {"P0", "P1", "P2", "P3"} for c in tree.COMMANDS)
    registered = {(c.noun, c.verb) for c in tree.COMMANDS if c.phase <= tree.PHASE}
    assert registered == P0_SET
    _, leaves = _walk()
    assert leaves == P0_SET


def _run(argv):
    err, out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        try:
            code = main(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("argv, suggestion", [
    (["goal", "ad", "stocks"], "did you mean 'goal add'?"),
    (["qeue", "list"], "did you mean 'queue'?"),
    (["server", "stauts"], "did you mean 'server status'?"),
])
def test_did_you_mean(argv, suggestion):
    code, out, err = _run(argv)
    suggested = suggestion in err
    assert code == 2 and out == "" and suggested, "an unknown command must exit 2 with the closest registered path"


def test_no_suggestion_for_a_far_name():
    code, _, err = _run(["zzzzzz"])
    suggested = "did you mean" in err
    assert code == 2 and not suggested, "a name close to nothing gets no suggestion"
