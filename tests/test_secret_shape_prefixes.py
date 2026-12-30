"""secrev A-T9 NIT-1 (board 679ac7163): a stray word holding a GitLab, npm, Hugging Face, PyPI or Slack app token
prefix is a credential by shape (apuq/cli/out.py SECRET_SHAPE), so a parser error does not echo it even when it is
under the 48-character run rule. KN: the existing prefixes stay hidden and a word that only starts like one is shown."""

from __future__ import annotations

import pytest

from apuq.cli import build_parser
from apuq.cli.out import SECRET_SHAPE


def _refusal(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(argv)
    captured = capsys.readouterr()
    return exc.value.code, captured.out + captured.err


# Fake tokens, assembled so no scanner reads them as real; each is under 48 characters, so only its shape hides it.
NEW = {
    "glpat": "glpat-" + "Xy7Kq2Lm9Np4Rs6Tv8Wz",                       # GitLab PAT: glpat- + 20
    "npm": "npm_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5",           # npm: npm_ + 36
    "hf": "hf_" + "aBcDeFgHiJkLmNoPqRsTuVwXyZ01234567",               # Hugging Face: hf_ + 34
    "pypi": "pypi-" + "AgEIcHlwaS5vcmcCJDA1YjE2",                     # PyPI macaroon head (a full one is 48+)
    "xapp": "xapp-1-" + "A0123BCDEF-1234567890123-" + "ab12cd34",     # Slack app-level token head
}
OLD = {
    "ghp": "ghp_" + "x" * 36,
    "sk": "sk-" + "abcdef0123456789",
    "akia": "AKIA" + "ABCDEFGHIJKL" + "MNOP",
}


@pytest.mark.parametrize("token", list(NEW.values()) + list(OLD.values()), ids=list(NEW) + list(OLD))
def test_a_prefixed_token_in_a_stray_positional_is_not_echoed(token, capsys):
    assert len(token) < 48
    code, text = _refusal(["queue", "list", token], capsys)
    assert code == 2 and "[redacted]" in text, text
    assert token not in text and token[-12:] not in text, "a credential-shaped stray word was echoed"


@pytest.mark.parametrize("word", ["glpatch", "hf", "npm_config_cache", "pypi-index", "xapp-store", "hf_hub"])
def test_kn_a_word_that_only_starts_like_one_is_still_echoed(word, capsys):
    assert not SECRET_SHAPE.search(word), "the new shapes need a token body, not just the prefix"
    code, text = _refusal(["queue", "list", word], capsys)
    assert code == 2 and word in text and "[redacted]" not in text, text
