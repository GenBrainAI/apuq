"""pytest plugin for tools/env_render_sweep.py: logs, and in a forced pass fails, child starts.

Loaded only by the sweep (`-p env_render_sweep_plugin`). Configured by the environment:
APUQ_SWEEP_MODE (census, exec or exit), APUQ_SWEEP_K (the start index an exec pass forces) and
APUQ_SWEEP_LOG (a JSON-lines file, one line per start), APUQ_SWEEP_GUARD (the one node id a pass
deselects, matched exactly, and read when this plugin is imported, before any conftest or test module,
so test code that rewrites it changes nothing: apuq #112 r2 CSO N1(a)) and APUQ_SWEEP_ROOT (the suite's
root, whose frames give each start its identity, `site`).

After collection it logs one `collection` record: every node id that was collected but will not run
(`dropped`), and every one any hook reported through pytest_deselected (`deselected`), so the sweep can
fail a pass that dropped anything other than the exact guard (apuq #112 r2 CSO N1(b)).

Every start goes through subprocess.Popen._execute_child (subprocess.run and check_output, a
`subprocess.run` captured under another name, asyncio and anyio), so this patches that one method on
the class:
- census: runs the start for real and logs it;
- exec: the k-th start of each test node that passes an env runs a program that does not exist, so
  fork/exec fails in the parent with stdlib's `env_list` local built, as a real failed start does;
- exit: every child-pytest start runs a real child that prints its whole env and exits 3.
os.execve and os.posix_spawn[p] with an env, outside subprocess, cannot be forced from the parent and
are logged as `unforceable`. A start inside a quiet_start() block logs each local of the suite's own
code on the stack that renders like a dict and holds an env key (`rendering`). Every start logs its
`site`: the file:line of each frame of the suite's own code on the stack, innermost first, so the
sweep can tell that an exec pass forced the same start the census saw at that index (apuq #111 CSO B1),
or `<no suite frame>` (a start in a worker thread), which the sweep fails; and `where`: the
file::function of each such frame, matched against the static scans.
"""

import json
import os
import re
import subprocess
import sys
import sysconfig
import threading

import pytest

MODE = os.environ.get('APUQ_SWEEP_MODE', 'census')
GUARD = os.environ.get('APUQ_SWEEP_GUARD')
K = int(os.environ.get('APUQ_SWEEP_K', '0') or 0)
LOG = os.environ.get('APUQ_SWEEP_LOG')
ROOT = os.path.realpath(os.environ['APUQ_SWEEP_ROOT']) + os.sep if os.environ.get('APUQ_SWEEP_ROOT') else None
MISSING = '/nonexistent/apuq-env-render-sweep'
NO_FRAME = '<no suite frame>'
PRINT_ENV = ('import os, sys\n'
             "sys.stdout.write(''.join(f'{k}={v}\\n' for k, v in sorted(os.environ.items())))\n"
             'sys.stdout.flush()\n'
             "sys.stderr.write(''.join(f'{k}={v}\\n' for k, v in sorted(os.environ.items())))\n"
             'sys.exit(3)\n')
MODULE_FLAG = '-m'

_state = threading.local()
_current = {'node': '<collect>', 'phase': 'collect'}
_counts = {}
_lock = threading.Lock()


def _log(record):
    if not LOG:
        return
    record.update(node=_current['node'], phase=_current['phase'], mode=MODE, k=K)
    with _lock, open(LOG, 'a') as log:
        log.write(json.dumps(record) + '\n')


def is_child_pytest(argv):
    """`argv` (a list, or a shell string) starts pytest."""
    if isinstance(argv, (str, bytes)):
        argv = os.fsdecode(argv)
        return bool(re.search(MODULE_FLAG + r'\s*py\.?test\b|(^|[\s/\\])py\.?test(\.exe)?\b', argv))
    words = [os.fsdecode(w) if isinstance(w, (str, bytes, os.PathLike)) else '' for w in argv or ()]
    for i, word in enumerate(words):
        after = words[i + 1] if i + 1 < len(words) else ''
        if word == MODULE_FLAG + 'pytest' or (word == MODULE_FLAG and after in ('pytest', 'py.test')):
            return True
        if word == '-c' and 'pytest' in after:
            return True
    return bool(words) and os.path.basename(words[0]) in ('pytest', 'py.test', 'pytest.exe')


try:  # tests/ is on the sweep's PYTHONPATH; a suite without quiet_env has no quiet_start to track
    import quiet_env
except ImportError:  # pragma: no cover - a fake suite of the sweep's own tests may lack it
    quiet_env = None

if quiet_env is not None:
    _quiet_start = quiet_env.quiet_start

    class _TrackedQuietStart:
        """quiet_start() itself, counting how deep the current thread is inside such blocks."""

        def __init__(self, *args, **kwargs):
            self._inner = _quiet_start(*args, **kwargs)

        def __enter__(self):
            _state.quiet = getattr(_state, 'quiet', 0) + 1
            return self._inner.__enter__()

        def __exit__(self, *exc):
            _state.quiet -= 1
            return self._inner.__exit__(*exc)

    quiet_env.quiet_start = _TrackedQuietStart


_EXECUTE_CHILD = subprocess.Popen._execute_child
# The env keys that sort first and last: the sweep puts its canaries there, so a mapping holding one
# is a copy of the env.
_ENV_ENDS = (min(os.environ), max(os.environ)) if os.environ else ()
_LIBRARY = tuple({os.path.realpath(p) + os.sep for name in ('stdlib', 'platstdlib', 'purelib', 'platlib')
                  if (p := sysconfig.get_paths().get(name))} | {os.path.dirname(os.path.realpath(__file__)) + os.sep})


def _rendering_env_locals():
    """`function:local` for each local of the suite's own code on the stack (not the stdlib's, an
    installed package's or this plugin's) that renders like a dict under -l and holds an env end key:
    a frame a pytest outcome raised inside quiet_start() keeps (apuq #109 r2 CSO N1)."""
    found, frame = [], sys._getframe(2)
    while frame is not None:
        path = os.path.realpath(frame.f_code.co_filename)
        if not path.startswith(_LIBRARY) and not path.startswith('<'):
            for name, value in frame.f_locals.items():
                if (isinstance(value, dict) and type(value).__repr__ is dict.__repr__
                        and any(key in value for key in _ENV_ENDS)):
                    found.append(f'{frame.f_code.co_name}:{name}')
        frame = frame.f_back
    return found


def _frames():
    """(file, line, function) of each frame of the suite's own code (a real file under the root, not
    the stdlib's, an installed package's or this plugin's; never a `<frozen ...>` pseudo-file, which
    realpath would put under the cwd: apuq #111 r2 CSO NIT 2) on the stack, innermost first."""
    frames, frame = [], sys._getframe(3)
    while frame is not None:
        name = frame.f_code.co_filename
        path = os.path.realpath(name)
        if ROOT and not name.startswith('<') and path.startswith(ROOT) and not path.startswith(_LIBRARY):
            frames.append((os.path.relpath(path, ROOT).replace(os.sep, '/'), frame.f_lineno, frame.f_code.co_name))
        frame = frame.f_back
    return frames


def _site():
    """The start's identity, `site`: `file:line` of each frame of the suite's own code on the stack,
    innermost first; and `where`: `file::function` of each, which the sweep matches against the
    static scans (apuq #111 r2 CSO NIT 3, NIT 4)."""
    frames = _frames()
    return {'site': ' < '.join(f'{f}:{line}' for f, line, _ in frames) or NO_FRAME,
            'where': sorted({f'{f}::{name}' for f, _, name in frames})}


def _execute_child(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env, startupinfo,
                   creationflags, shell, *rest):
    child = is_child_pytest(args)
    record = {'kind': 'popen', 'child': child, 'env': env is not None, **_site()}
    depth = getattr(_state, 'quiet', 0)
    if depth:
        record['quiet'] = True
        record['rendering'] = _rendering_env_locals()
    if env is not None:
        with _lock:
            _counts[_current['node']] = n = _counts.get(_current['node'], 0) + 1
        record['n'] = n
    forced = None
    if MODE == 'exec' and env is not None and record['n'] == K:
        forced, args, executable, shell = 'exec', [MISSING], None, False
    elif MODE == 'exit' and child:
        forced, args, executable, shell = 'exit', [sys.executable, '-c', PRINT_ENV], None, False
    if forced:
        record['forced'] = forced
    _state.inside = True
    try:
        _log(record)
        return _EXECUTE_CHILD(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env,
                              startupinfo, creationflags, shell, *rest)
    finally:
        _state.inside = False


subprocess.Popen._execute_child = _execute_child


def _unforceable(name, real, env_index):
    def start(*args, **kwargs):
        env = args[env_index] if len(args) > env_index else kwargs.get('env')
        if env is not None and not getattr(_state, 'inside', False):
            _log({'kind': 'unforceable', 'call': name, 'env': True, **_site()})
        return real(*args, **kwargs)
    start.__wrapped__ = real
    return start


for _name, _index in (('execve', 2), ('posix_spawn', 2), ('posix_spawnp', 2)):
    if hasattr(os, _name):
        setattr(os, _name, _unforceable(_name, getattr(os, _name), _index))


def _phase(name):
    @pytest.hookimpl(hookwrapper=True)
    def hook(item):
        _current.update(node=item.nodeid, phase=name)
        yield
    return hook


pytest_runtest_setup = _phase('setup')
pytest_runtest_call = _phase('call')
pytest_runtest_teardown = _phase('teardown')


def pytest_collection_modifyitems(config, items):
    """Deselects the FULL's census-list guard (APUQ_SWEEP_GUARD), by its exact node id: pytest's
    --deselect matches by prefix and would also drop every test named with the guard's name as a
    prefix, a leaky one included (apuq #112 CSO B1)."""
    dropped = [item for item in items if GUARD and item.nodeid == GUARD]
    if dropped:
        items[:] = [item for item in items if item.nodeid != GUARD]
        config.hook.pytest_deselected(items=dropped)


_collected, _deselected = [], []


def pytest_itemcollected(item):
    _collected.append(item.nodeid)


def pytest_deselected(items):
    _deselected.extend(item.nodeid for item in items)


def pytest_collection_finish(session):
    run = {item.nodeid for item in session.items}
    _log({'kind': 'collection', 'collected': len(_collected),
          'dropped': sorted(set(_collected) - run), 'deselected': sorted(set(_deselected))})


def pytest_runtest_logfinish(nodeid, location):
    _current.update(node='<between>', phase='between')
