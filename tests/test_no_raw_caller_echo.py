"""CI check for the "caller value echoed raw" class (task-33bc563d; apuq #94, #95 and #96 each had one; rule from
security-check record c34d3423).

Every error message built from an f-string in apuq/*.py — a ``raise`` whose exception holds an f-string, or an
exception's ``super().__init__(f"...")``, and the same for ``"...".format(x)``, ``"..." % x`` and ``"..." + x`` — must show each interpolated value through ``names.shown()`` /
``redacted()``, or the value must be in SERVER_OWNED with a one-word reason that a reviewer agreed. An entry is keyed
by (file, the f-string's template with its !r/!s conversions, the expression's source text; for a conditional, each
branch that is not a shown()/redacted() call is its own expression): moving a line does not break it, and an allowed
``{name}`` in one message does not allow a raw ``{name}`` in another (bf9d3f24 had both in guards.py). A stale entry,
one that no longer matches any site, fails too, so the list stays the reviewed one.

Reasons: constant (a module constant); literal (the callers pass a string literal); internal (set by server code,
never from a request); validated (the code just checked it against a closed set or a rule with no 48-run); bounded-int
(an int the server computed or stored with a bound: a list index or length, or a stored wip, which create_queue caps
at MAX_INTEGER, 19 digits; a caller int is NOT one, since 10**60 is 61 digits and fits a 48-run, CSO r3 on #96, so it
goes through shown(str(x), False)); stored (a goal's ref or version as the store holds it, shown to a caller
that already passed the access check); authenticated (an identity the server authenticated); gated (reached only
after the access check on that queue, and the value is that queue's own name); checked (a parameter of a refusal
builder or helper in BUILDERS, whose every call this check reads, or the text of an exception raised under this check);
argparse (a parser message: argparse quotes each value it names with %r, so it holds no newline; apuq raises no
ArgumentTypeError; CliError.lines redacts any token run); celled (built only from literals, _cell() of server values and
a shown() free-text note: no control character, so no forged line; CliError.lines redacts any token run; not capped
as a whole, since a cap would cut the retry_after the caller needs).

Matching is by name (peer NIT 3 on task-f52e540d): SAFE_CALLS trusts any function called shown, redacted or
shown_value, and an entry allows its expression's text, not where the value came from; a reviewer reads both.

Since Q-T9 CSO B1 (task-0696db1e) the same rule covers every argument of a CLI refusal builder (CliError,
parser_error and the helpers in BUILDERS), raised, returned or emitted: a bare ``_cell(str(path))`` or a name holding
a caller value is flagged like an f-string interpolation, keyed as ``CliError(<parameter>)``.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAFE_CALLS = {"shown", "redacted", "shown_value"}  # shown_value: out.py, shown(redact(v)) or a literal (A-T9 N1/N2)
# The CLI refusal builders and the helpers that pass a parameter straight into one, with their parameters in order
# (task-0696db1e: CSO B1 on Q-T9 was a parser_error() call that was emitted, never raised). Every argument of a call to
# one is checked like an interpolated value; SKIPPED names the ones never printed raw: CliError's exit code,
# parser_error's choices (difflib input only) and the path the two _refused helpers show through shown() themselves.
BUILDERS = {"CliError": ("code", "what", "because", "try_"), "parser_error": ("prog", "message", "choices"),
            "invalid": ("reason", "try_"), "invalid_response": ("what",), "_refused": ("path", "because"),
            "_record_refused": ("path", "because"), "_turn_refused": ("e", "queue", "not_added", "try_")}
SKIPPED = {"CliError": {"code"}, "parser_error": {"choices"}, "_refused": {"path"}, "_record_refused": {"path"},
           "_turn_refused": {"e"}}

SERVER_OWNED = {
    ("bearer.py", "no token file: pass --tokens or set ${TOKENS_ENV}", "TOKENS_ENV"): "constant",
    # A-T9 CSO N2 (task-f52e540d): _Parser's own invalid-choice / invalid-value messages; the value goes through
    # shown_value(); the choices are the parser's registered names, the type name is the type callable's __name__.
    ("cli/__init__.py", "invalid choice: {shown_value(str(value), secret)} (choose from {choices})", "choices"): "internal",
    ("cli/__init__.py", "invalid {kind}value: {shown_value(arg_string, secret)}", "kind"): "constant",
    ("cli/__init__.py", "identity must be {IDENTITY_RULE}: {shown(args.identity)}", "IDENTITY_RULE"): "constant",
    ("cli/client.py", "server.json {problem}", "problem"): "internal",
    ("cli/local.py", "{shown(str(path))} {problem}", "problem"): "internal",
    ("cli/local.py", "{shown(str(where))} {problem}", "problem"): "internal",
    ("cli/local.py", "{what} did not start", "what"): "literal",
    ("cli/local.py", "{what} is already running", "what"): "literal",
    ("cli/secrets.py", "the tokens file names an owner but the keychain entry {OWNER_ENTRY} is gone", "OWNER_ENTRY"):
        "constant",
    ("cli/secrets.py", "{TOKEN_FILE_ENV} is refused", "TOKEN_FILE_ENV"): "constant",
    ("cli/secrets.py", "set {TOKEN_FILE_ENV} to a 0600 file", "TOKEN_FILE_ENV"): "constant",
    ("cli/server.py", "server.json {problem}", "problem"): "internal",
    ("cli/secrets.py", "unset {TOKEN_FILE_ENV} to use the Windows Credential Locker", "TOKEN_FILE_ENV"): "constant",
    ("cli/server.py", "/healthz did not answer within {int(START_WAIT)} s; its log is {shown(str(log))}",
     "int(START_WAIT)"): "constant",
    ("cli/server.py", "server.lock is still held after {int(STOP_WAIT)} s", "int(STOP_WAIT)"): "constant",
    # #141 (apuq 8d25a9b2): --lease-seconds bounds are the module constant server.LEASE_RANGE = (60, 3600); the
    # conversation show field name comes from the loop's own literal tuple ("queue", "conversation id").
    ("cli/conversation_show.py", "{field} {shown(value, False)} must be 1-128 letters, digits, dot, dash or underscore",
     "field"): "literal",
    ("cli/server.py", "--lease-seconds must be {LEASE_RANGE[0]} to {LEASE_RANGE[1]}", "LEASE_RANGE[0]"): "constant",
    ("cli/server.py", "--lease-seconds must be {LEASE_RANGE[0]} to {LEASE_RANGE[1]}", "LEASE_RANGE[1]"): "constant",
    ("cli/serverproc.py", "--lease-seconds must be {LEASE_RANGE[0]} to {LEASE_RANGE[1]}", "LEASE_RANGE[0]"): "constant",
    ("cli/serverproc.py", "--lease-seconds must be {LEASE_RANGE[0]} to {LEASE_RANGE[1]}", "LEASE_RANGE[1]"):
        "constant",
    ("conversations.py", "{field}: content limit exceeded", "field"): "literal",
    ("conversations.py", "{field}: expected 1-128 letters, digits, dot, dash or underscore", "field"): "literal",
    ("conversations.py", "{field}: non-empty text required", "field"): "literal",
    ("conversations.py", "{field}: out of bounds", "field"): "literal",
    ("conversations.py", "{field}: text must be valid Unicode; a lone surrogate is refused", "field"): "literal",
    ("core.py", "{field} must be {IDENTITY_RULE}: {shown(value)}", "field"): "literal",
    ("core.py", "{field} must be {IDENTITY_RULE}: {shown(value)}", "IDENTITY_RULE"): "constant",
    ("core.py", "invalid state filter: {shown(state)}; valid states: {', '.join(STATES)}", "', '.join(STATES)"): "constant",
    ("core.py", "tokens: the goal's total would exceed {MAX_INTEGER}", "MAX_INTEGER"): "constant",
    ("core.py", "acceptance[{i}].known_negative must be true or false", "i"): "bounded-int",
    ("core.py", "acceptance[{i}]: expected {check: str, known_negative?: bool}", "i"): "bounded-int",
    ("core.py", "block kind must be one of {BLOCK_KINDS}: {shown(kind)}", "BLOCK_KINDS"): "constant",
    ("core.py", "claim_generation is required for {action}", "action"): "internal",
    ("core.py", "conflict: {g.ref} changed since version {g.version}", "g.ref"): "stored",
    ("core.py", "conflict: {g.ref} changed since version {g.version}", "g.version"): "stored",
    ("core.py", "no such goal: {goal_ref}", "goal_ref"): "gated",
    ("core.py", "principal must be {IDENTITY_RULE}: {shown(principal)}", "IDENTITY_RULE"): "constant",
    ("core.py", "queue name must be {QUEUE_RULE}: {shown(name)}", "QUEUE_RULE"): "constant",
    ("core.py", "refusal cursor must be between 0 and {MAX_INTEGER} and limit between 1 and {REFUSAL_PAGE_MAX}",
     "MAX_INTEGER"): "constant",
    ("core.py", "refusal cursor must be between 0 and {MAX_INTEGER} and limit between 1 and {REFUSAL_PAGE_MAX}",
     "REFUSAL_PAGE_MAX"): "constant",
    ("core.py", "result content for {media_type} must be a string", "media_type"): "validated",
    ("core.py", "result is {len(data)} bytes; the limit is {self.max_result_bytes}", "len(data)"): "bounded-int",
    ("core.py", "result is {len(data)} bytes; the limit is {self.max_result_bytes}", "self.max_result_bytes"):
        "internal",
    ("core.py", "result media_type must be one of {RESULT_MEDIA_TYPES}", "RESULT_MEDIA_TYPES"): "constant",
    ("core.py", "right must be one of {RIGHTS}: {shown(right)}", "RIGHTS"): "constant",
    ("core.py", "size must be one of {sorted(SIZES)}: {shown(size)}", "sorted(SIZES)"): "constant",
    ("core.py", "wip must be at most {MAX_INTEGER}", "MAX_INTEGER"): "constant",
    ("credentials.py", "identity must be {IDENTITY_RULE}: {shown(identity)}", "IDENTITY_RULE"): "constant",
    ("errors.py", "missing grant: {right} on {shown(queue, False)} for {shown(principal, False)}", "right"):
        "internal",
    ("errors.py", "refused: {action} on {ref} in state {state}", "action"): "validated",
    ("errors.py", "refused: {action} on {ref} in state {state}", "ref"): "stored",
    ("errors.py", "refused: {action} on {ref} in state {state}", "state"): "stored",
    ("errors.py", "refused: {action} on {shown(ref, False)} needs {role}; {shown(actor, False)} is not {role}{tail}",
     "action"): "validated",
    ("errors.py", "refused: {action} on {shown(ref, False)} needs {role}; {shown(actor, False)} is not {role}{tail}",
     "role"): "literal",
    ("errors.py", "refused: {action} on {shown(ref, False)} needs {role}; {shown(actor, False)} is not {role}{tail}",
     "tail"): "internal",
    ("errors.py", "refused: {queue} already holds {wip} goals in_progress (WIP {wip})", "queue"): "gated",
    ("errors.py", "refused: {queue} already holds {wip} goals in_progress (WIP {wip})", "wip"): "bounded-int",
    ("errors.py", "stale claim: {ref} is at claim generation {current}; this call presented {shown(str(presented), False)}",
     "current"): "stored",
    ("errors.py", "stale claim: {ref} is at claim generation {current}; this call presented {shown(str(presented), False)}",
     "ref"): "stored",
    ("guards.py", "{name} takes {PREDICATES[name]} argument(s), got {len(args)}: {shown(text)}", "PREDICATES[name]"):
        "validated",
    ("guards.py", "{name} takes {PREDICATES[name]} argument(s), got {len(args)}: {shown(text)}", "len(args)"): "bounded-int",
    ("guards.py", "{name} takes {PREDICATES[name]} argument(s), got {len(args)}: {shown(text)}", "name"): "validated",
    ("http.py", "claim_generation is only accepted on worker actions, not {a}", "a"): "validated",
    ("http.py", "result is only accepted with evidence, not {a}", "a"): "validated",
    ("openapi.py", "QUERY_BOUNDS names parameters the server does not have: {sorted(unused)}", "sorted(unused)"):
        "internal",
    ("store.py", "unknown goal column: {k}", "k"): "internal",
    # task-0696db1e (Q-T9 CSO B1 + N3): the arguments of every CLI refusal builder (BUILDERS), reviewed one by one.
    ("cli/__init__.py", "parser_error(message)", "message"): "argparse",
    ("cli/__init__.py", "parser_error(prog)", "self.prog"): "internal",
    ("cli/__init__.py", "parser_error(prog)", "path"): "internal",
    ("cli/client.py", "CliError(because)", "NO_SERVER"): "constant",
    # #140 forward onto 9a720393 (J15 conversation noun): reviewed one by one, cid goes through shown().
    ("cli/conversation.py", "{what} is empty", "what"): "literal",
    ("cli/conversation.py", "CliError(what)", "what"): "literal",
    ("cli/conversation.py", "CliError(because)", "e.because"): "checked",
    # #144 forward onto c49467ce: _turn_refused is a builder (BUILDERS); its parameters are checked at every call.
    ("cli/conversation.py", "CliError(what)", "not_added"): "checked",
    ("cli/conversation.py", "CliError(what)", 'not_added.replace("was not added", "may not have been added")'): "checked",
    ("cli/conversation.py", "CliError(try_)", "try_"): "checked",
    ("cli/conversation.py", "CliError(try_)", "e.try_"): "checked",
    ("cli/conversation.py", "_turn_refused(queue)", "args.queue"): "gated",
    ("cli/conversation.py", "_turn_refused(not_added)", "what"): "literal",
    ("cli/conversation.py", "_turn_refused(try_)", "e.try_"): "checked",
    ("cli/conversation.py", "_turn_refused(try_)", "args.queue"): "gated",
    ("cli/conversation.py", "CliError(try_)", "queue"): "gated",
    ("cli/goal.py", "invalid(try_)", "args.queue"): "gated",
    ("cli/export.py", "CliError(try_)", "name"): "validated",
    ("cli/goal.py", "CliError(because)", "reason"): "checked",
    ("cli/goal.py", "CliError(try_)", "try_"): "checked",
    ("cli/goal.py", "{shown(path, False)}: acceptance item {i+1} requires check text and optional known_negative boolean",
     "i+1"): "bounded-int",
    ("cli/goal.py", "JSONL line {line_number} must be an object of string values", "line_number"): "bounded-int",
    ("cli/goal.py", "goal add sends at most 1000 goals in one all-or-none batch (got {len(rows)})", "len(rows)"):
        "bounded-int",
    ("cli/goal.py", "template names {{field}}; the input has columns {shown(', '.join(c for c in row if c is not None), "
     "False)}", "field"): "validated",
    ("cli/goal.py", "row {number} column {field} is empty or missing", "field"): "validated",
    ("cli/goal.py", "row {number} column {field} is empty or missing", "number"): "bounded-int",
    ("cli/goal.py", "row {number}: {failure}", "failure"): "checked",
    ("cli/goal.py", "row {number}: {failure}", "number"): "bounded-int",
    ("cli/goal.py", "row {number}: goal text is empty", "number"): "bounded-int",
    ("cli/goal.py", "CliError(try_)", "args.queue"): "gated",
    ("cli/local.py", "{shown(str(path))} {because}", "because"): "checked",
    # #148 (userns): the state-directory refusal's because: is inline, so each branch is walked;
    # NOT_PROVEN is local.py's module string, "is not proven yours (the kernel refused an owner open)".
    ("cli/local.py", "{shown(str(target))} {NOT_PROVEN}", "NOT_PROVEN"): "constant",
    ("cli/local.py", "_record_refused(because)", 'problem or "is not a JSON record"'): "literal",
    ("cli/local.py", "CliError(because)", "problem"): "literal",
    ("cli/out.py", "CliError(because)", "because"): "checked",
    ("cli/out.py", "{prog} --help", "prog"): "checked",
    ("cli/queue.py", "CliError(try_)", "args.protocol"): "validated",
    ("cli/queue.py", "CliError(because)", "e.because"): "checked",
    ("cli/queue.py", "CliError(try_)", "name"): "validated",
    ("cli/secrets.py", "{shown(str(path))} {because}", "because"): "checked",
    ("cli/secrets.py", "_refused(because)", "problem"): "literal",
    ("cli/secrets.py", "_refused(because)", "outcome"): "literal",
    ("cli/secrets.py", "_refused(because)", "_other_home()"): "constant",
    ("cli/secrets.py", "the keychain entry {OWNER_ENTRY} cannot be read or written", "OWNER_ENTRY"): "constant",
    ("cli/secrets.py", "unlock the keychain, or set {TOKEN_FILE_ENV} to a 0600 file", "TOKEN_FILE_ENV"): "constant",
    ("cli/server.py", "CliError(because)", "client.NO_SERVER"): "constant",
    ("cli/server.py", "CliError(try_)", "str(port % 65535 + 1)"): "bounded-int",
    ("cli/watch.py", "CliError(try_)", "queue"): "validated",
    ("cli/watch.py", "CliError(because)", "what"): "checked",
    ("cli/watch.py", "CliError(because)", "because"): "celled",
}
REASONS = {"constant", "literal", "internal", "validated", "bounded-int", "stored", "authenticated", "gated", "checked",
           "argparse", "celled"}


def _safe(node: ast.expr) -> bool:
    f = getattr(node, "func", None)
    return isinstance(node, ast.Call) and (
        (isinstance(f, ast.Name) and f.id in SAFE_CALLS) or (isinstance(f, ast.Attribute) and f.attr in SAFE_CALLS))


def _builder(n: ast.AST) -> str | None:
    """The name of a CLI refusal builder this node calls (CliError or parser_error), else None."""
    if not isinstance(n, ast.Call):
        return None
    f = n.func
    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
    return name if name in BUILDERS else None


def _messages(tree: ast.AST):
    """The expressions an error message is built from: a raise's exception, an exception's super().__init__, and
    every CliError(...) or parser_error(...) call, raised, returned or emitted (CSO B1 on Q-T9: the parser's
    "unrecognized arguments" refusal was built and emitted, never raised, so the raise-only walk missed it)."""
    for n in ast.walk(tree):
        if _builder(n):
            yield n
        if isinstance(n, ast.Raise) and n.exc is not None:
            yield n.exc
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "__init__"
              and isinstance(n.func.value, ast.Call) and getattr(n.func.value.func, "id", None) == "super"):
            yield n


def _raw(node: ast.expr) -> list[ast.expr]:
    """The parts of an interpolated value that reach the message unshown: each branch of a conditional must be safe on
    its own (secrev REVISE B2 on 69ad7e6d: ``{shown(x) if isinstance(x, str) else x!r}`` echoed a list raw)."""
    if isinstance(node, ast.IfExp):
        return _raw(node.body) + _raw(node.orelse)
    if isinstance(node, ast.Starred):
        return _raw(node.value)
    return [] if _safe(node) or isinstance(node, ast.Constant) else [node]


def _template(src: str, j: ast.JoinedStr) -> str:
    def part(v):
        if isinstance(v, ast.Constant):
            return v.value
        conv = "" if v.conversion == -1 else "!" + chr(v.conversion)
        return "{" + ast.get_source_segment(src, v.value) + conv + "}"
    return "".join(part(v) for v in j.values)


def _str_side(node: ast.expr) -> bool:
    return isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str))


def _leaves(node: ast.expr):
    """The values a builder argument prints that the string walk in _formatted does not take apart: a tuple
    (``try_``) gives each word, a conditional each branch, a ``+`` without a string side each operand; a literal, an
    f-string, "...".format() and "..." % x / "..." + x are left to the walk."""
    if isinstance(node, ast.Starred):
        node = node.value
    if isinstance(node, (ast.Tuple, ast.List)):
        for e in node.elts:
            yield from _leaves(e)
    elif isinstance(node, ast.IfExp):
        yield from _leaves(node.body)
        yield from _leaves(node.orelse)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and not (
            _str_side(node.left) or _str_side(node.right)):
        yield from _leaves(node.left)
        yield from _leaves(node.right)
    elif _str_side(node) or (isinstance(node, ast.BinOp) and _str_side(node.left)) or (
            isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and _str_side(node.right)) or (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format"
            and isinstance(node.func.value, ast.Constant)):
        return
    elif not (isinstance(node, ast.Constant) and node.value is None):
        yield node


def _builder_args(n: ast.Call):
    """(parameter, value) for each printed argument of a builder call."""
    name = _builder(n)
    params = BUILDERS[name]
    pairs = [(params[i] if i < len(params) else f"arg{i}", a) for i, a in enumerate(n.args)]
    pairs += [(k.arg, k.value) for k in n.keywords]
    for param, a in pairs:
        if param not in SKIPPED.get(name, ()):
            for leaf in _leaves(a):
                yield param, leaf


def _formatted(src: str, message: ast.AST):
    """(template, interpolated value) for every value a message builds in: f-strings, "...".format(), "..." % x and
    "..." + x; and each bare argument of a CliError/parser_error call (``_cell(str(path))`` printed as the because:
    line, task-0696db1e), keyed as ``CliError(<parameter>)``."""
    for n in ast.walk(message):
        if _builder(n):
            for param, a in _builder_args(n):
                yield f"{_builder(n)}({param})", a, n.lineno
        if isinstance(n, ast.JoinedStr):
            for v in n.values:
                if isinstance(v, ast.FormattedValue):
                    yield _template(src, n), v.value, n.lineno
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "format"
              and isinstance(n.func.value, ast.Constant) and isinstance(n.func.value.value, str)):
            for a in [*n.args, *(k.value for k in n.keywords)]:
                yield ast.get_source_segment(src, n), a, n.lineno
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mod) and isinstance(n.left, ast.Constant) \
                and isinstance(n.left.value, str):
            for a in (n.right.elts if isinstance(n.right, ast.Tuple) else [n.right]):
                yield ast.get_source_segment(src, n), a, n.lineno
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            sides = (n.left, n.right)
            if any(isinstance(x, ast.Constant) and isinstance(x.value, str) for x in sides):
                for a in sides:
                    if not isinstance(a, (ast.Constant, ast.JoinedStr, ast.BinOp)):
                        yield ast.get_source_segment(src, n), a, n.lineno


def raw_sites(sources: dict[str, str]) -> list[tuple[str, str, str, int]]:
    """(file, template, expression, line) for every interpolated value not shown through shown()/redacted()."""
    out = []
    for name, src in sorted(sources.items()):
        for message in _messages(ast.parse(src)):
            for template, value, line in _formatted(src, message):
                for leaf in _raw(value):
                    out.append((name, template, ast.get_source_segment(src, leaf), line))
    return sorted(set(out))


def unreviewed(sources: dict[str, str]) -> list[str]:
    return sorted({f"{f}:{line} {{{expr}}} in {template!r}" for f, template, expr, line in raw_sites(sources)
                   if (f, template, expr) not in SERVER_OWNED})


def _tree(directory: Path) -> dict[str, str]:
    # Every module under apuq/, subpackages included (apuq/cli/, G101 T1), keyed by its path relative to apuq/.
    return {p.relative_to(directory).as_posix(): p.read_text(encoding="utf-8") for p in sorted(directory.rglob("*.py"))}


def test_every_raw_value_in_an_error_message_is_reviewed():
    missing = unreviewed(_tree(ROOT / "apuq"))
    assert missing == [], "error messages interpolate a caller value raw; use names.shown() or review it: " + \
        "; ".join(missing)


def test_no_stale_allow_list_entry():
    live = {(f, t, e) for f, t, e, _ in raw_sites(_tree(ROOT / "apuq"))}
    stale = sorted(k for k in SERVER_OWNED if k not in live)
    assert stale == [], f"SERVER_OWNED entries that match no site (remove them): {stale}"


def test_every_entry_has_a_known_reason():
    assert {r for r in SERVER_OWNED.values()} <= REASONS


def test_known_negative_a_planted_raw_echo_fails_and_shown_passes(tmp_path):
    (tmp_path / "planted.py").write_text('def f(caller):\n    raise ValueError(f"x {caller}")\n')
    assert unreviewed(_tree(tmp_path)) == ["planted.py:2 {caller} in 'x {caller}'"]
    (tmp_path / "planted.py").write_text('def f(caller):\n    raise ValueError(f"x {shown(caller)}")\n')
    assert unreviewed(_tree(tmp_path)) == []
    (tmp_path / "planted.py").write_text('class E(Exception):\n    def __init__(self, q):\n'
                                         '        super().__init__(f"refused: {q}")\n')
    assert unreviewed(_tree(tmp_path)) == ["planted.py:3 {q} in 'refused: {q}'"]


def test_known_negative_each_branch_of_a_conditional_must_be_safe(tmp_path):
    # secrev REVISE B2 on 69ad7e6d: an IfExp keyed as one expression let the raw else-branch through.
    (tmp_path / "planted.py").write_text(
        'def f(x):\n    raise ValueError(f"x {shown(x) if isinstance(x, str) else x!r}")\n')
    assert unreviewed(_tree(tmp_path)) == [
        "planted.py:2 {x} in 'x {shown(x) if isinstance(x, str) else x!r}'"]
    (tmp_path / "planted.py").write_text('def f(x):\n    raise ValueError(f"x {shown(x) if x else redacted(x)!r}")\n')
    assert unreviewed(_tree(tmp_path)) == []


def test_known_negative_format_percent_and_concat_are_checked(tmp_path):
    (tmp_path / "planted.py").write_text('def f(c):\n    raise ValueError("a {}".format(c))\n'
                                         'def g(c):\n    raise ValueError("b %s" % (c,))\n'
                                         'def h(c):\n    raise ValueError("c " + c)\n'
                                         'def k(c):\n    raise ValueError("d " + shown(c))\n')
    assert unreviewed(_tree(tmp_path)) == ["planted.py:2 {c} in '\"a {}\".format(c)'",
                                           "planted.py:4 {c} in '\"b %s\" % (c,)'",
                                           "planted.py:6 {c} in '\"c \" + c'"]


def test_known_negative_every_builder_argument_form_is_checked(tmp_path):
    (tmp_path / "planted.py").write_text(
        'def a(c):\n    return CliError(1, "w", c)\n'
        'def b(c):\n    emit(parser_error("apuq", "x: " + " ".join(c)), "apuq")\n'
        'def d(c):\n    raise CliError(1, "w", "b", try_=("goal", "list", c))\n'
        'def e(c):\n    raise CliError(1, "w", _cell(str(c)))\n'
        'def f(c, d):\n    raise CliError(1, "w", c + d)\n'
        'def g(c):\n    invalid(c)\n'
        'def h(c):\n    raise CliError(1, "w", shown(c, False), ("goal", "list", shown(c)))\n')
    assert unreviewed(_tree(tmp_path)) == [
        "planted.py:10 {c} in 'CliError(because)'", "planted.py:10 {d} in 'CliError(because)'",
        "planted.py:12 {c} in 'invalid(reason)'", "planted.py:2 {c} in 'CliError(because)'",
        "planted.py:4 {\" \".join(c)} in '\"x: \" + \" \".join(c)'", "planted.py:6 {c} in 'CliError(try_)'",
        "planted.py:8 {_cell(str(c))} in 'CliError(because)'"]  # h(): shown() in because and try_ passes
