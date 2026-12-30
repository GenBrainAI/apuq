"""T9/G01 (APUQ half): every `try:` template in apuq/cli is filled with its registered sample values
(out.TRY_SAMPLES) and parses with the real `apuq` parser; observed `try:` lines parse too (HLD §6, §10)."""

from __future__ import annotations

import ast
import contextlib
import io
import os
import pathlib
import subprocess
import sys

import pytest

from apuq.cli import build_parser, out
from quiet_env import QuietEnv, quiet, quiet_start

CLI = pathlib.Path(__file__).resolve().parents[1] / "apuq" / "cli"


def _templates():
    """(file:line, kind, value): every try_ argument of a CliError(...) or goal.invalid(...) and every out.try_ call.

    kind is 'words' for a tuple of words (constants or sample-registered expressions) and 'text' for a sentence."""
    found = []
    for path in sorted(CLI.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            # _turn_refused (conversation.py, #144 N1) passes its try_ straight into a CliError.
            positional = {"CliError": 3, "invalid": 1, "_turn_refused": 3}.get(name)
            arg = None
            if positional is not None:
                arg = node.args[positional] if len(node.args) > positional else next(
                    (k.value for k in node.keywords if k.arg == "try_"), None)
            elif name == "try_" and path.name != "out.py":
                arg = ast.Tuple(elts=node.args[1:])
            if arg is None:
                continue
            for branch in (arg.body, arg.orelse) if isinstance(arg, ast.IfExp) else (arg,):
                if isinstance(branch, ast.Constant) and branch.value is None:
                    continue
                if isinstance(branch, ast.Name) and branch.id == "try_":
                    continue  # goal.invalid() passes its own parameter through; its callers are walked above
                if isinstance(branch, ast.Attribute) and branch.attr == "try_" and isinstance(branch.value, ast.Name):
                    continue  # a caught CliError's own try_ passed on (conversation._local, say); walked where raised
                found.append((f"{path.name}:{node.lineno}", branch))
    return found


def _words(where, node):
    if isinstance(node, (ast.Constant, ast.JoinedStr)):
        return None  # a sentence, not a command line
    assert isinstance(node, ast.Tuple), f"{where}: a try_ must be a tuple of words or a sentence"
    words = []
    for elt in node.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            words.append(elt.value)
            continue
        source = ast.unparse(elt)
        assert source in out.TRY_SAMPLES, f"{where}: register a sample for {source!r} in out.TRY_SAMPLES"
        words.append(out.TRY_SAMPLES[source])
    return words


def _parses(words):
    err, std = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(std):
        try:
            build_parser().parse_args(words)
        except SystemExit as e:
            return e.code == 0 and "--help" in words
    return True


TEMPLATES = _templates()


def test_the_walk_finds_the_templates():
    assert len(TEMPLATES) >= 40, "the AST walk must see the tree's try_ arguments (a walk finding none tests nothing)"


@pytest.mark.parametrize("where, node", TEMPLATES, ids=[w for w, _ in TEMPLATES])
def test_template_parses_with_the_real_parser(where, node):
    words = _words(where, node)
    if words is None:
        text = node.value if isinstance(node, ast.Constant) else ""
        if text.startswith("apuq "):
            assert _parses(text.split()[1:]), f"{where}: the command sentence must parse"
        return
    assert _parses(words), f"{where}: the filled template must parse with the real parser"


def test_kn_an_unregistered_word_does_not_parse():
    assert not _parses(["queue", "lst"])
    assert not _parses(["server", "start", "--port", "not-a-port"])


def test_every_registered_sample_is_used():
    used = set()
    for _, node in TEMPLATES:
        for branch in getattr(node, "elts", ()):
            if not isinstance(branch, ast.Constant):
                used.add(ast.unparse(branch))
    assert set(out.TRY_SAMPLES) == used, "TRY_SAMPLES must name exactly the expressions the templates use"


def _observed_try_lines(stderr: str):
    return [line.removeprefix("try: ") for line in stderr.splitlines() if line.startswith("try: apuq ")]


def test_observed_try_lines_parse(tmp_path):
    env = QuietEnv({k: v for k, v in os.environ.items() if not k.startswith("APU")})
    env.update(HOME=str(tmp_path), APUQ_HOME=str(tmp_path / "apuq"))
    seen = []
    for argv in (["server", "status"], ["queue", "list"], ["goal", "list", "stocks"], ["queue", "lst"]):
        # QuietEnv + quiet_start(): a failed start never renders the env (quiet_env.py).
        with quiet_start():
            proc = quiet(subprocess.run([sys.executable, "-m", "apuq.cli", *argv], capture_output=True, text=True,
                                        env=env, timeout=60))
        seen += _observed_try_lines(proc.stderr)
    assert seen, "these refusals must print try: lines"
    bad = [line for line in seen if not _parses(line.split()[1:])]
    assert not bad, "every observed try: line must parse"
