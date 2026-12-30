"""Static guard: every place apuq signals a process by number is listed here with the guard that makes it safe.

Why. `os.kill(pid, sig)`, `os.killpg(pgid, sig)` and `signal.pidfd_send_signal(fd, sig)` act on whatever number
or descriptor they are given: 0 is the caller's own group, 1 is init, a negative number is a group or
everything, and a pid can name another process by the time it is used. apuq #136's forward shipped
`reap_leaked`, which SIGKILLed any process holding a path under a pass dir, with no check that it was the
sweep's (fresh CSO read of 48646830, B1): a live probe killed an unrelated process. A reviewer reading the
diff saw a pidfd and took it for an ownership check. So every such call is now a reviewed line of SITES
below, naming what it may signal and why it cannot reach another process; a new call, or one more call in
a listed function, fails this test until it is listed and reviewed (ported from bagent
tests/test_kill_targets_are_checked.py, which instead requires bagent.sigtarget.real_target in place;
apuq has no such helper, so its rule is a reviewed list).

The rule. In every Python file of the repository (apuq/, tools/, tests/, scripts/, deploy/ ...):
  * A call of `os.kill`, `os.killpg` or `signal.pidfd_send_signal` (also `import os as x`, `from os import
    kill as k`, a plain name assigned from one of them, and `<module>.os.kill`) is a site. Its key is
    `path::function::call`, the function being the enclosing def chain (`Class.method`, `outer.inner`,
    `<module>`); its count is how many such calls that function holds. SITES must give exactly that count,
    with a guard text.
  * A kill command (a written-out list whose first element is the text `kill`, `pkill` or `killall`, also as
    bytes or with a path, wherever it stands; a tuple so written only where it is the first argument or
    `args=` of run, Popen, call, check_call or check_output) is a site of kind `kill-command`.
  * Refused outright, because the call they lead to cannot be keyed: `os.kill` / `os.killpg` /
    `pidfd_send_signal` (or a name given one) used other than by being called, assigned to a plain name, or
    compared (handed to a function, stored in a container, returned, a default); `getattr(os, 'kill')`,
    `getattr(os, <computed>)(...)`, `getattr(signal, 'pidfd_send_signal')`; `from os import *`; source text
    that `exec` / `eval` runs when the file writes it out and it holds a site or a refused form.
  * `os.kill = ...` / `monkeypatch.setattr(os, 'kill', ...)` / `mock.patch.object(os, 'kill', ...)` replace
    the function and signal nothing: not sites.

What it does not see (review responsibilities): `Popen.kill()`, `.terminate()`, `.send_signal()` (they
signal the Popen's own child); `signal.raise_signal` (the caller) and `signal.pthread_kill` (a thread);
`held = os`, `sys.modules['os']`, `__import__('os')`, `os.__dict__['kill']`, `vars(os)`; a class attribute
`send = os.kill` called as `self.send(...)`; a kill inside shell text or child source handed to another
process (`sh -c 'kill $!'`, `python -c 'os.kill(...)'`, the BROKER text of
tests/test_fix_g085_d4_m5_check_routes.py); `os.system`; ctypes and psutil; a kill program that is not the
first element (`['/usr/bin/env', 'kill', ...]`, `os.spawnlp(mode, 'kill', ...)`) or goes through another
spawner (`asyncio.create_subprocess_exec('kill', ...)`, `os.exec*`). `posix.kill` / `posix.killpg` (and `nt.kill`,
the Windows twin) are seen and keyed as `os.kill` / `os.killpg` (os re-exports them); `sys.modules['posix']`
is not, like `sys.modules['os']`. Over-approximated on purpose: any written-out list
whose first element is `kill`/`pkill`/`killall` is a site even when it is data (`choices=['kill', 'term']`);
list it with its reason or write it as a tuple. Whether a listed
guard is TRUE is the reviewer's: this test checks that each site is listed and that the list is current.
"""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SIGNALS = frozenset({'kill', 'killpg'})
OS_MODULES = frozenset({'os', 'posix', 'nt'})   # os re-exports kill/killpg from posix (nt on Windows): keyed os.kill
PIDFD = 'pidfd_send_signal'
BY_TEXT = frozenset({'kill', 'pkill', 'killall'})
SPAWNERS = frozenset({'run', 'Popen', 'call', 'check_call', 'check_output'})
SKIP_DIRS = frozenset({'.git', '.venv', 'venv', 'node_modules', '__pycache__', 'build', 'dist'})

# path::function::call -> (count, guard). Reviewed by a non-author; a change here is a security-review line.
SITES: dict[str, tuple[int, str]] = {
    'apuq/cli/local.py::signal_worker::os.kill': (1, (
        "only SIGTERM/SIGSTOP/SIGCONT; the pid is the presence record's, refused unless it is an int in "
        '2..2**31-1 (pid_t), not this process nor any ancestor of it, its lock is held with owner (pid, started_at) '
        'and process_start(pid) equals started_at; each refusal names its reason; no group; the check-to-kill '
        'reuse window is the accepted HLD R7')),
    'tools/env_render_sweep.py::_kill_tree::os.killpg': (1, (
        "the pgid is the pid of the pass's own Popen (started with process_group=0), signalled only while its"
        ' returncode is None and the caller holds _LIVE_LOCK, so the group id cannot have been freed and '
        'reused')),
    'tools/env_render_sweep.py::reap_leaked::pidfd_send_signal': (1, (
        'the pidfd is opened before the checks; pid <= 1 and this process are skipped; signalled only if the '
        "holder carries the pass's exact random token or TMPDIR in /proc/<pid>/environ, or the meter saw it "
        "in this pass's own group with the same start time; no pidfd, no kill (#136 fwd CSO B1, N1)")),
    'tests/test_cli_server_teardown.py::_alive::os.kill': (1, (
        'signal 0 only: an existence probe that delivers nothing')),
    'tests/test_cli_start_timeout_reap.py::test_detached_start_timeout_reaps_its_child.record_kill::os.kill': (1, (
        "a recording pass-through installed for the product's own call while the test runs; it signals only "
        "what the product's start-timeout reap signals, which the test asserts")),
    'tests/test_cli_start_timeout_reap.py::test_detached_start_timeout_reaps_its_child.record_killpg::os.killpg': (1, (
        "a recording pass-through installed for the product's own call while the test runs; it signals only "
        "what the product's start-timeout reap signals, which the test asserts")),
    'tests/test_env_render_sweep.py::_kill_session::os.kill': (1, (
        'refuses sid <= 1, this process and its own session; signals only pids > 1 other than itself whose '
        '/proc stat session id equals sid')),
    'tests/test_env_render_sweep.py::test_kill_session_signals_only_that_sessions_pids.record::os.kill': (1, (
        "a recording pass-through around _kill_session's own call, which the test asserts reaches only the "
        "session's members and never the bystander")),
    'tests/test_env_render_sweep.py::test_a_pass_timeout_kills_the_pass_tree_in_its_own_group_not_its_own_session::os.kill': (1, (
        "cleanup: the pid the fake suite's own child wrote to ids.txt under tmp_path, signalled only while "
        '_alive(pid); no pid > 1 check, so it relies on the child having written its own pid')),
    'tests/test_env_render_sweep.py::test_a_failed_pass_stops_the_other_at_once_and_kills_its_tree::os.kill': (1, (
        "cleanup: the pid the fake suite's own child wrote to ids.txt under tmp_path, signalled only while "
        '_alive(pid); no pid > 1 check, so it relies on the child having written its own pid')),
    'tests/test_env_render_sweep.py::test_tree_rss_sums_a_grandchild_and_not_an_unrelated_process::os.kill': (1, (
        "cleanup: only pids whose /proc ppid is the test's own still-unreaped child middle, read just before "
        'the signal')),
    'tests/test_env_render_sweep.py::test_the_meter_keeps_counting_a_daemon_after_it_leaves_the_tree::os.kill': (1, (
        "cleanup: the pid the test's own child wrote for the hog it started, signalled only while "
        '_alive(hog_pid); no pid > 1 check')),
    'tests/test_env_render_sweep.py::test_a_daemon_left_by_a_forced_teardown_stop_is_killed_and_fails_the_sweep::os.kill': (1, (
        "cleanup: pids the fake suite's own daemons wrote to tests/pids.txt under tmp_path, each signalled "
        'only while _alive(p); no pid > 1 check')),
    'tests/test_env_render_sweep.py::test_control_a_teardown_that_stops_its_daemon_without_a_start_leaves_nothing::os.kill': (1, (
        "cleanup: pids the fake suite's own daemons wrote to tests/pids.txt under tmp_path, each signalled "
        'only while _alive(p); no pid > 1 check')),
    'tests/test_env_render_sweep.py::test_a_pass_known_set_holds_only_its_own_groups_processes::os.killpg': (1, (
        "cleanup: the pgid is the pid of the test's own Popen started with process_group=0, signalled before "
        'that Popen is waited, so the group cannot have been reused; OSError ignored')),
}


def tail(node) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ''


def modules(tree) -> set[str]:
    """The names under which the file holds the os (or posix/nt) module."""
    return set(OS_MODULES) | {alias.asname for node in ast.walk(tree) if isinstance(node, ast.Import)
                              for alias in node.names if alias.name in OS_MODULES and alias.asname}


def is_os(node, held) -> bool:
    return isinstance(node, ast.Name) and node.id in held or isinstance(node, ast.Attribute) and node.attr in OS_MODULES


def kind_of(node, held, names) -> str:
    """'os.kill' / 'os.killpg' / 'pidfd_send_signal' for an expression that is one of them, else ''."""
    if isinstance(node, ast.Attribute) and node.attr in SIGNALS and is_os(node.value, held):
        return 'os.' + node.attr
    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id]
    if tail(node) == PIDFD:
        return PIDFD
    return ''


def other_names(tree, held):
    """({name: kind}, sources): the plain names under which the file reaches a signal function, and the value
    nodes that gave them (the `os.kill` on the right of such an assignment is a permitted use)."""
    names, sources = {}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in OS_MODULES:
            names.update((alias.asname or alias.name, 'os.' + alias.name) for alias in node.names if alias.name in SIGNALS)
        if isinstance(node, ast.ImportFrom) and node.module == 'signal':
            names.update((alias.asname or alias.name, PIDFD) for alias in node.names if alias.name == PIDFD)
    while True:
        before = len(names)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    pairs = [(target, node.value)]
                elif (isinstance(target, (ast.Tuple, ast.List)) and isinstance(node.value, (ast.Tuple, ast.List))
                      and len(target.elts) == len(node.value.elts)):
                    pairs = list(zip(target.elts, node.value.elts))
                else:
                    pairs = []
                for name, value in pairs:
                    kind = kind_of(value, held, names)
                    if isinstance(name, ast.Name) and kind:
                        names.setdefault(name.id, kind)
                        sources.add(id(value))
        if len(names) == before:
            return names, sources


def program(node):
    """The base name, in lower case, of a program written as a text or bytes constant; else None."""
    if not (isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))):
        return None
    value = node.value.decode('latin-1') if isinstance(node.value, bytes) else node.value
    return value.rsplit('/', 1)[-1].lower()


def _scopes(tree):
    """{id(node): enclosing def chain} for every node."""
    where = {}

    def visit(node, chain):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                where[id(child)] = '.'.join(chain) or '<module>'
                visit(child, chain + [child.name])
            else:
                where[id(child)] = '.'.join(chain) or '<module>'
                visit(child, chain)
    visit(tree, [])
    return where


def read(source: str):
    """(sites, refused): sites is a list of (function, call, line); refused is a list of lines."""
    tree = ast.parse(source)
    held = modules(tree)
    names, sources = other_names(tree, held)
    scope = _scopes(tree)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    called = {id(node.func) for node in calls}
    compared = {id(side) for node in ast.walk(tree) if isinstance(node, ast.Compare)
                for side in [node.left, *node.comparators]}
    # setattr(os, 'kill'|'killpg', value) (also monkeypatch's): putting a function back signals nothing.
    restored = {id(node.args[2]) for node in calls if tail(node.func) == 'setattr' and len(node.args) == 3
                and is_os(node.args[0], held) and isinstance(node.args[1], ast.Constant) and node.args[1].value in SIGNALS}
    constants = {node.targets[0].id: node.value.value for node in tree.body
                 if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                 and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)}
    spawned = {id(item) for node in calls if tail(node.func) in SPAWNERS
               for item in node.args[:1] + [keyword.value for keyword in node.keywords if keyword.arg == 'args']}
    sites, refused = [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in OS_MODULES and any(alias.name == '*' for alias in node.names):
            refused.append(node.lineno)
        loaded = isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load)
        if loaded and id(node) not in called | sources | compared | restored and kind_of(node, held, names):
            refused.append(node.lineno)   # handed on where the guard cannot follow
        if (isinstance(node, ast.List) or isinstance(node, ast.Tuple) and id(node) in spawned) and node.elts \
                and program(node.elts[0]) in BY_TEXT:
            sites.append((scope[id(node)], 'kill-command', node.lineno))
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        kind = kind_of(function, held, names)
        if kind:
            sites.append((scope[id(node)], kind, node.lineno))
        if isinstance(function, ast.Name) and function.id == 'getattr' and len(node.args) >= 2:
            owner, name = node.args[0], node.args[1]
            if isinstance(name, ast.Constant) and (name.value in SIGNALS and is_os(owner, held) or name.value == PIDFD):
                refused.append(node.lineno)
        if isinstance(function, ast.Call) and isinstance(function.func, ast.Name) and function.func.id == 'getattr' \
                and len(function.args) >= 2 and is_os(function.args[0], held) and not isinstance(function.args[1], ast.Constant):
            refused.append(node.lineno)   # getattr(os, <computed>)(...)
        if isinstance(function, ast.Name) and function.id in ('exec', 'eval') and node.args:
            text = node.args[0]
            if isinstance(text, ast.Call) and tail(text.func) == 'compile' and text.args:
                text = text.args[0]
            text = text.value if isinstance(text, ast.Constant) and isinstance(text.value, str) else \
                constants.get(text.id) if isinstance(text, ast.Name) else None
            if text is not None:
                try:
                    inner_sites, inner_refused = read(text)
                except SyntaxError:
                    inner_sites, inner_refused = [], [1] if 'kill' in text else []
                if inner_sites or inner_refused:
                    refused.append(node.lineno)
    return sites, sorted(set(refused))


def files(root: Path):
    for path in sorted(root.rglob('*.py')):
        if not SKIP_DIRS & set(path.relative_to(root).parts):
            yield path


def scan(root: Path = ROOT, override: dict[str, str] | None = None):
    """(Counter of 'path::function::call', [(path, line) refused]). `override` maps a relative path to source
    text read instead of the file (the known-negatives plant a call into a real file this way)."""
    found, refused = Counter(), []
    for path in files(root):
        rel = path.relative_to(root).as_posix()
        source = (override or {}).get(rel)
        sites, bad = read(path.read_text() if source is None else source)
        found.update(f'{rel}::{function}::{kind}' for function, kind, _ in sites)
        refused.extend((rel, line) for line in bad)
    return found, refused


def differences(found: Counter, listed: dict[str, tuple[int, str]]):
    """Keys whose count in the code differs from the list: unlisted, stale or miscounted."""
    keys = set(found) | set(listed)
    return sorted(f'{key}: code {found.get(key, 0)}, listed {listed.get(key, (0, ""))[0]}'
                  for key in keys if found.get(key, 0) != listed.get(key, (0, ''))[0])


SWEEP = 'tools/env_render_sweep.py'
PLANT = '\n\ndef _planted_unguarded(pid):\n    os.kill(pid, 9)\n'

FLAGGED = [   # each must give a site or a refusal
    "os.kill(pid, 9)\n",
    "def f():\n    os.killpg(pgid, 9)\n",
    "import signal\ndef f():\n    signal.pidfd_send_signal(fd, 9)\n",
    "from os import kill\ndef f():\n    kill(pid, 9)\n",
    "from os import killpg as stop\ndef f():\n    stop(pgid, 9)\n",
    "import os as system\ndef f():\n    system.kill(pid, 9)\n",
    "def f():\n    real_kill, real_killpg = os.kill, os.killpg\n    real_killpg(pgid, 9)\n",
    "def f():\n    first = os.kill\n    second = first\n    second(pid, 9)\n",
    "def f():\n    keeper.os.kill(pid, 9)\n",
    "from signal import pidfd_send_signal as send\ndef f():\n    send(fd, 9)\n",
    "def f():\n    forward(os.kill, pid)\n",
    "def f():\n    senders = [os.kill, os.killpg]\n",
    "def f(send=os.kill):\n    pass\n",
    "def f():\n    k = os.kill\n    return k\n",
    "def f():\n    getattr(os, 'kill')(pid, 9)\n",
    "def f():\n    getattr(os, name)(pid, 9)\n",
    "def f():\n    getattr(signal, 'pidfd_send_signal')(fd, 9)\n",
    "def f():\n    (os.kill if flag else os.killpg)(pid, 9)\n",
    "from os import *\n",
    "def f():\n    subprocess.run(['kill', '-9', str(pid)])\n",
    "def f():\n    subprocess.run(('/bin/kill', '-9', str(pid)))\n",
    "def f():\n    subprocess.run([b'pkill', b'-f', b'apuq'])\n",
    "def f():\n    exec('os.kill(1, 9)')\n",
    "SOURCE = 'import os\\nos.kill(pid, 9)\\n'\ndef f():\n    exec(compile(SOURCE, 'x', 'exec'))\n",
    # posix is the module os re-exports kill/killpg from: the same functions under another module name
    "import posix\ndef f():\n    posix.kill(pid, 9)\n",
    "from posix import killpg\ndef f():\n    killpg(pgid, 9)\n",
    "import posix as p\ndef f():\n    p.kill(pid, 9)\n",
    "def f():\n    getattr(posix, 'kill')(pid, 9)\n",
    "from posix import *\n",
    # nt is posix's twin on Windows (os.kill is nt.kill there)
    "import nt\ndef f():\n    nt.kill(pid, 9)\n",
    "from nt import kill as k\ndef f():\n    k(pid, 9)\n",
]
NEITHER = [   # no site, no refusal
    "def f():\n    worker.kill()\n    worker.terminate()\n    worker.send_signal(signal.SIGTERM)\n",
    "def f(monkeypatch):\n    monkeypatch.setattr(os, 'kill', recorder)\n",
    "def f():\n    with mock.patch.object(os, 'killpg', recorder):\n        main()\n",
    "os.kill = lambda *args: signals.append(args)\n",
    "def f():\n    same = os.kill is real_kill\n",
    "def f():\n    sent.append(('kill', pid))\n    getattr(os, 'getpid')()\n    hasattr(os, 'killpg')\n",
    "def f():\n    signal.raise_signal(signal.SIGTERM)\n",
    "def f(monkeypatch):\n    real_kill = os.kill\n    monkeypatch.setattr(os, 'kill', real_kill)\n",
    "def f():\n    exec('value = 1')\n",
]


class KillSitesAreListed(unittest.TestCase):
    def test_every_signal_site_is_listed_with_its_guard(self):
        found, refused = scan()
        self.assertEqual(refused, [], 'a signal function handed on, fetched by getattr, star-imported or run as '
                                      'text: the guard cannot key it (file and line only)')
        self.assertEqual(differences(found, SITES), [], 'a signal site not listed in SITES with its guard, or a '
                                                        'listed one that changed: review it and update SITES')

    def test_every_listed_site_names_its_guard(self):
        for key, (count, guard) in SITES.items():
            with self.subTest(site=key):
                self.assertGreater(count, 0)
                self.assertGreaterEqual(len(guard.split()), 6, 'a guard must say what it checks')

    def test_known_negative_an_unguarded_kill_planted_in_the_sweep_fails(self):
        source = (ROOT / SWEEP).read_text()
        found, _ = scan(override={SWEEP: source + PLANT})
        self.assertIn(f'{SWEEP}::_planted_unguarded::os.kill: code 1, listed 0', differences(found, SITES))
        for twin in ('posix', 'nt'):
            found, _ = scan(override={SWEEP: source + PLANT.replace('os.kill', f'{twin}.kill')})
            self.assertIn(f'{SWEEP}::_planted_unguarded::os.kill: code 1, listed 0', differences(found, SITES))
        # one more call in a listed function is caught too: the count is per function
        planted = source.replace('def reap_leaked(', 'def _x():\n    pass\n\n\ndef reap_leaked(', 1) \
            .replace('                signal.pidfd_send_signal(handle, signal.SIGKILL)\n',
                     '                signal.pidfd_send_signal(handle, signal.SIGKILL)\n'
                     '                os.kill(pid, signal.SIGKILL)\n', 1)
        self.assertNotEqual(planted, source, 'the plant did not apply: the test proves nothing')
        found, _ = scan(override={SWEEP: planted})
        self.assertIn(f'{SWEEP}::reap_leaked::os.kill: code 1, listed 0', differences(found, SITES))

    def test_the_sweeps_sites_are_covered(self):
        found, _ = scan()
        sweep = {key for key in found if key.startswith(SWEEP + '::')}
        self.assertTrue(sweep, 'the scan found no signal site in the sweep: the test proves nothing')
        self.assertTrue(sweep <= set(SITES), sorted(sweep - set(SITES)))

    def test_known_negatives_are_flagged(self):
        for index, source in enumerate(FLAGGED):
            with self.subTest(case=index):
                sites, refused = read(source)
                self.assertTrue(sites or refused, 'a signal form escaped the guard')

    def test_unrelated_forms_are_neither(self):
        for index, source in enumerate(NEITHER):
            with self.subTest(case=index):
                self.assertEqual(read(source), ([], []), 'a form that signals nothing by number was flagged')


if __name__ == '__main__':
    unittest.main()
