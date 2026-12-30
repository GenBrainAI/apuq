"""apuq #103 CSO NIT 1: the fail-closed path chose the kept int with isinstance(a, int), which reads a.__class__.

An object can claim to be an int through __class__. It then reached int.__int__(a), which raises TypeError, and
that exception escaped filter(), so the record never reached the log as [unloggable]. The type check must use
the real type (issubclass(type(a), int))."""
import logging
from unittest import mock

from test_access_log_token import BEARER, SEEN


class _PosesAsInt:
    """Claims int through __class__; its str() and __int__ both carry a token."""

    @property
    def __class__(self):  # noqa: D401 - deliberately lies to isinstance
        return int

    def __str__(self) -> str:
        return f"/queues/{BEARER}"

    def __int__(self) -> int:
        raise ValueError(f"/queues/{BEARER}")


def test_fail_closed_does_not_trust_a_faked_class():
    from apuq import cli
    poser = _PosesAsInt()
    claims_int = isinstance(poser, int)
    assert claims_int, "control: the poser must fool isinstance, or this test checks nothing"
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", poser, "1.1", 200), None)
    with mock.patch.object(cli, "_without_token", side_effect=ValueError("boom")):
        try:
            kept = cli.NoTokenInAccessLog().filter(record)
            escaped = False
        except Exception:
            kept, escaped = None, True
    assert not escaped, "an exception escaped filter() on the fail-closed path"
    assert kept is True
    replaced = record.args[2] == "[unloggable]"
    assert replaced, "an object posing as an int was kept on the fail-closed path"
    rendered = record.getMessage()
    leaked = SEEN in rendered
    assert not leaked, "the token reached the rendered record"


class _ClassRaises:
    """Its __class__ raises an exception carrying a token; isinstance(a, int) reads __class__ and lets it out."""

    @property
    def __class__(self):  # noqa: D401 - deliberately raises from isinstance
        raise ValueError(f"/queues/{BEARER}")

    def __str__(self) -> str:
        return f"/queues/{BEARER}"


def test_fail_closed_survives_a_raising_class():
    """#106 CSO N1: the exception from a raising __class__ carries the token, so it must not escape filter()."""
    from apuq import cli
    bomb = _ClassRaises()
    try:
        isinstance(bomb, int)
        raises = False
    except ValueError:
        raises = True
    assert raises, "control: isinstance must raise through __class__, or this test checks nothing"
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", bomb, "1.1", 200), None)
    with mock.patch.object(cli, "_without_token", side_effect=ValueError("boom")):
        try:
            kept = cli.NoTokenInAccessLog().filter(record)
            escaped = False
        except Exception:
            kept, escaped = None, True
    assert not escaped, "an exception escaped filter() on the fail-closed path"
    assert kept is True
    replaced = record.args[2] == "[unloggable]"
    assert replaced, "an object with a raising __class__ was kept on the fail-closed path"
    rendered = record.getMessage()
    leaked = SEEN in rendered
    assert not leaked, "the token reached the rendered record"
