"""Values a failing test must not print: a child's environment and its output.

Assertion rewriting renders every operand, call argument and repr, and `-l` renders every local of
every frame, so a constant assertion message alone does not keep them out of a failure report. Hold
the child env in a `QuietEnv` and its result in a `quiet(...)` result: their reprs show only sizes.
Reduce output to booleans before asserting on it, and start the child inside `quiet_start()`: a
fork or exec failure (or a timeout) otherwise renders stdlib's `env_list` local, every value in it,
under `-l` (apuq #102 r5 CSO N1). tests/test_child_failure_hides_env.py checks all three.
"""

import contextlib
import subprocess

import pytest

# Raised inside a block by the test itself (pytest.skip/fail/xfail/exit): its decision, not a failed start.
OUTCOMES = (pytest.skip.Exception, pytest.fail.Exception, pytest.exit.Exception)


class QuietEnv(dict):
    """A child environment whose repr shows only how many variables it holds."""

    def __repr__(self):
        return f'<environment: {len(self)} variables>'


class QuietResult(subprocess.CompletedProcess):
    """A finished child whose repr shows its exit code and output sizes, not its output."""

    def __repr__(self):
        sizes = ', '.join(f'{name}: {len(value)} chars' for name in ('stdout', 'stderr')
                          if isinstance(value := getattr(self, name), (str, bytes)))
        return f'<child exit {self.returncode}{", " + sizes if sizes else ""}>'


def quiet(result):
    """`result` as a QuietResult."""
    return QuietResult(result.args, result.returncode, result.stdout, result.stderr)


@contextlib.contextmanager
def quiet_start():
    """Starts and runs a child: a failure becomes one constant error with no chained frames, so
    `-l` cannot render the env_list, env or output locals of subprocess's own frames. An interrupt
    or an exit leaves as a fresh one of its kind (an exit keeps its code), also without those
    frames, and a pytest outcome leaves as itself (apuq #105 CSO N2, #108 CSO N2) with its chain
    dropped: a failed start it was raised over, chained as its context, holds the env_list `-l`
    renders (apuq #109 CSO B1). The outcome keeps its own frames, the test's code that raised it."""
    try:
        yield
    except OUTCOMES as outcome:
        raise outcome from None
    except KeyboardInterrupt:
        raise KeyboardInterrupt() from None
    except SystemExit as stop:
        raise SystemExit(stop.code) from None
    except Exception:
        raise RuntimeError('a child process failed to start or to finish') from None
