"""Exit codes, the error/because/try form, and redaction: the one output module of the command tree (HLD §6)."""

from __future__ import annotations

import contextvars
import difflib
import re
import sys

from ..names import TOKEN_RUN

OK, NO, USAGE, NOT_FOUND, AUTH, CONFLICT, LIMIT, UNREACHABLE = range(8)
INTERRUPTED = 130  # the signal convention, outside the table (HLD §6)
EXIT_CODES = {
    OK: "done",
    NO: "the command ran and the answer is no (a goal not answered, a check that failed)",
    USAGE: "the command line or an input file is invalid",
    NOT_FOUND: "a named thing does not exist",
    AUTH: "identity or rights: no token, a refused token file, or a missing right",
    CONFLICT: "the state forbids it (already running, already exists, a claim conflict)",
    LIMIT: "a harness usage limit; retry after the time given",
    UNREACHABLE: "no server answers (not started, crashed, or unreachable)",
}
HTTP_EXIT = {400: USAGE, 401: AUTH, 403: AUTH, 404: NOT_FOUND, 409: CONFLICT, 413: USAGE, 422: USAGE}


def exit_for_status(status: int) -> int:
    """HTTP status -> exit code (HLD §6): a transport failure or a 5xx is UNREACHABLE."""
    return HTTP_EXIT.get(status, UNREACHABLE if status >= 500 else NO)


def redact(text: str) -> str:
    """Any token-shaped run (48+ URL-safe characters, the refusal log's rule) becomes [redacted]."""
    return TOKEN_RUN.sub("[redacted]", text)


# A-T9 CSO N1 (task-f52e540d): rejected argv is echoed (HLD §6 "Parser errors"), but a value is replaced by
# [redacted] even under 48 characters when it is a credential by name or by shape. By name: the value of an option
# with a word token, secret, key, apikey, password, passwd, passphrase, auth, bearer or credential(s) in its name
# (`--token X`, `--api-key=X`; `--tokenizer` is not one). By shape: a word holding a known credential prefix
# (GitHub ghp_/gho_/ghu_/ghs_/ghr_/github_pat_, sk-, Slack xox?-/xapp-, AWS AKIA..., a JWT's eyJ..., GitLab glpat-,
# npm_, hf_, pypi-). It may also hide an ordinary value given to such an option (a --token-file path) or a word that
# starts like one (sk-learn).
# Name words are split on -, _ and camelCase (--accessToken, --clientSecret); --pass, --pwd and --pat count too.
# Not covered (peer NIT 1): a credential under 48 characters with none of these names or shapes, such as a bare
# hex or base64 secret, or an option named in another language; and the value after an abbreviated name
# (`--tok X`): every apuq parser refuses abbreviations (allow_abbrev=False), so it reaches no secret option and
# is shown as an unrecognized argument (ceo CSO N3, 115c388).
# Peer B1: the value after a secret-named word is hidden wherever argparse puts it
# (an extra, or the next positional's invalid choice): _Parser.parse_known_args records every hidden value for
# the parse, and shown_value hides any of them.
SECRET_WORDS = frozenset({"token", "secret", "key", "apikey", "password", "passwd", "passphrase", "pass", "pwd", "pat",
                          "auth", "bearer", "credential", "credentials"})
SECRET_SHAPE = re.compile(r"(?:\bgh[pousr]_|\bgithub_pat_|\bsk-|\bxox[abposr]-|\b(?:AKIA|ASIA)[0-9A-Z]{12}"
                          r"|\bAIza[0-9A-Za-z_-]{8}|\beyJ[A-Za-z0-9_-]+\."
                          # secrev A-T9 NIT-1: GitLab, npm, Hugging Face, PyPI, Slack app tokens. Each needs a body
                          # after the prefix (8+ token characters, Slack's -<digit>-), so glpatch, hf, npm_config_x
                          # and pypi-index stay shown.
                          r"|\bglpat-[0-9A-Za-z_-]{8}|\bnpm_[0-9A-Za-z]{8}|\bhf_[0-9A-Za-z]{8}"
                          r"|\bpypi-[0-9A-Za-z_-]{8}|\bxapp-[0-9]-[0-9A-Za-z])")
_HIDDEN: contextvars.ContextVar = contextvars.ContextVar("apuq_cli_hidden_argv", default=None)


def secret_option(name: str) -> bool:
    """True when an option's name (``--api-key``, ``--accessToken``) has a credential word as one of its parts."""
    if not name.startswith("-"):
        return False
    words = re.split(r"[-_ ]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name.lstrip("-")).lower())
    # Peer r2 N2: a plural names the same thing (--tokens, --keys, --secrets).
    return any(w in SECRET_WORDS or (w.endswith("s") and w[:-1] in SECRET_WORDS) for w in words)


def hidden_values(words) -> frozenset:
    """Each argv word, or ``=`` value, that masked_argv replaces: the values no parser message may show."""
    hidden, hide_next = set(), False
    for word in words:
        name, eq, value = word.partition("=")
        if hide_next or SECRET_SHAPE.search(word):
            hidden.add(word)
        if eq and (secret_option(name) or SECRET_SHAPE.search(word)):
            hidden.add(value)
        hide_next = secret_option(name) and not eq  # peer r2 B2: a secret name re-arms, even when itself hidden
    return frozenset(hidden)


def masked_argv(words) -> list[str]:
    """Rejected argv words with each credential value (by name or shape, see SECRET_WORDS) as ``[redacted]``."""
    out, hide_next = [], False
    for word in words:
        name, eq, _ = word.partition("=")
        if hide_next:  # the value after `--token`, whatever it looks like; a secret name re-arms (peer r2 B2)
            out.append("[redacted]")
            hide_next = secret_option(name) and not eq
            continue
        if secret_option(name):
            out.append(name + "=[redacted]" if eq else word)
            hide_next = not eq
        elif SECRET_SHAPE.search(word):
            out.append(name + "=[redacted]" if eq and word.startswith("-") else "[redacted]")
        else:
            out.append(word)
    return out


def shown_value(value: str, secret: bool = False) -> str:
    """A rejected argv value inside a parser error (A-T9 CSO N1, N2): quoted, ``[redacted]`` when it is a
    credential or holds a token run, at most 128 characters, every non-printable character escaped by repr."""
    from ..names import shown
    if secret or SECRET_SHAPE.search(value) or value in (_HIDDEN.get() or ()):
        return "'[redacted]'"
    return shown(redact(value))


class CliError(Exception):
    """A refusal the tree prints as ``error:`` / ``because:`` / ``try:`` and exits with ``code``.

    ``try_`` is a tuple ``(noun, verb, *args)`` rendered with the program that ran (``apuq`` or ``apu``), or a
    plain sentence; ``None`` prints no ``try:`` line."""

    def __init__(self, code: int, what: str, because: str, try_: tuple[str, ...] | str | None = None):
        super().__init__(what)
        self.code, self.what, self.because, self.try_ = code, what, because, try_

    def lines(self, prog: str) -> list[str]:
        out = [f"error: {self.what}", f"because: {self.because}"]
        if self.try_ is not None:
            out.append("try: " + (try_(prog, *self.try_) if isinstance(self.try_, tuple) else self.try_))
        # Refusal fields may contain caller text: keep each on one terminal-safe line.
        return [_cell(redact(line)) for line in out]


def try_(prog: str, *words: str) -> str:
    """A ``try:`` command line: the program, then the noun, verb and arguments."""
    return " ".join((prog, *words))


# The sample value for each non-constant word of a ``try_`` template in apuq/cli (keyed by its source text), so
# T9's parse test can fill every template and parse it with the real parser (HLD §6, §10). A new template word
# without a sample fails that test.
TRY_SAMPLES = {
    "queue": "stocks",
    "name": "stocks",
    "args.queue": "stocks",
    "args.protocol": "goals",
    "str(port % 65535 + 1)": "8081",
    "shown(cid, False)": "c-trip",
}

_INVALID_CHOICE = re.compile(r"invalid choice: '([^']*)'")


def parser_error(prog: str, message: str, choices=()) -> CliError:
    """An argparse refusal as error/because/try (HLD §6 "Parser errors").

    The message keeps the values argparse names (``invalid choice: 'lst'``), with every token-shaped run replaced
    (``CliError.lines`` redacts). An invalid choice gets ``did you mean '<path>'?`` from difflib over the registered
    ``choices`` of the parser that refused it; ``prog`` is that parser's program path (``apuq goal``)."""
    because = message
    found = _INVALID_CHOICE.search(message)
    if found and choices and found.group(1) != "[redacted]":  # no hint for a hidden word (peer r2 N3)
        close = difflib.get_close_matches(found.group(1), list(choices), n=1, cutoff=0.6)
        if close:
            path = " ".join([*prog.split()[1:], close[0]])
            because += f"; did you mean '{path}'?"
    return CliError(USAGE, "invalid command line", because, f"{prog} --help")


def emit(error: CliError, prog: str, stream=None) -> None:
    for line in error.lines(prog):
        print(line, file=stream or sys.stderr)


def note(text: str) -> None:
    """Progress, counts and hints go to stderr; stdout carries only data (HLD §6). A note may carry caller or server
    text, so it is redacted, then every non-printable character becomes ``?`` (one terminal-safe line, the rule of
    ``CliError.lines``). Unlike ``_cell`` an empty note stays empty (task-10a11935)."""
    print("".join(ch if ch.isprintable() else "?" for ch in redact(text)), file=sys.stderr)


def _cell(value) -> str:
    """One table cell: ``-`` when missing or empty; every non-printable character (an escape, a newline, a carriage
    return, a bell) becomes ``?``, so a server value can neither drive the terminal nor split a ``-q`` line (CSO NIT-2
    on Q-T2b: migrated legacy names are not revalidated)."""
    if value in (None, ""):
        return "-"
    return "".join(ch if ch.isprintable() else "?" for ch in str(value))


def render(rows: list[dict], columns: tuple[str, ...], fmt: str, stream=None) -> None:
    """Data on stdout (HLD §6): ``table`` is a header and left-aligned columns, ``ids`` the first column only.
    A cell that is missing or empty prints ``-`` so every row keeps its column count."""
    stream = stream or sys.stdout
    cells = [[_cell(row.get(c)) for c in columns] for row in rows]
    if fmt == "ids":
        for line in cells:
            print(line[0], file=stream)
        return
    widths = [max([len(c)] + [len(line[i]) for line in cells]) for i, c in enumerate(columns)]
    for line in [list(columns), *cells]:
        print("  ".join(v.ljust(w) for v, w in zip(line, widths)).rstrip(), file=stream)
