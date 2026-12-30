"""A-T9 CSO NITs N1-N3 (task-f52e540d; seeds/cso/2026-12-07-apu-a-t9-7550e73-cso.md), all in APUQ's parser code.

N1: a rejected value that is a credential by its option's name or by its shape is not echoed, even under 48 chars.
N2: an invalid choice or invalid typed value is shown capped at 128 characters, with no control character.
N3: a command's usage line names every option its parser has, and a '%' in it neither crashes nor doubles."""

from __future__ import annotations

import argparse
import dataclasses

import pytest

from apuq.cli import _Parser, build_parser, tree


def _refusal(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    captured = capsys.readouterr()
    return exc.value.code, captured.out + captured.err


GHP = "ghp_" + "x" * 36  # a 40-character GitHub PAT shape (CSO K4)
SHORT = [
    ("queue", "list", "--token", GHP),                       # K4: option named token, value under 48
    ("queue", "list", "--token", "z" * 47),                   # K4c
    ("queue", "list", "--token=" + "z" * 30 + "." + "z" * 30),  # K4d: '.' splits the 48-run
    ("queue", "list", "--api-key", "hunter2hunter2"),        # any option naming a key, secret, password, auth
    ("queue", "list", "--password=hunter2hunter2"),
    ("queue", "list", "sk-abcdef0123456789"),               # K4b: a known secret prefix as a stray positional
    ("queue", "list", GHP),
    ("queue", "list", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"),  # a JWT, each segment under 48
]


@pytest.mark.parametrize("argv", SHORT, ids=range(len(SHORT)))
def test_n1_a_short_credential_is_not_echoed(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    value = argv[-1].split("=", 1)[-1]
    parts = [value, *value.split(".")]
    leaked = [p for p in parts if len(p) >= 8 and p in text]
    assert code == 2 and "[redacted]" in text, text
    assert leaked == [], "a credential-shaped rejected value was echoed"


@pytest.mark.parametrize("argv,shown", [
    (("queue", "list", "abcdefghijkl"), "abcdefghijkl"),
    (("queue", "list", "--color", "always"), "--color always"),
    (("queue", "list", "--tokenizer-model", "small"), "--tokenizer-model small"),  # 'token' only as a whole word
    (("queue", "list", "skip-this"), "skip-this"),
])
def test_n1_kn_an_ordinary_short_argument_is_still_shown(argv, shown, capsys):
    code, text = _refusal(list(argv), capsys)
    assert code == 2 and shown in text and "[redacted]" not in text, text


LONG = "ab." * 140  # 420 characters, no 48-run (CSO K5b)


@pytest.mark.parametrize("argv", [
    (LONG,),                                   # root command: invalid choice
    ("goal", LONG),                            # verb: invalid choice
    ("goal", "watch", "q", "--lines", LONG),   # invalid typed value
    ("server", "start", "--port", LONG),       # invalid int value
])
def test_n2_an_invalid_value_is_capped(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    because = next(line for line in text.splitlines() if line.startswith("because: "))
    assert code == 2 and LONG[:129] not in text and "..." in because, because
    assert len(because) < 400, "the refused value must be capped at 128 characters"


@pytest.mark.parametrize("argv", [
    ("x\x1b]0;t\x07",), ("goal", "x\x1b[2Jy\x9b"), ("server", "start", "--port", "1\x1b[31m"),
    ("goal", "x\r\ntry: apuq rm -rf"),
])
def test_n2_an_invalid_value_has_no_control_character(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    controls = [ch for ch in text if not ch.isprintable() and ch != "\n"]
    assert code == 2 and controls == [], repr(text)
    assert sum(line.startswith("try:") for line in text.splitlines()) == 1, text


def test_n2_kn_a_short_invalid_choice_still_names_the_value_and_suggests(capsys):
    _, text = _refusal(["queue", "lst"], capsys)
    assert "invalid choice: 'lst'" in text and "try: apuq queue --help" in text, text
    _, text = _refusal(["goal", "ad"], capsys)
    assert "did you mean 'goal add'?" in text, text


def _usage_block(output):
    lines = output.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("USAGE: "))
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith(" ")), len(lines))
    return "\n".join(lines[start:end])


def _apu_like(monkeypatch=None, extra=None):
    parser = _Parser(prog="apu")
    sub = parser.add_subparsers(dest="command", required=True)
    tree.mount(sub, prog="apu")  # with the apu-only shortcuts
    if extra:
        goal = sub.choices["goal"]
        verbs = next(a for a in goal._actions if isinstance(a, argparse._SubParsersAction))
        for p in (verbs.choices["add"], sub.choices["add"]):
            extra(p)
    return parser


@pytest.mark.parametrize("prefix", [["goal", "add"], ["add"]])
def test_n3_an_added_option_reaches_the_usage_line_with_its_percent(prefix, capsys):
    parser = _apu_like(extra=lambda p: p.add_argument("--percent-control", metavar="VALUE%"))
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([*prefix, "--help"])
    usage = _usage_block(capsys.readouterr().out)
    assert exc.value.code == 0
    assert "[--percent-control VALUE%]" in usage and "%%" not in usage, usage


def test_n3_a_percent_in_a_row_usage_does_not_crash(monkeypatch, capsys):
    rows = tuple(dataclasses.replace(c, usage=c.usage + " [--rate 50%]") if (c.noun, c.verb) == ("goal", "add")
                 else c for c in tree.COMMANDS)
    monkeypatch.setattr(tree, "COMMANDS", rows)
    monkeypatch.setattr(tree, "ALIASES", {c.verb: c for c in rows if c.noun == "goal"
                                          and c.verb in {"add", "watch", "result", "export"}})
    for prefix in (["goal", "add"], ["add"]):
        with pytest.raises(SystemExit) as exc:
            _apu_like().parse_args([*prefix, "--help"])
        usage = _usage_block(capsys.readouterr().out)
        assert exc.value.code == 0 and "50%]" in usage and "50%%" not in usage, usage


def test_n3_kn_every_registered_row_usage_already_names_its_options(capsys):
    """Nothing is appended to today's rows: each row's usage already names every option its parser has."""
    parser = _apu_like()
    for c in tree.COMMANDS:
        with pytest.raises(SystemExit):
            parser.parse_args([w for w in (c.noun, c.verb) if w] + ["--help"])
        usage = _usage_block(capsys.readouterr().out)
        rows = [line for line in usage.splitlines() if f"apu {c.usage}" in line]
        assert rows and all(line.endswith(f"apu {c.usage}") for line in rows), (c.noun, c.verb, usage)


# Peer REVISE B1: an unknown secret-named option leaves its value to the next
# positional, so the value reached _check_value's invalid-choice message as typed (`apuq --token hunter2`).
POSITIONAL_TAKES_IT = [
    ("--token", "hunter2"),
    ("goal", "--token", "hunter2"),
    ("queue", "--password", "hunter2"),
    ("--accessToken", "hunter2"),            # camelCase name (peer NIT 1)
    ("goal", "--clientSecret", "hunter2"),
    ("queue", "--pass", "hunter2"),
    ("--pwd", "hunter2"),
]


@pytest.mark.parametrize("argv", POSITIONAL_TAKES_IT, ids=range(len(POSITIONAL_TAKES_IT)))
def test_b1_a_secret_option_value_taken_by_a_positional_is_not_echoed(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    assert code == 2 and "hunter2" not in text and "[redacted]" in text, text


@pytest.mark.parametrize("argv", [("--token=hunter2", "queue", "list"), ("queue", "list", "--token", "hunter2")])
def test_b1_kn_the_extras_path_stays_redacted(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    assert code == 2 and "hunter2" not in text and "[redacted]" in text, text


# Peer r2 REVISE B2: a secret-named word right after another one must re-arm the
# hiding, so the value after the last one is never shown. N2: plural names (--tokens) count too.
CHAINED = [
    ("--token", "--token", "hunter2"),
    ("--api-key", "--token", "hunter2"),
    ("queue", "--token", "--password", "hunter2"),
    ("queue", "list", "--token", "--password", "hunter2"),
    ("queue", "--tokens", "hunter2"),
]


@pytest.mark.parametrize("argv", CHAINED, ids=range(len(CHAINED)))
def test_b2_a_value_after_chained_secret_options_is_not_echoed(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    assert code == 2 and "hunter2" not in text and "[redacted]" in text, text


# Peer r2 N3: a hidden word gets no did-you-mean hint, which would
# confirm what the secret resembles. Known-negative: an ordinary typo, with or without a secret `=` option, keeps it.
@pytest.mark.parametrize("argv", [("queue", "--password", "lis"), ("queue", "--password", "zzzzzzz")])
def test_n3r2_a_hidden_word_gets_no_did_you_mean(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    assert code == 2 and "did you mean" not in text and "[redacted]" in text, text


@pytest.mark.parametrize("argv", [("queue", "lis"), ("queue", "--token=x", "lis")])
def test_n3r2_kn_an_ordinary_typo_keeps_its_hint(argv, capsys):
    code, text = _refusal(list(argv), capsys)
    assert code == 2 and "did you mean 'queue list'?" in text, text


@pytest.mark.parametrize("value", ["AIzaSyA12345", "ASIAABCDEFGHIJKLMNOP"])
def test_nit1_google_and_sts_key_shapes_are_not_echoed(value, capsys):
    code, text = _refusal(["queue", "list", value], capsys)
    assert code == 2 and value not in text and "[redacted]" in text, text


def test_nit2_a_typed_value_error_names_no_private_identifier(capsys):
    code, text = _refusal(["goal", "watch", "q", "--lines", "abc"], capsys)
    assert code == 2 and "_lines" not in text and "'abc'" in text, text


def test_kn_valid_values_still_parse():
    args = build_parser().parse_args(["goal", "export", "q", "--format", "csv"])
    assert args.format == "csv"
    args = build_parser().parse_args(["goal", "watch", "q", "--lines", "3"])
    assert args.lines == 3


# ceo CSO NITs at 115c388 (seeds/cso/2026-12-08-apuq-q-t9-nits-115c388-cso.md).

def _typed_choice_parser():
    parser = _Parser(prog="apuq")
    parser.add_argument("--n", type=int, choices=[1, 2])
    return parser


def test_cso_n1_an_invalid_typed_choice_is_refused_not_crashed(capsys):
    with pytest.raises(SystemExit) as exc:
        _typed_choice_parser().parse_args(["--n", "3"])
    text = "".join(capsys.readouterr())
    assert exc.value.code == 2 and "invalid choice: '3'" in text, text


def test_cso_n1_kn_a_valid_typed_choice_parses():
    assert _typed_choice_parser().parse_args(["--n", "2"]).n == 2


def test_cso_n2_an_explicit_argument_that_is_no_literal_is_redacted(capsys):
    with pytest.raises(SystemExit) as exc:
        _Parser(prog="apuq").error("argument -q/--quiet: ignored explicit argument 'x' + 'y'")
    text = "".join(capsys.readouterr())
    assert exc.value.code == 2 and "ignored explicit argument '[redacted]'" in text, text
    assert "'x' + 'y'" not in text, text


def test_cso_n2_kn_a_quoted_explicit_argument_is_still_shown(capsys):
    with pytest.raises(SystemExit):
        _Parser(prog="apuq").error("argument -q/--quiet: ignored explicit argument 'plain'")
    assert "ignored explicit argument 'plain'" in "".join(capsys.readouterr())


@pytest.mark.parametrize("quoted", [
    "'x'" + "+'x'" * 100000,  # deep '+' chain: RecursionError (3.11, 3.13)
    "'x'" + "[0]" * 100000 + "+'x'",  # deep subscripts: RecursionError
    "'x'+" + "-" * 100000 + "'x'",  # deep unary: MemoryError
], ids=["plus-chain", "subscripts", "unary"])
def test_secrev_nit1_an_explicit_argument_literal_eval_cannot_bound_is_redacted(quoted, capsys):
    # secrev r7 NIT1: literal_eval also raises RecursionError/MemoryError; any failure must refuse, never crash.
    with pytest.raises(SystemExit) as exc:
        _Parser(prog="apuq").error("argument -q/--quiet: ignored explicit argument " + quoted)
    text = "".join(capsys.readouterr())
    assert exc.value.code == 2 and "ignored explicit argument '[redacted]'" in text, text
    # The raw run is absent, whole and as a prefix (a capped echo would pass the whole-string check alone).
    assert quoted not in text and quoted[:20] not in text, text[:200]


def test_cso_n3_an_abbreviated_secret_option_is_refused_not_resolved(capsys):
    # Decision: abbreviations stay off (allow_abbrev=False on every apuq parser), so `--tok X` never becomes
    # `--token X`; its X is shown as an unrecognized argument, listed under "Not covered" in out.py.
    parser = _Parser(prog="apuq")
    parser.add_argument("--token")
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--tok", "plainsecret123"])
    assert exc.value.code == 2 and "unrecognized arguments: --tok" in "".join(capsys.readouterr())
