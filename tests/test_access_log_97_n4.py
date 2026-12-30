"""apuq #97 r4 peer NIT N4: "the except path keeps non-str args; today the only one is the int status code".

A guard, not a red: on the fail-closed path every arg is either a plain int (type exactly int, converted with
int.__int__) or the string "[unloggable]". No other kept type can carry token text into the access log. These
tests pin that set: a change that keeps bytes, a container, a float or an unconverted int subclass fails here.
Known-negative: a mutant of cli.py that also keeps bytes and floats fails test_fail_closed_keeps_only_plain_ints."""
import http
import logging
from unittest import mock

import pytest

from test_access_log_token import BEARER, SEEN

FMT = '%s - "%s %s HTTP/%s" %d'


class _LeakyFloat(float):
    def __repr__(self) -> str:
        return f"/queues/{BEARER}"

    __str__ = __repr__


class _LeakyInt(int):
    """A real int subclass whose rendering carries a token; kept only as its plain int value."""

    def __repr__(self) -> str:
        return f"/queues/{BEARER}"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return f"/queues/{BEARER}"

    def __int__(self) -> int:
        raise ValueError(f"/queues/{BEARER}")


class _LeakyObject:
    def __str__(self) -> str:
        return f"/queues/{BEARER}"

    __repr__ = __str__


CANDIDATES = {
    "bytes": BEARER.encode(),
    "bytearray": bytearray(BEARER.encode()),
    "tuple": ("x", BEARER),
    "list": [BEARER],
    "dict": {"path": BEARER},
    "float": 1.5,
    "float-subclass": _LeakyFloat(1.5),
    "complex": 1j,
    "object": _LeakyObject(),
    "str": f"/queues/{BEARER}",
    "none": None,
}
INTS = {"int": 7, "bool": True, "int-subclass": _LeakyInt(7), "httpstatus": http.HTTPStatus.OK}


def _fail_closed(args: tuple):
    from apuq import cli
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, FMT, args, None)
    with mock.patch.object(cli, "_without_token", side_effect=ValueError("boom")):
        kept = cli.NoTokenInAccessLog().filter(record)
    assert kept is True
    return record


@pytest.mark.parametrize("name", sorted(CANDIDATES))
def test_fail_closed_keeps_only_plain_ints(name):
    record = _fail_closed(("1.2.3.4:5", "GET", CANDIDATES[name], "1.1", 200))
    types = {type(a) for a in record.args if a != "[unloggable]"}
    assert types <= {int}, "the fail-closed path kept an arg that is not a plain int"
    replaced = record.args[2] == "[unloggable]"
    assert replaced, "a non-int arg survived the fail-closed path"
    leaked = SEEN in record.getMessage()
    assert not leaked, "the token reached the rendered record"


@pytest.mark.parametrize("name", sorted(INTS))
def test_fail_closed_keeps_an_int_as_a_plain_int(name):
    value = INTS[name]
    record = _fail_closed(("1.2.3.4:5", "GET", value, "1.1", value))
    plain = type(record.args[2]) is int and type(record.args[4]) is int
    assert plain, "a kept int was not converted to a plain int"
    same = record.args[4] == int.__int__(value)
    assert same, "the kept int changed value"
    leaked = SEEN in record.getMessage()
    assert not leaked, "the token reached the rendered record"
