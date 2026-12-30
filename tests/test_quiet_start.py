"""quiet_start() hides a failed start's frames, and hides nothing else (apuq #105 CSO N2, #108 CSO N2).

A start that fails inside the block becomes one constant RuntimeError with no chained frames, so `-l`
cannot render the env_list or env locals of subprocess's own frames. An interrupt, an exit or a pytest
outcome raised inside the block is not a failed start: it must leave as itself (its type, an exit's
code), still with the block's frames dropped, or Ctrl-C and pytest.skip/fail stop working there.
A pytest outcome is the same object, so it keeps its own frames (the test's code that raised it), but
one raised while handling a failed start must drop the failed start it was raised over: its chained
context holds subprocess's own frames, whose env_list `-l` renders (apuq #109 CSO B1).
"""

import subprocess

from _pytest._code import ExceptionInfo
import pytest

from quiet_env import QuietEnv, quiet_start

FIRST, LAST = 'canary-first-quiet-start-fake', 'canary-last-quiet-start-fake'


def _fail_inside(exc):
    env_list = ['AAA_FAKE_CANARY_TOKEN=canary-inside-the-block']  # noqa: F841 (the local -l would render)
    raise exc


def _left(exc):
    try:
        with quiet_start():
            _fail_inside(exc)
    except BaseException as left:  # noqa: B036 (the test reads what left the block)
        return left
    return None


def _frames(exc):
    tb, names = exc.__traceback__, []
    while tb is not None:
        names.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    return names


def _hides_the_block(left):
    return not any(name.startswith('_fail_inside') for name in _frames(left)) and _hides_the_chain(left)


def _hides_the_chain(left):
    return (left.__cause__ or (None if left.__suppress_context__ else left.__context__)) is None


def _fail_inside_handling(exc):
    """Raises `exc` from the except of a real failed start, as a test does with pytest.fail."""
    env = QuietEnv(AAA_FAKE_CANARY_TOKEN=FIRST, zzz_FAKE_CANARY_TOKEN=LAST)
    try:
        subprocess.run(['/nonexistent/apuq-quiet-start-probe'], env=env, check=False)
    except OSError:
        raise exc


def _left_handling(exc, quiet=True):
    try:
        if quiet:
            with quiet_start():
                _fail_inside_handling(exc)
        else:
            _fail_inside_handling(exc)
    except BaseException as left:  # noqa: B036
        return left
    return None


def _renders_a_canary(left):
    """What pytest prints for `left` under -vv -l --tb=long, chain included, shows a canary."""
    text = str(ExceptionInfo.from_exception(left).getrepr(showlocals=True, style='long', chain=True))
    return FIRST in text or LAST in text


def _made(outcome):
    if outcome == 'interrupt':
        return KeyboardInterrupt()
    if outcome == 'exit-code':
        return SystemExit(3)
    try:
        getattr(pytest, outcome)('decided while handling a failed start')
    except BaseException as made:  # noqa: B036
        return made


def test_a_failed_start_becomes_one_constant_error():
    # Control: the behaviour #108 relies on.
    left = _left(OSError(2, 'No such file or directory'))
    assert type(left) is RuntimeError and _hides_the_block(left)


def test_an_interrupt_leaves_as_an_interrupt_without_the_block_frames():
    left = _left(KeyboardInterrupt())
    assert type(left) is KeyboardInterrupt and _hides_the_block(left)


@pytest.mark.parametrize('code', [0, 3, 'stop'])
def test_an_exit_leaves_with_its_code_without_the_block_frames(code):
    left = _left(SystemExit(code))
    assert type(left) is SystemExit and left.code == code and _hides_the_block(left)


@pytest.mark.parametrize('outcome', ['skip', 'fail', 'xfail', 'exit'])
def test_a_pytest_outcome_leaves_as_itself(outcome):
    raiser = getattr(pytest, outcome)
    try:
        raiser('decided inside the block')
    except BaseException as made:  # noqa: B036
        expected = made
    left = _left(expected)
    assert left is expected and _hides_the_chain(left)


@pytest.mark.parametrize('outcome', ['skip', 'fail', 'xfail', 'exit', 'interrupt', 'exit-code'])
def test_what_leaves_while_handling_a_failed_start_drops_that_start(outcome):
    # apuq #109 CSO B1: `with quiet_start(): try: run(missing, env=env) except OSError: pytest.fail()`
    # left with the FileNotFoundError chained, so -l rendered env_list with both canaries.
    made = _made(outcome)
    left = _left_handling(made)
    if outcome in ('interrupt', 'exit-code'):
        assert type(left) is type(made) and _hides_the_block(left) and not _renders_a_canary(left)
    else:
        assert left is made and _hides_the_chain(left) and not _renders_a_canary(left)


def test_known_negative_without_quiet_start_the_handled_start_renders_its_env():
    # The instrument: the same raise outside the block renders the failed start's env_list.
    left = _left_handling(_made('fail'), quiet=False)
    assert left.__context__ is not None and _renders_a_canary(left)
