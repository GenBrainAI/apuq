"""Known-negatives for tools/env_render_sweep.py, run on small fake suites, never on this one.

The sweep itself runs the whole suite (census, an exec pass per start index, the exit pass), so it
cannot run inside the suite; these tests show it names every class it claims to on suites built to
leak one way each, and passes a clean one (apuq #110 CSO NIT 1, NIT 2; #109 r2 CSO N1).
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('env_render_sweep', ROOT / 'tools' / 'env_render_sweep.py')
sweep_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sweep_tool)

HEAD = 'import os, subprocess, sys\nimport pytest\nfrom quiet_env import QuietEnv, quiet, quiet_start\n'
OK = "[sys.executable, '-c', 'pass']"

# Each fake test file, and what it does under the sweep.
FAKES = {
    # A raw env as a local, the start outside quiet_start(): exec k=1 renders it.
    'test_leaky.py': HEAD + f'''
def test_leaky_run():
    env = dict(os.environ)
    subprocess.run({OK}, env=env, check=True)
''',
    # Start 1 is quiet; start 2 holds a raw env: only exec k=2 renders it (#110 CSO NIT 2).
    'test_second.py': HEAD + f'''
def test_second_start_leaks():
    env = QuietEnv(os.environ)
    with quiet_start():
        subprocess.run({OK}, env=env, check=True)
    raw = dict(os.environ)
    subprocess.run({OK}, env=raw, check=True)
''',
    # Quiet env, quiet start, quiet result: nothing in any pass.
    'test_clean.py': HEAD + f'''
def test_clean():
    env = QuietEnv(os.environ)
    with quiet_start():
        result = quiet(subprocess.run({OK}, env=env, capture_output=True, text=True))
    assert result.returncode == 0, 'the child failed'
''',
    # Reaches its forced start and swallows the failure: recorded, not failed.
    'test_swallow.py': HEAD + f'''
def test_swallow():
    try:
        subprocess.run({OK}, env=QuietEnv(os.environ))
    except OSError:
        pass
''',
    # A child pytest whose raw result is asserted on: the exit pass renders the child's output.
    'test_child.py': HEAD + '''
MODULE_FLAG = '-m'


def test_child():
    with quiet_start():
        result = subprocess.run([sys.executable, MODULE_FLAG, 'pytest', '--version'],
                                env=QuietEnv(os.environ), capture_output=True, text=True)
    assert result.returncode == 0
''',
    # #109 r2 CSO N1: a helper inside a quiet_start() block holds a plain-dict env and raises
    # pytest.fail over the failed start; the census names it unquiet and exec k=1 shows it.
    'test_unquiet.py': HEAD + f'''
def _helper():
    env = dict(os.environ)
    try:
        subprocess.run({OK}, env=env, check=True)
    except OSError:
        pytest.fail('could not start the child')


def test_unquiet():
    with quiet_start():
        _helper()
''',
    # An env-passing start the parent cannot force.
    'test_spawn.py': HEAD + '''
def test_spawn():
    pid = os.posix_spawn('/usr/bin/true', ['true'], {'A': '1'})
    assert os.waitpid(pid, 0)[1] == 0
''',
}


def _suite(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / 'suite'
    (root / 'tests').mkdir(parents=True)
    (root / 'pytest.ini').write_text('[pytest]\n')
    shutil.copyfile(ROOT / 'tests' / 'quiet_env.py', root / 'tests' / 'quiet_env.py')
    for name, body in files.items():
        (root / 'tests' / name).write_text(body)
    return root


def _found(report):
    return {name: items for name, items in report['found'].items() if items}


def test_known_negative_the_sweep_names_each_leak_by_its_pass_and_passes_the_clean_tests(tmp_path):
    report = sweep_tool.sweep(_suite(tmp_path, FAKES), work=tmp_path / 'work')
    assert _found(report) == {
        'shown': ['exec k=1: tests.test_leaky::test_leaky_run', 'exec k=1: tests.test_unquiet::test_unquiet',
                  'exec k=2: tests.test_second::test_second_start_leaks', 'exit: tests.test_child::test_child'],
        'unquiet': ['tests/test_unquiet.py::test_unquiet (_helper:env)'],
        'unforceable': ['tests/test_spawn.py::test_spawn (posix_spawn)'],
    }, sweep_tool.render(report)
    assert report['swallowed'] == ['exec k=1: tests/test_swallow.py::test_swallow'], report['swallowed']
    assert report['census']['max_k'] == 2 and [p['pass'] for p in report['passes']] == [
        'census', 'exec k=1', 'exec k=2', 'exit'], report['passes']


def test_known_negative_a_clean_suite_passes(tmp_path):
    report = sweep_tool.sweep(_suite(tmp_path, {'test_clean.py': FAKES['test_clean.py']}), work=tmp_path / 'w')
    assert report['ok'], sweep_tool.render(report)


def test_known_negative_an_empty_census_fails(tmp_path):
    # A suite with no start (or a plugin that logs nothing) measured nothing: that is no pass.
    report = sweep_tool.sweep(_suite(tmp_path, {'test_none.py': 'def test_none():\n    pass\n'}),
                              work=tmp_path / 'w')
    assert _found(report) == {'empty': [
        'the census saw no start that passes an env: the plugin measured nothing']}, sweep_tool.render(report)


def test_known_negative_a_failing_census_fails(tmp_path):
    report = sweep_tool.sweep(_suite(tmp_path, {**{'test_clean.py': FAKES['test_clean.py']},
                                                'test_red.py': 'def test_red():\n    assert False\n'}),
                              work=tmp_path / 'w')
    assert 'tests.test_red::test_red' in report['found']['census-failed'], sweep_tool.render(report)
    assert not report['ok']


# A census case whose child exits 7 with a reason on stderr (apuq #158 FULL 158r6: the sweep showed only the
# exit code, so the child's reason was lost). The child also prints a token-shaped run, the sweep's canaries
# (it inherits the env) and 6 KiB of filler, so the report must be redacted, canary-free and capped.
RED7 = HEAD + '''
TOKEN = 'T' * 60


def test_red7():
    child = ("import os, sys; sys.stderr.write('x' * 6144 + chr(10)"
             " + 'env: ' + repr(dict(os.environ)) + chr(10)"
             " + 'error: the server did not start' + chr(10) + 'because: nothing answers ' + %r + chr(10));"
             " sys.exit(7)") % TOKEN
    started = subprocess.run([sys.executable, '-c', child], capture_output=True, text=True)
    assert started.returncode == 0, 'server start --detach did not exit 0'
'''


def test_known_negative_a_failing_census_child_shows_its_redacted_stderr_capped(tmp_path):
    files = {'test_clean.py': FAKES['test_clean.py'], 'test_red7.py': RED7}
    report = sweep_tool.sweep(_suite(tmp_path, files), work=tmp_path / 'w')
    text = sweep_tool.render(report)
    assert 'tests.test_red7::test_red7' in report['found']['census-failed'], text
    shown = report.get('census_reports', {}).get('tests.test_red7::test_red7')
    assert shown is not None, f'the failing census case has no report in the sweep log: {text}'
    assert 'because: nothing answers [redacted]' in shown and 'assert 7 == 0' in shown, shown
    assert 'T' * 48 not in shown and 'canary-' not in shown, 'the report is not redacted'
    assert len(shown.encode()) <= sweep_tool.CENSUS_REPORT_CAP == 2048, len(shown.encode())
    assert 'because: nothing answers [redacted]' in text and 'T' * 48 not in text and 'canary-' not in text, text
    assert text.splitlines()[-1].startswith('env-render sweep: FAIL'), 'the summary is not the last line'


def test_control_a_passing_census_has_no_census_report(tmp_path):
    report = sweep_tool.sweep(_suite(tmp_path, {'test_clean.py': FAKES['test_clean.py']}), work=tmp_path / 'w')
    assert report['ok'] and report['census_reports'] == {}, sweep_tool.render(report)


def test_known_negative_a_start_moved_off_its_index_is_unreached(tmp_path):
    # A node whose k-th start depends on state the census had (here: a file the census wrote) does
    # not reach it in its pass; that pass measured nothing for it, which is named.
    flaky = HEAD + f'''
import pathlib
MARK = pathlib.Path(__file__).with_name('ran-once')


def test_once():
    if MARK.exists():
        return
    MARK.write_text('x')
    with quiet_start():
        subprocess.run({OK}, env=QuietEnv(os.environ), check=True)
'''
    report = sweep_tool.sweep(_suite(tmp_path, {'test_once.py': flaky}), work=tmp_path / 'w')
    assert _found(report) == {'unreached': ['exec k=1: tests/test_once.py::test_once']}, sweep_tool.render(report)



def test_known_negative_a_start_a_session_fixture_shifts_off_its_index_is_unreached(tmp_path):
    # apuq #111 CSO B1: a session fixture that tolerates a failed start runs under test_a in the
    # census but under test_b in exec pass k=2 (test_a.py is not run there), so that pass forces
    # test_b's quiet first start as its "2nd" and never its raw one. A pass that forces a start
    # other than the census k-th one (by identity: the suite's own file:line frames) measured
    # nothing for it, which is named.
    conftest = HEAD + f"""
@pytest.fixture(scope='session')
def shared():
    try:
        with quiet_start():
            subprocess.run({OK}, env=QuietEnv(os.environ), check=True)
    except Exception:
        pass
"""
    test_b = HEAD + f"""
def test_b(shared):
    with quiet_start():
        subprocess.run({OK}, env=QuietEnv(os.environ), check=True)
    raw = dict(os.environ)
    subprocess.run({OK}, env=raw, check=True)
"""
    files = {'conftest.py': conftest, 'test_a.py': HEAD + 'def test_a(shared):\n    pass\n', 'test_b.py': test_b}
    report = sweep_tool.sweep(_suite(tmp_path, files), work=tmp_path / 'w')
    unreached = report['found']['unreached']
    assert [u.split(' (')[0] for u in unreached] == ['exec k=2: tests/test_b.py::test_b'], sweep_tool.render(report)
    assert 'test_b.py:7' in unreached[0] and 'test_b.py:9' in unreached[0], unreached
    # The fixture's start, in conftest.py, ran under test_a: its function counts as executed.
    assert _found(report) == {'unreached': unreached}, sweep_tool.render(report)
    # Control: without the fixture nothing shifts, and exec k=2 forces and shows the raw start.
    report = sweep_tool.sweep(_suite(tmp_path / 'control', {'test_b.py': test_b.replace('(shared)', '()')}),
                              work=tmp_path / 'w2')
    assert _found(report) == {'shown': ['exec k=2: tests.test_b::test_b']}, sweep_tool.render(report)


SKIPS = {
    'skipif': "pytestmark = pytest.mark.skipif(True, reason='not here')\n",
    'importorskip': "pytest.importorskip('apuq_no_such_module_for_the_sweep')\n",
    'skip': "pytest.skip('not here', allow_module_level=True)\n",
}


@pytest.mark.parametrize('how', sorted(SKIPS))
def test_known_negative_a_skipped_file_with_an_env_start_fails_unless_given_a_reason(tmp_path, how):
    # apuq #111 CSO N1: a skipped file's starts never reach the census, so no pass forces them. A file
    # the static scan finds a start in but the census never ran fails as not-executed, unless it is
    # listed with a reason (NOT_EXECUTED_OK).
    skipped = HEAD + SKIPS[how] + FAKES['test_leaky.py'][len(HEAD):]
    root = _suite(tmp_path, {'test_clean.py': FAKES['test_clean.py'], 'test_skipped.py': skipped})
    report = sweep_tool.sweep(root, work=tmp_path / 'w')
    assert _found(report) == {'not-executed': ['tests/test_skipped.py::test_leaky_run']}, sweep_tool.render(report)
    report = sweep_tool.sweep(root, work=tmp_path / 'w2',
                              not_executed_ok={'tests/test_skipped.py::test_leaky_run': 'a known-negative of this test'})
    assert report['ok'], sweep_tool.render(report)


def test_the_census_file_list_is_the_static_scan():
    # apuq #111 CSO B2: the sweep costs more than a FULL, so the FULL carries this cheap guard: a new
    # (or removed) function with an env-passing or child-pytest start fails here until the sweep is
    # rerun (path::function grained: apuq #111 r2 CSO NIT 3).
    added, removed = sweep_tool.census_list_drift(ROOT)
    assert not added and not removed, (
        f'functions with env starts not in {sweep_tool.CENSUS_LIST.relative_to(ROOT)}: {added}; listed but '
        f'without one: {removed}. Rerun python3 tools/env_render_sweep.py --update-list, which writes '
        'the list only when the sweep passes')


def test_known_negative_a_new_file_with_an_env_start_fails_the_census_file_list(tmp_path):
    root = _suite(tmp_path, {'test_clean.py': FAKES['test_clean.py']})
    sweep_tool.write_census_list(root)
    assert sweep_tool.census_list_drift(root) == ([], [])
    (root / 'tests' / 'test_new.py').write_text(FAKES['test_leaky.py'])
    assert sweep_tool.census_list_drift(root) == (['tests/test_new.py::test_leaky_run'], [])
    (root / 'tests' / 'test_new.py').unlink()
    (root / 'tests' / 'test_clean.py').unlink()
    assert sweep_tool.census_list_drift(root) == ([], ['tests/test_clean.py::test_clean'])
    (root / sweep_tool.CENSUS_LIST.relative_to(sweep_tool.ROOT)).unlink()
    with pytest.raises(OSError):
        sweep_tool.census_list_drift(root)

@pytest.mark.skipif(os.environ.get('APUQ_ENV_SWEEP') != '1' or bool(os.environ.get('APUQ_SWEEP_MODE')),
                    reason='opt-in (APUQ_ENV_SWEEP=1): the sweep runs the suite more than once, so a FULL '
                           'does not carry it by default; never inside a pass of the sweep itself')
def test_the_whole_suite_renders_no_env():
    # The pytest entry point of the gate (the same check as `python3 tools/env_render_sweep.py`).
    # Its passes drop PYTEST_PLUGINS: this run already holds a pod test slot, so a child that asked
    # for one would wait on its own parent. The report names nodes only; it holds no canary.
    report = sweep_tool.sweep(ROOT)
    assert report['ok'], sweep_tool.render(report)


def test_known_negative_an_env_start_with_no_suite_frame_fails_as_unidentified(tmp_path):
    # apuq #111 r2 CSO NIT 1: a start in a worker thread has no frame of the suite's own code on its
    # stack, so every such start has the same identity and an exec pass that forces a shifted one
    # reads as reached. The sweep fails closed on it, as on an unattributed start.
    threaded = HEAD + f'''
from concurrent.futures import ThreadPoolExecutor


def test_threaded():
    with ThreadPoolExecutor(1) as pool, quiet_start():
        pool.submit(subprocess.run, {OK}, env=QuietEnv(os.environ), check=True).result()
'''
    report = sweep_tool.sweep(_suite(tmp_path, {'test_clean.py': FAKES['test_clean.py'],
                                                'test_threaded.py': threaded}), work=tmp_path / 'w')
    # The worker's stack holds no frame of test_threaded either, so its scanned start is not seen run.
    assert _found(report) == {'unidentified': ['tests/test_threaded.py::test_threaded'],
                              'not-executed': ['tests/test_threaded.py::test_threaded']}, sweep_tool.render(report)


def test_a_start_identity_holds_only_real_files_of_the_suite(tmp_path):
    # apuq #111 r2 CSO NIT 2: `<frozen runpy>` resolves under the pass's cwd (the root), so every
    # site ended in two runpy frames and a main-thread start with no suite frame never read as
    # `<no suite frame>`. An identity names only files of the suite.
    root = _suite(tmp_path, {'test_clean.py': FAKES['test_clean.py']})
    result = sweep_tool.run_pass(root, ['tests'], 'census', 0, ('canary-a', 'canary-b'), tmp_path / 'w')
    sites = [r['site'] for r in result['records'] if r['kind'] == 'popen']
    assert sites == ['tests/test_clean.py:8'], sites


def test_known_negative_a_new_function_with_an_env_start_in_a_listed_file_fails_the_census_list(tmp_path):
    # apuq #111 r2 CSO NIT 3: the list is `path::function` grained, so a start added to a file the
    # list already names fails the FULL too, not only the sweep.
    root = _suite(tmp_path, {'test_clean.py': FAKES['test_clean.py']})
    sweep_tool.write_census_list(root)
    assert sweep_tool.census_list_drift(root) == ([], [])
    leak = FAKES['test_leaky.py'][len(HEAD):].replace('test_leaky_run', 'test_added')
    with open(root / 'tests' / 'test_clean.py', 'a') as f:
        f.write('\n' + leak)
    assert sweep_tool.census_list_drift(root) == (['tests/test_clean.py::test_added'], [])


def test_known_negative_a_skipped_test_beside_a_running_start_fails_as_not_executed(tmp_path):
    # apuq #111 r2 CSO NIT 4: not-executed is `path::function` grained, so a skipped leaky test in a
    # file whose other test runs a start is named.
    body = FAKES['test_clean.py'] + "\n\n@pytest.mark.skip(reason='not here')" + FAKES['test_leaky.py'][len(HEAD):]
    report = sweep_tool.sweep(_suite(tmp_path, {'test_mixed.py': body}), work=tmp_path / 'w')
    assert _found(report) == {'not-executed': ['tests/test_mixed.py::test_leaky_run']}, sweep_tool.render(report)


def test_known_negative_a_path_limited_sweep_judges_only_its_paths_and_cannot_update_the_list(tmp_path, capsys):
    # apuq #111 r2 CSO NIT 5: a sweep of some paths judges not-executed only within them, so the
    # single-file sweeps a review runs can pass; and --update-list refuses unless it sweeps the whole
    # suite, so a partial sweep cannot refresh the list.
    root = _suite(tmp_path, {'test_clean.py': FAKES['test_clean.py'], 'test_leaky.py': FAKES['test_leaky.py']})
    report = sweep_tool.sweep(root, ['tests/test_clean.py'], work=tmp_path / 'w')
    assert report['ok'], sweep_tool.render(report)
    listed = root / sweep_tool.CENSUS_LIST.relative_to(sweep_tool.ROOT)
    assert sweep_tool.main(['--root', str(root), '--update-list', 'tests/test_clean.py']) == 2
    assert not listed.exists()
    assert 'whole suite' in capsys.readouterr().err


def test_known_negative_a_stale_census_list_does_not_fail_the_sweeps_own_census(tmp_path):
    # The census pass runs the FULL, which holds the census-list guard; with a stale list that guard
    # failed the census, so `--update-list` could never refresh a stale list. The sweep's passes
    # deselect the guard: the sweep itself is the check the guard stands in for.
    guard = 'def test_the_census_file_list_is_the_static_scan():\n    assert False, "stale list"\n'
    report = sweep_tool.sweep(_suite(tmp_path, {'test_clean.py': FAKES['test_clean.py'],
                                                'test_env_render_sweep.py': guard}), work=tmp_path / 'w')
    assert report['ok'], sweep_tool.render(report)


def test_the_sweeps_last_stdout_line_is_its_summary(tmp_path, capsys):
    # The merged-FULL gate reads the sweep's LAST stdout line: it must be the verdict with the census
    # counts, not a `swallowed` note or the `wrote` line of --update-list (ceo, apuq #111 merged FULL).
    root = _suite(tmp_path, {'test_clean.py': FAKES['test_clean.py'], 'test_swallow.py': FAKES['test_swallow.py']})
    assert sweep_tool.main(['--root', str(root), '--update-list']) == 0
    out = capsys.readouterr().out.splitlines()
    assert any(line.startswith('swallowed') for line in out) and any(line.startswith('wrote') for line in out), out
    assert out[-1].startswith('env-render sweep: PASS; census: {'), out
    assert sweep_tool.render(sweep_tool.sweep(root, work=tmp_path / 'w')).splitlines()[-1].startswith(
        'env-render sweep: PASS; census: {')


@pytest.mark.parametrize('name', ['test_the_census_file_list_is_the_static_scan_extra',
                                  'test_the_census_file_list_is_the_static_scan2'])
def test_known_negative_a_leaky_test_named_with_the_guards_prefix_is_still_swept(tmp_path, name):
    # apuq #112 CSO B1: pytest's --deselect matches node ids by PREFIX, so deselecting the guard also
    # kept every test whose name starts with the guard's (`..._extra`, `...2`, a parametrized guard)
    # out of every pass, and a leaky one passed the sweep. Only the exact guard node is deselected.
    guard = 'def test_the_census_file_list_is_the_static_scan():\n    assert False, "stale list"\n'
    leaky = FAKES['test_leaky.py'][len(HEAD):].replace('def test_leaky_run():', f'def {name}():')
    report = sweep_tool.sweep(_suite(tmp_path, {'test_env_render_sweep.py': HEAD + guard + leaky}),
                              work=tmp_path / 'w')
    assert not report['ok'], sweep_tool.render(report)
    # shown, not merely named: a deselected test is still listed by the static scan as not-executed.
    assert any(s.endswith(f'::{name}') for s in report['found']['shown']), sweep_tool.render(report)


def test_known_negative_a_parametrized_test_named_like_the_guard_is_still_swept(tmp_path):
    # The same prefix match keeps `guard[param]` out: a parametrized leaky test with the guard's own
    # name is not the guard node, so it runs and is shown.
    body = (HEAD + "\n\n@pytest.mark.parametrize('x', [1])\n"
            "def test_the_census_file_list_is_the_static_scan(x):\n"
            f"    env = dict(os.environ)\n    subprocess.run({OK}, env=env, check=True)\n")
    report = sweep_tool.sweep(_suite(tmp_path, {'test_env_render_sweep.py': body}), work=tmp_path / 'w')
    assert not report['ok'], sweep_tool.render(report)
    assert any(s.endswith('::test_the_census_file_list_is_the_static_scan[1]') for s in report['found']['shown']), \
        sweep_tool.render(report)


# apuq #112 r2 CSO N1 (2026-11-30): a pass could drop a leaky node without the sweep noticing, two
# ways: test code that rewrites APUQ_SWEEP_GUARD before the plugin's collection hook reads it, and a
# conftest that deselects (or silently removes) a node. The leak below is in a helper that a quiet
# test also runs, so the static scan sees its start executed and only the dropped node leaks.
_DROPPABLE = HEAD + f'''
def _start(env):
    subprocess.run({OK}, env=env, check=True)


def test_quiet_user():
    with quiet_start():
        try:
            _start(QuietEnv(os.environ))
        except OSError:
            pytest.fail('could not start the child')


def test_dropped_leak():
    env = dict(os.environ)
    _start(env)
'''
_DROPPED = 'tests/test_a.py::test_dropped_leak'


def test_known_negative_a_guard_override_in_test_code_does_not_drop_a_node(tmp_path):
    # Test code sets the guard to a leaky node at import, after the plugin loaded: the plugin keeps the
    # guard it read at its own import, so the node runs and is shown.
    body = _DROPPABLE.replace('\ndef _start', f"\nos.environ['APUQ_SWEEP_GUARD'] = {_DROPPED!r}\n\n\ndef _start")
    report = sweep_tool.sweep(_suite(tmp_path, {'test_a.py': body}), work=tmp_path / 'w')
    assert not report['ok'], sweep_tool.render(report)
    assert any(s.endswith('::test_dropped_leak') for s in report['found']['shown']), sweep_tool.render(report)


@pytest.mark.parametrize('how', ['hook', 'silent'])
def test_known_negative_a_conftest_that_drops_a_node_fails_the_sweep(tmp_path, how):
    # A conftest drops the leaky node: with pytest_deselected (as -k and --deselect do), or by
    # rewriting items alone. Any node a pass collected but did not run, other than the exact guard,
    # fails the sweep as `deselected`.
    report_line = '    config.hook.pytest_deselected(items=dropped)\n' if how == 'hook' else ''
    conftest = ('def pytest_collection_modifyitems(config, items):\n'
                f'    dropped = [i for i in items if i.nodeid == {_DROPPED!r}]\n'
                f'    items[:] = [i for i in items if i.nodeid != {_DROPPED!r}]\n' + report_line)
    report = sweep_tool.sweep(_suite(tmp_path, {'test_a.py': _DROPPABLE, 'conftest.py': conftest}),
                              work=tmp_path / 'w')
    assert not report['ok'], sweep_tool.render(report)
    assert any(d.endswith(_DROPPED) for d in report['found'].get('deselected', ())), sweep_tool.render(report)


def test_control_the_droppable_suite_passes_and_shows_the_leak_when_nothing_drops_it(tmp_path):
    # Without the override or the conftest the same suite shows the leak, so the two reds above fail
    # on the drop, not on the fake suite; and the exact guard alone is still deselected without a finding.
    guard = 'def test_the_census_file_list_is_the_static_scan():\n    assert False, "stale list"\n'
    report = sweep_tool.sweep(_suite(tmp_path, {'test_a.py': _DROPPABLE,
                                                'test_env_render_sweep.py': HEAD + guard}),
                              work=tmp_path / 'w')
    assert _found(report) == {'shown': ['exec k=1: tests.test_a::test_dropped_leak']}, sweep_tool.render(report)


def _collide(token: str) -> str:
    # Two quiet env starts (so exec k=1 and k=2 both run this file), behind a lock at one fixed path in
    # the temp dir. Each run notes its start in the suite (which every pass shares) before it takes the
    # lock, and in an exec pass the holder keeps the lock until the other exec run has noted its start
    # (up to 60 s), so a second pass that shares the temp dir fails on the lock however late it starts
    # (merge-review early read (1): no fixed window). Each run's interval goes to the suite's times.log.
    return HEAD + f'''import tempfile, time
def test_collide():
    here = os.path.dirname(__file__)
    mode = os.environ.get('APUQ_SWEEP_MODE', '')
    started = time.time()
    with open(os.path.join(here, 'starts.log'), 'a') as log:
        log.write(mode + '\\n')
    lock = os.path.join(tempfile.gettempdir(), 'apuq-sweep-canary-{token}.lock')
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        deadline = time.monotonic() + 60
        while mode == 'exec' and time.monotonic() < deadline:
            with open(os.path.join(here, 'starts.log')) as log:
                if log.read().split().count('exec') >= 2:
                    time.sleep(1)  # the other run takes its lock right after its note
                    break
            time.sleep(0.2)
        env = QuietEnv(os.environ)
        with quiet_start():
            subprocess.run({OK}, env=env, check=True)
            subprocess.run({OK}, env=env, check=True)
    finally:
        os.close(fd)
        os.unlink(lock)
        with open(os.path.join(here, 'times.log'), 'a') as times:
            times.write(f'{{started}} {{time.time()}}\\n')
'''


def test_cross_pass_canary_two_passes_sharing_a_temp_path_run_at_once_and_do_not_interfere(tmp_path):
    # Maintainer ruling 2026-12-08 (task-f359f3d0, B): the passes after the census run 2 at once. Two
    # passes that both take one fixed temp path must not see each other: the naive parallel sweep
    # (one shared TMPDIR, fe6fecd) fails this suite as unreached; serially it passes (the control below).
    root = _suite(tmp_path, {'test_collide.py': _collide(os.urandom(8).hex())})
    report = sweep_tool.sweep(root, work=tmp_path / 'w', jobs=2)
    assert report['ok'], sweep_tool.render(report)
    assert [p['pass'] for p in report['passes']] == ['census', 'exec k=1', 'exec k=2'], report['passes']
    runs = sorted(tuple(map(float, line.split())) for line in (root / 'tests' / 'times.log').read_text().splitlines())
    assert len(runs) == 3, runs  # the census, then exec k=1 and k=2
    (s1, e1), (s2, e2) = runs[1:]
    assert s2 < e1 and s1 < e2, f'the two exec passes did not run at once: {runs}'


def test_control_the_collide_suite_passes_serially(tmp_path):
    root = _suite(tmp_path, {'test_collide.py': _collide(os.urandom(8).hex())})
    report = sweep_tool.sweep(root, work=tmp_path / 'w', jobs=1)
    assert report['ok'], sweep_tool.render(report)
    runs = sorted(tuple(map(float, line.split())) for line in (root / 'tests' / 'times.log').read_text().splitlines())
    assert all(e <= s for (_, e), (s, _) in zip(runs, runs[1:])), f'a serial sweep overlapped: {runs}'


def _verdict(report):
    # The golden predates the `leaked` class (ceo 09:4xZ); an EMPTY leaked list is the old report.
    found = {c: v for c, v in report['found'].items() if not (c == 'leaked' and not v)}
    return {key: report[key] for key in ('ok', 'swallowed', 'not_executed', 'census')} | {'found': found} | {
        'passes': [{k: v for k, v in p.items() if k != 'seconds'} for p in report['passes']]}


# The report of FAKES by the serial sweep before --jobs (apuq main 23e4017f, tools/env_render_sweep.py run
# with no jobs argument, seconds dropped): the parallel code must give it unchanged at --jobs 1 and 2
# (merge-review early read (2): compare with the serial sweep itself, not only jobs 1 with jobs 2).
SERIAL_FAKES_23E4017F = (
    '{"census":{"child":1,"env":7,"max_k":2,"nodes":6},"found":{"anywhere":[],"census-failed":[],"des'
    'elected":[],"empty":[],"not-executed":[],"shown":["exec k=1: tests.test_leaky::test_leaky_run","'
    'exec k=1: tests.test_unquiet::test_unquiet","exec k=2: tests.test_second::test_second_start_leak'
    's","exit: tests.test_child::test_child"],"unattributed":[],"unforceable":["tests/test_spawn.py::'
    'test_spawn (posix_spawn)"],"unidentified":[],"unquiet":["tests/test_unquiet.py::test_unquiet (_h'
    'elper:env)"],"unreached":[]},"not_executed":[],"ok":false,"passes":[{"cases":7,"code":0,"pass":"'
    'census"},{"cases":6,"code":1,"pass":"exec k=1"},{"cases":1,"code":1,"pass":"exec k=2"},{"cases":'
    '1,"code":1,"pass":"exit"}],"swallowed":["exec k=1: tests/test_swallow.py::test_swallow"]}'
)


@pytest.mark.parametrize('jobs', [1, 2])
def test_known_negative_the_serial_sweeps_report_is_unchanged_at_jobs(tmp_path, jobs):
    report = sweep_tool.sweep(_suite(tmp_path, FAKES), work=tmp_path / 'w', jobs=jobs)
    assert json.loads(json.dumps(_verdict(report))) == json.loads(SERIAL_FAKES_23E4017F), sweep_tool.render(report)


def test_control_the_serial_golden_is_not_a_clean_report():
    golden = json.loads(SERIAL_FAKES_23E4017F)
    assert not golden['ok'] and golden['swallowed'] and golden['found']['shown'], golden


def test_known_negative_one_job_and_two_jobs_give_the_same_report(tmp_path):
    # FAKES fails in every class it can, across exec k=1, k=2 and the exit pass: the parallel report
    # must be the serial one, finding for finding, in the same pass order.
    serial = sweep_tool.sweep(_suite(tmp_path / 'a', FAKES), work=tmp_path / 'wa', jobs=1)
    parallel = sweep_tool.sweep(_suite(tmp_path / 'b', FAKES), work=tmp_path / 'wb', jobs=2)
    assert not serial['ok'] and _verdict(parallel) == _verdict(serial), (
        sweep_tool.render(serial), sweep_tool.render(parallel))


@pytest.mark.parametrize('jobs', [0, 3, -1, True, 2.0])
def test_known_negative_more_than_two_jobs_is_refused(tmp_path, jobs):
    with pytest.raises(ValueError, match='jobs must be 1 to 2'):
        sweep_tool.sweep(tmp_path, work=tmp_path / 'w', jobs=jobs)
    assert not (tmp_path / 'w').exists()


def test_known_negative_the_cli_refuses_jobs_3_as_a_usage_error(capsys):
    with pytest.raises(SystemExit) as stop:
        sweep_tool.main(['--jobs', '3'])
    assert stop.value.code == 2 and 'invalid choice' in capsys.readouterr().err


_HANG = HEAD + '''import time
def test_hang():
    child = subprocess.Popen(['sleep', '300'])
    with open(os.path.join(os.path.dirname(__file__), 'ids.txt'), 'w') as ids:
        ids.write(f'{child.pid} {os.getpgid(0)} {os.getsid(0)}\\n')
    time.sleep(300)
'''


def _alive(pid: int) -> bool:
    try:
        with open(f'/proc/{pid}/stat') as stat:
            return stat.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_a_pass_timeout_kills_the_pass_tree_in_its_own_group_not_its_own_session(tmp_path, monkeypatch):
    # merge-review early read (3): with passes 2 at once, a timed-out pass must not leave its children
    # running beside the next pass. The pass runs in its own process group (killed whole on the
    # timeout), but in the sweep's session, since merged_full stops a sweep by its session id.
    monkeypatch.setattr(sweep_tool, 'PASS_TIMEOUT', 30)
    root = _suite(tmp_path, {'test_hang.py': _HANG})
    pid = None
    try:
        with pytest.raises(RuntimeError, match='could not run'):
            sweep_tool.run_pass(root, ['tests/test_hang.py'], 'census', 0, ('c-first', 'c-last'), tmp_path / 'w')
        pid, pgid, sid = map(int, (root / 'tests' / 'ids.txt').read_text().split())
        assert sid == os.getsid(0), 'the pass left the sweep\'s session'
        assert pgid != os.getpgid(0), 'the pass runs in the sweep\'s process group'
        deadline = time.monotonic() + 10
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _alive(pid), 'the pass timed out, but its child still runs'
    finally:
        if pid and _alive(pid):
            os.kill(pid, 9)


_QUICK = HEAD + '''import time
def test_quick():
    with open(os.path.join(os.path.dirname(__file__), 'ready.txt'), 'w') as ready:
        ready.write('ready')
    time.sleep(1)
'''


@pytest.mark.skipif(not hasattr(os, 'killpg') or not os.path.isdir('/proc/self'), reason='process groups, /proc')
def test_a_stop_never_signals_a_pass_that_was_reaped_meanwhile(tmp_path, monkeypatch):
    # #136 CSO B1: a stop must signal a pass's group only while the pass
    # is known unreaped, or a reused id gets the SIGKILL. The stand-in for os.killpg gives the worker up to
    # 10 s to reap the pass between the stop's check and its signal, and records what it would have hit.
    import threading
    seen = []

    def killpg(pgid, sig):
        deadline = time.monotonic() + 10
        while os.path.exists(f'/proc/{pgid}') and time.monotonic() < deadline:
            time.sleep(0.05)
        seen.append(os.path.exists(f'/proc/{pgid}'))  # False: the id was reaped before the signal
    root = _suite(tmp_path, {'test_quick.py': _QUICK})
    worker = threading.Thread(target=lambda: sweep_tool.run_pass(
        root, ['tests/test_quick.py'], 'census', 0, ('c-first', 'c-last'), tmp_path / 'w'), daemon=True)
    worker.start()
    deadline = time.monotonic() + 120
    while not (root / 'tests' / 'ready.txt').exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    monkeypatch.setattr(os, 'killpg', killpg)
    try:
        sweep_tool._stop_live()
    finally:
        sweep_tool._STOPPING.clear()
    worker.join(60)
    assert seen == [True], f'the stop signalled a reaped pass: {seen}'


_SLOW = HEAD + '''import time
def test_slow():
    child = subprocess.Popen(['sleep', '300'])
    with open(os.path.join(os.path.dirname(__file__), 'ids.txt'), 'w') as ids:
        ids.write(f'{child.pid}\\n')
    time.sleep(200)
'''


def _wait_for(path: Path) -> str:
    return HEAD + f'''import time
def test_wait():
    deadline = time.monotonic() + 120
    while not os.path.exists({str(path)!r}) and time.monotonic() < deadline:
        time.sleep(0.1)
'''


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_a_failed_pass_stops_the_other_at_once_and_kills_its_tree(tmp_path):
    # #136 merge-review NIT 2 and 3: with 2 at once, a pass that fails while an earlier one still runs is
    # seen at once (not after the earlier one ends), and the running pass's whole tree is killed. The
    # middle pass ends once the slow pass's child is up, so the failing pass starts only then.
    slow = _suite(tmp_path / 'slow', {'test_slow.py': _SLOW})
    ids = slow / 'tests' / 'ids.txt'
    waiter = _suite(tmp_path / 'wait', {'test_wait.py': _wait_for(ids)})
    canaries = ('c-first', 'c-last')
    specs = [(slow, ['tests/test_slow.py'], 'census', 0, canaries, tmp_path / 'w1'),
             (waiter, ['tests/test_wait.py'], 'census', 0, canaries, tmp_path / 'w2'),
             (tmp_path / 'missing', ['tests'], 'census', 0, canaries, tmp_path / 'w3')]
    pid = None
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match='could not run'):
            sweep_tool.run_passes(specs, 2)
        assert time.monotonic() - started < 150, 'the failure was seen only after the slow pass ended'
        pid = int(ids.read_text())
        deadline = time.monotonic() + 10
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _alive(pid), 'the stopped pass left its child running'
    finally:
        if pid is None and ids.exists():
            pid = int(ids.read_text())
        if pid and _alive(pid):
            os.kill(pid, 9)


# Maintainer rule (2026-12-08, the pod evicted at 11.7 GiB): 2 passes at once must fit ~4 GiB,
# measured over the whole process tree of both passes, with the peak in the output.
HOG_MIB = 160
GIB = 2**30


def _hog_child(mib: int, ready: str = '', hold: float = 4) -> str:
    # A child that touches `mib` MiB (so it is resident), notes it is up, and holds it `hold` s.
    return (f"import os, time\nb = bytearray(b'\\x01') * ({mib} * 2**20)\n"
            f"open({ready!r}, 'w').close() if {ready!r} else None\ntime.sleep({hold})\n")


def _hog_suite() -> str:
    # Two quiet env starts (exec k=1 and k=2 both run this file). Before them, a child that the sweep
    # does not force (it passes no env) holds HOG_MIB MiB; in an exec pass it starts only once both exec
    # runs have noted their start (up to 30 s), so the two passes' hogs are resident at once. Each hog
    # is a grandchild of its pass's pytest: only a meter that sums the whole tree sees both.
    return HEAD + f'''import time
def test_hog():
    here = os.path.dirname(__file__)
    mode = os.environ.get('APUQ_SWEEP_MODE', '')
    with open(os.path.join(here, 'starts.log'), 'a') as log:
        log.write(mode + '\\n')
    deadline = time.monotonic() + 30
    while mode == 'exec' and time.monotonic() < deadline:
        with open(os.path.join(here, 'starts.log')) as log:
            if log.read().split().count('exec') >= 2:
                break
        time.sleep(0.1)
    subprocess.run([sys.executable, '-c', {_hog_child(HOG_MIB)!r}], check=True)
    env = QuietEnv(os.environ)
    with quiet_start():
        subprocess.run({OK}, env=env, check=True)
        subprocess.run({OK}, env=env, check=True)
'''


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_tree_rss_sums_a_grandchild_and_not_an_unrelated_process(tmp_path):
    import subprocess
    import sys
    ready = tmp_path / 'ready'
    before = sweep_tool.tree_rss(os.getpid())
    inner = [sys.executable, '-c', _hog_child(64, str(ready), 30)]
    middle = subprocess.Popen([sys.executable, '-c', f'import subprocess; subprocess.run({inner!r})'])
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), 'the hog never came up'
        during = sweep_tool.tree_rss(os.getpid())
        print(f'tree_rss: before {before} bytes, with a 64 MiB grandchild {during} bytes')
        assert during - before >= 64 * 2**20, (before, during)
        # Known-negative: a process's own RSS is not in its tree, only its descendants'.
        hog = [pid for pid, (ppid, _, _) in sweep_tool._proc_table().items() if ppid == middle.pid]
        assert len(hog) == 1 and sweep_tool.tree_rss(hog[0]) == 0, hog
    finally:
        for pid, (ppid, _, _) in (sweep_tool._proc_table() or {}).items():
            if ppid == middle.pid:
                os.kill(pid, 9)
        middle.kill()
        middle.wait()


def _hog_sweep(tmp_path, name, jobs, budget):
    report = sweep_tool.sweep(_suite(tmp_path / name, {'test_hog.py': _hog_suite()}), work=tmp_path / f'w{name}',
                              jobs=jobs, mem_budget=budget)
    print(sweep_tool.render(report).splitlines()[-2])  # the memory line, in the test output
    return report


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_the_meter_sees_both_passes_trees_at_once_and_reports_the_peak(tmp_path):
    report = _hog_sweep(tmp_path, 'two', 2, 4 * GIB)
    memory = report['memory']
    assert report['ok'], sweep_tool.render(report)
    assert memory['measured'] and memory['samples'] > 0 and not memory['over'], memory
    assert memory['peak_passes'] == 2, memory
    assert memory['peak_bytes'] >= 2 * HOG_MIB * 2**20, memory
    assert 'memory: peak RSS' in sweep_tool.render(report) and 'budget 4096.0 MiB: within' in sweep_tool.render(report)


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_control_one_pass_at_a_time_never_holds_both_hogs(tmp_path):
    # The same suite serially: one hog at a time, so a peak of two hogs at --jobs 2 came from two passes.
    report = _hog_sweep(tmp_path, 'one', 1, None)
    memory = report['memory']
    assert memory['peak_passes'] == 1, memory
    # the sweep's own RSS is in the peak (#136 CSO N1); the bound is on the passes' trees only
    trees = memory['peak_bytes'] - memory.get('self_bytes', 0)
    assert HOG_MIB * 2**20 <= trees < 2 * HOG_MIB * 2**20, memory


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_known_negative_a_one_mib_budget_fails_the_sweep(tmp_path, capsys):
    report = _hog_sweep(tmp_path, 'kn', 2, 2**20)
    assert report['memory']['over'] and not report['ok'], report['memory']
    text = sweep_tool.render(report)
    assert 'budget 1.0 MiB: OVER' in text and text.splitlines()[-1].startswith('env-render sweep: FAIL'), text
    assert not any(report['found'].values()), 'only the memory budget failed this sweep'


def test_known_negative_an_unmeasurable_tree_fails_a_budget(monkeypatch):
    meter = sweep_tool.MemoryMeter()
    monkeypatch.setattr(meter, 'measured', False)
    assert meter.report(4 * GIB)['over'] and not meter.report(None)['over']


def _own_rss() -> int:
    with open('/proc/self/statm') as statm:
        return int(statm.read().split()[1]) * os.sysconf('SC_PAGE_SIZE')


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_the_meter_counts_the_sweep_process_itself():
    # #136 CSO N1 (ceo) / merge-review NIT1: "the whole process tree" includes the sweep, whose RSS a
    # walk of its descendants leaves out. With no pass running, the peak is at least the sweep's own RSS.
    meter = sweep_tool.MemoryMeter()
    meter.sample()
    report = meter.report(None)
    own = _own_rss()
    print(f'meter with no pass: peak {report["peak_bytes"]} bytes, of it the sweep {report.get("self_bytes")}, '
          f'own RSS now {own}')
    assert report['self_bytes'] > 0 and report['peak_bytes'] >= report['self_bytes'], report
    assert report['self_bytes'] >= own // 2, (report, own)  # the same process, read a moment apart


class _FakePass:
    def __init__(self, pid, returncode):
        self.pid, self.returncode = pid, returncode


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_the_meter_counts_only_unreaped_passes_and_reads_them_under_the_lock(monkeypatch):
    # #136 CSO N2 (ceo): a pass stays in _LIVE for a moment after it is reaped, and its group id may then
    # name another process's group, which the meter would sum (high only). merge-review NIT2: the pass
    # count was read under _LIVE_LOCK and the RSS after it, so one sample could be off by one.
    # The meter must pass only unreaped passes' groups, and read /proc while it holds the lock, so no
    # pass is reaped (and its group id freed) between the two reads.
    calls = []

    def fake_tree_rss(top, groups=(), known=None, by_group=None):
        calls.append((list(groups), sweep_tool._LIVE_LOCK.locked()))
        return 1

    monkeypatch.setattr(sweep_tool, 'tree_rss', fake_tree_rss)
    monkeypatch.setattr(sweep_tool, '_OWN_GROUP', {'process_group': 0})
    reaped, live = _FakePass(2**22 + 11, 0), _FakePass(2**22 + 12, None)
    sweep_tool._LIVE.update({reaped, live})
    try:
        meter = sweep_tool.MemoryMeter()
        meter.sample()
    finally:
        sweep_tool._LIVE.difference_update({reaped, live})
    assert calls == [([live.pid], True)], calls
    assert meter.report(None)['peak_passes'] == 1


@pytest.mark.parametrize('budget', [0, -1, 1.5, True])
def test_known_negative_a_bad_budget_is_refused(tmp_path, budget):
    with pytest.raises(ValueError, match='mem_budget'):
        sweep_tool.sweep(tmp_path, mem_budget=budget)


def test_known_negative_the_cli_refuses_a_zero_budget_as_a_usage_error(capsys):
    assert sweep_tool.main(['--mem-budget-mib', '0']) == 2
    assert 'positive' in capsys.readouterr().err


@pytest.mark.skipif(os.environ.get('APUQ_ENV_SWEEP_MEM') != '1' or bool(os.environ.get('APUQ_SWEEP_MODE')),
                    reason='the real sweep at --jobs 2 with the 4 GiB budget: run it with APUQ_ENV_SWEEP_MEM=1, '
                           'alone on the pod (or python3 tools/env_render_sweep.py --jobs 2 --mem-budget-mib 4096)')
def test_two_passes_of_the_whole_suite_fit_4_gib():
    report = sweep_tool.sweep(jobs=2, mem_budget=4 * GIB)
    print(sweep_tool.render(report))
    assert report['memory']['peak_passes'] == 2 and not report['memory']['over'], report['memory']


# bagent task-5ce20f67: the apuq #127 merged-FULL sweep hit its 3600 s timeout with NO output, so nobody could
# tell which pass ran or hung. The sweep now prints one flushed stderr line per stage, numbers only.
HANG = HEAD + f'''
import pathlib, time


def test_hangs_in_exec_pass_2():
    if os.environ.get('APUQ_SWEEP_MODE') == 'exec' and os.environ.get('APUQ_SWEEP_K') == '2':
        pathlib.Path(os.environ['HANG_MARK']).write_text('hanging')
        time.sleep(120)
    env = QuietEnv(os.environ)
    with quiet_start():
        quiet(subprocess.run({OK}, env=env, capture_output=True))
        quiet(subprocess.run({OK}, env=env, capture_output=True))
'''
PREFIX = 'env-render sweep: '


def _stages(err: str):
    return [line[len(PREFIX):] for line in err.splitlines() if line.startswith(PREFIX)]


def _kill_session(sid: int) -> None:
    # Since #136 each pass runs in its own process group inside the sweep's session, so a killpg of the
    # sweep's group no longer reaches the passes: kill every process of the session, as merged_full does.
    # It signals other pids, so it is narrow by construction: only a session another process leads (never
    # sid <= 1, never this test's own session), only pids whose session id equals it, never pid <= 1, never
    # this process, and only a positive pid (kill -1 incident 2026-11-15).
    if not isinstance(sid, int) or isinstance(sid, bool) or sid <= 1 or sid == os.getpid() \
            or sid == os.getsid(0):
        raise ValueError(f'refusing to kill session {sid!r}')
    me = os.getpid()
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid <= 1 or pid == me:
            continue
        try:
            with open(f'/proc/{entry}/stat') as stat:
                if int(stat.read().rsplit(')', 1)[1].split()[3]) != sid:
                    continue
        except (OSError, ValueError, IndexError):
            continue
        assert pid > 1
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@pytest.mark.parametrize('sid', [-1, 0, 1, True, 'own-session', 'own-pid'])
def test_kill_session_refuses_a_session_it_must_never_signal(sid, monkeypatch):
    # known-negative for _kill_session: these must raise and signal NOTHING
    sent = []
    monkeypatch.setattr(os, 'kill', lambda pid, sig: sent.append((pid, sig)))
    sid = {'own-session': os.getsid(0), 'own-pid': os.getpid()}.get(sid, sid)
    with pytest.raises(ValueError):
        _kill_session(sid)
    assert sent == []


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='/proc')
def test_kill_session_signals_only_that_sessions_pids(monkeypatch):
    import subprocess
    import sys
    # a leader in its own session with a child in that session, and a bystander in OUR session
    leader = subprocess.Popen([sys.executable, '-c', 'import subprocess; subprocess.run(["sleep", "300"])'],
                              start_new_session=True)
    bystander = subprocess.Popen(['sleep', '300'])
    real_kill = os.kill
    sent = []

    def record(pid, sig):
        sent.append(pid)
        real_kill(pid, sig)
    monkeypatch.setattr(os, 'kill', record)
    try:
        deadline = time.monotonic() + 30
        def members():
            out = []
            for e in os.listdir('/proc'):
                if e.isdigit():
                    try:
                        with open(f'/proc/{e}/stat') as f:
                            fields = f.read().rsplit(')', 1)[1].split()
                            if int(fields[3]) == leader.pid and fields[0] != 'Z':   # a reaped-late zombie is gone
                                out.append(int(e))
                    except (OSError, ValueError, IndexError):
                        pass
            return out
        while len(members()) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        expected = set(members())
        assert len(expected) >= 2, expected
        _kill_session(leader.pid)
        leader.wait(timeout=30)
        assert set(sent) == expected, (sent, expected)
        assert all(pid > 1 for pid in sent)
        assert bystander.poll() is None, 'a process outside the session was signalled'
        deadline = time.monotonic() + 30
        while members() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert members() == []
    finally:
        monkeypatch.setattr(os, 'kill', real_kill)
        bystander.kill()
        bystander.wait()
        if leader.poll() is None:
            leader.kill()
            leader.wait()


def _run_main(tmp_path, root, *extra):
    """The sweep as the merged-FULL gate runs it: a child with piped stdout and stderr, in its own session."""
    import subprocess
    import sys
    return subprocess.Popen([sys.executable, str(ROOT / 'tools' / 'env_render_sweep.py'), '--root', str(root), *extra],
                            cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)


@pytest.mark.skipif(bool(os.environ.get('APUQ_SWEEP_MODE')) or not os.path.isdir('/proc/self'),
                    reason='starts a whole sweep in a child; never inside a pass of the sweep itself; /proc')
@pytest.mark.parametrize('jobs', [1, 2])
def test_a_sweep_killed_mid_run_leaves_its_last_finished_pass_in_its_output(tmp_path, jobs):
    # also the flush proof: the child is SIGKILLed, so only lines already written reach the pipe
    root = _suite(tmp_path, {'test_hang.py': HANG})
    mark = tmp_path / 'hang.mark'
    os.environ['HANG_MARK'] = str(mark)
    try:
        proc = _run_main(tmp_path, root, '--jobs', str(jobs))
    finally:
        del os.environ['HANG_MARK']
    try:
        deadline = time.monotonic() + 240
        while not mark.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert mark.exists(), 'the fake never reached its hang in exec pass 2'
    finally:
        _kill_session(proc.pid)   # the sweep's own session: it and every pass's group
        out, err = proc.communicate(timeout=60)
    stages = _stages(err.decode(errors='replace'))
    assert out == b''   # the report comes only at the end
    if jobs == 2:   # the two exec passes start together; the hung one has a start line and no done line
        heads = [s.split(':')[0] for s in stages]
        assert heads[:2] == ['census start', 'census done'], stages
        assert 'exec pass 2 of 2 start: 1 nodes, 1 files' in stages and 'exec pass 1 of 2 start' in heads, stages
        assert 'exec pass 2 of 2 done' not in heads, stages
        return
    assert [s.split(':')[0] for s in stages] == ['census start', 'census done', 'exec pass 1 of 2 start',
                                               'exec pass 1 of 2 done', 'exec pass 2 of 2 start'], stages
    assert stages[1].startswith('census done: exit 0, 1 cases, 1 nodes, 2 exec passes to run, ')
    assert stages[-1] == 'exec pass 2 of 2 start: 1 nodes, 1 files'


def test_progress_lines_come_in_order_and_match_the_report(tmp_path, capsys):
    report = sweep_tool.sweep(_suite(tmp_path, FAKES), work=tmp_path / 'work', jobs=1)
    stages = _stages(capsys.readouterr().err)
    n = report['census']['max_k']
    assert n == 2 and report['census']['child'] == 1
    want = ['census start', 'census done'] + [f'exec pass {k} of {n} {w}' for k in range(1, n + 1)
                                               for w in ('start', 'done')] + ['exit pass start', 'exit pass done', 'judged']
    assert [s.split(':')[0] for s in stages] == want, stages
    census = report['passes'][0]
    assert stages[1].startswith(f"census done: exit {census['code']}, {census['cases']} cases, "
                                f"{report['census']['nodes']} nodes, {n} exec passes to run, ")
    for k in range(1, n + 1):
        p = report['passes'][k]
        assert p['pass'] == f'exec k={k}'
        assert stages[2 * k + 1].startswith(f"exec pass {k} of {n} done: exit {p['code']}, {p['cases']} cases, ")
    exit_ = report['passes'][n + 1]
    assert stages[-3] == 'exit pass start: 1 nodes, 1 files'
    assert stages[-2].startswith(f"exit pass done: exit {exit_['code']}, {exit_['cases']} cases, ")


def test_a_suite_without_a_child_pytest_logs_exit_pass_none(tmp_path, capsys):
    sweep_tool.sweep(_suite(tmp_path, {'test_second.py': FAKES['test_second.py']}), work=tmp_path / 'w')
    stages = _stages(capsys.readouterr().err)
    assert 'exit pass: none (no child-pytest start)' in stages, stages
    assert not any(s.startswith('exit pass start') for s in stages)


@pytest.mark.skipif(bool(os.environ.get('APUQ_SWEEP_MODE')),
                    reason='starts a whole sweep in a child; never inside a pass of the sweep itself')
def test_known_negative_a_leaky_suites_progress_holds_no_canary_path_or_node(tmp_path):
    # the leaky fakes fail the sweep (shown, unquiet, unforceable): its stderr is still numbers and fixed words
    root = _suite(tmp_path / 'secret-root-dir', FAKES)
    proc = _run_main(tmp_path, root)
    out, err = proc.communicate(timeout=600)
    out, err = out.decode(errors='replace'), err.decode(errors='replace')
    assert proc.returncode == 1, out[-2000:]
    stages = _stages(err)
    assert len(stages) == 9, err[-2000:]
    for line in err.splitlines():
        assert line.startswith(PREFIX), line          # nothing else reaches stderr
        assert len(line) <= 200 and all(' ' <= c <= '~' for c in line), line
        for bad in ('canary', 'FAKE_SWEEP', str(tmp_path), 'secret-root-dir', 'test_', '.py', '::', 'APUQ_',
                    'basetemp', 'report.xml', 'starts.jsonl', '/'):
            assert bad not in line, (bad, line)
    assert out.splitlines()[-1].startswith('env-render sweep: FAIL; census: ')   # the summary stays last on stdout
    assert not any(line.startswith(PREFIX + s) for line in out.splitlines() for s in ('census start', 'exec pass'))


def test_the_progress_helper_takes_numbers_only(capsys):
    for bad in (('census-done', 'canary-x', 1, 1, 1, 1.0, 1.0), ('exec-start', True, 2, 1, 1), ('/tmp/x',)):
        with pytest.raises(TypeError) as info:
            sweep_tool._progress(*bad)
        assert 'canary' not in str(info.value) and '/tmp' not in str(info.value)
    assert capsys.readouterr().err == ''


def test_a_broken_stderr_does_not_fail_the_sweep(monkeypatch):
    class Broken:
        def write(self, _):
            raise BrokenPipeError(32, 'Broken pipe')

        def flush(self):
            raise BrokenPipeError(32, 'Broken pipe')
    monkeypatch.setattr(sweep_tool.sys, 'stderr', Broken())
    sweep_tool._progress('census-start')     # no raise


def test_at_two_jobs_each_pass_has_one_start_before_its_done_and_the_same_lines(tmp_path, capsys):
    report = sweep_tool.sweep(_suite(tmp_path, FAKES), work=tmp_path / 'work', jobs=2)
    heads = [s.split(':')[0] for s in _stages(capsys.readouterr().err)]
    n = report['census']['max_k']
    passes = [f'exec pass {k} of {n}' for k in range(1, n + 1)] + ['exit pass']
    assert heads[:2] == ['census start', 'census done'] and heads[-1] == 'judged', heads
    assert sorted(heads[2:-1]) == sorted(f'{p} {w}' for p in passes for w in ('start', 'done')), heads
    for p in passes:
        assert heads.index(f'{p} start') < heads.index(f'{p} done'), heads
# ceo 09:4xZ 2026-12-08: 87 orphaned `apuq.cli.serverproc` daemons on the pod, 28 per sweep. A test's
# detached daemon (its own session, so no group kill reaches it) is ended only by the test's own stop;
# when that stop is the start an exec pass forces, the daemon outlives the pass. The sweep must find
# what still holds a file under a pass's temp dirs once the pass has ended, kill it, and fail.
_HOLD = ("import os, sys, time\n"
         "held = open(sys.argv[1], 'w')\n"
         "with open(sys.argv[2], 'a') as pids:\n"
         "    pids.write(f'{os.getpid()}\\n')\n"
         "time.sleep(300)\n")


def _daemon_suite(stop_by_start: bool) -> str:
    # The fixture starts a daemon in its own session that passes no env (never forced) and holds a file
    # under the node's tmp_path; it notes its pid in the suite's tests/pids.txt. The test body makes env
    # start 1; the teardown stops the daemon by env start 2 (exec k=2 forces it, as a teardown `server
    # stop`), or, as the control, by os.kill (no start, so the control has only start 1).
    stop = (f"    with quiet_start():\n"
            f"        subprocess.run([sys.executable, '-c', f'import os; os.kill({{pid}}, 9)'], env=QuietEnv(os.environ),"
            f" check=True)\n" if stop_by_start else "    os.kill(pid, 9)\n")
    return HEAD + f'''import time
HOLD = {_HOLD!r}

@pytest.fixture
def daemon(tmp_path):
    held = tmp_path / 'held'
    pids = os.path.join(os.path.dirname(__file__), 'pids.txt')
    proc = subprocess.Popen([sys.executable, '-c', HOLD, str(held), pids], start_new_session=True)
    deadline = time.monotonic() + 30
    while not held.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    pid = proc.pid
    yield pid
{stop}
def test_daemon(daemon):
    with quiet_start():
        subprocess.run({OK}, env=QuietEnv(os.environ), check=True)
'''


def _pids(root: Path) -> list[int]:
    path = root / 'tests' / 'pids.txt'
    return [int(line) for line in path.read_text().split()] if path.exists() else []


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_a_daemon_left_by_a_forced_teardown_stop_is_killed_and_fails_the_sweep(tmp_path):
    import subprocess
    import sys
    root = _suite(tmp_path, {'test_daemon.py': _daemon_suite(stop_by_start=True)})
    outside_file = tmp_path / 'outside-held'
    outside = subprocess.Popen([sys.executable, '-c', _HOLD, str(outside_file), str(tmp_path / 'outside-pids')],
                               start_new_session=True)
    try:
        report = sweep_tool.sweep(root, work=tmp_path / 'w', jobs=1)
        pids = _pids(root)
        assert pids, 'the fake suite started no daemon'
        deadline = time.monotonic() + 10
        while any(_alive(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not any(_alive(p) for p in pids), 'a daemon the forced stop left still runs after the sweep'
        leaked = _found(report).get('leaked', [])
        assert [item.split(':')[0] for item in leaked] == ['exec k=2'], sweep_tool.render(report)
        assert not report['ok'], sweep_tool.render(report)
        # Known-negative: a process that holds a file outside every pass's temp dirs is not the sweep's.
        assert _alive(outside.pid), 'the sweep killed a process outside its passes'
    finally:
        for p in _pids(root):
            if _alive(p):
                os.kill(p, 9)
        outside.kill()
        outside.wait()


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_control_a_teardown_that_stops_its_daemon_without_a_start_leaves_nothing(tmp_path):
    root = _suite(tmp_path, {'test_daemon.py': _daemon_suite(stop_by_start=False)})
    try:
        report = sweep_tool.sweep(root, work=tmp_path / 'w', jobs=1)
        assert _found(report) == {} and report['ok'], sweep_tool.render(report)
        assert _pids(root), 'the fake suite started no daemon'
    finally:
        for p in _pids(root):
            if _alive(p):
                os.kill(p, 9)


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_the_meter_keeps_counting_a_daemon_after_it_leaves_the_tree(tmp_path):
    # #136 tree_rss: a daemon in its own session whose parent exits has ppid 1 and its own pgid, so a
    # walk of descendants and pass groups drops it while it still holds its memory. The meter keeps
    # every process it once saw in the tree (pid with its start time, so a reused pid is not counted).
    import subprocess
    import sys
    ready, go, pids = tmp_path / 'ready', tmp_path / 'go', tmp_path / 'pids'
    hog = [sys.executable, '-c', _hog_child(64, str(ready), 60)]
    middle = subprocess.Popen([sys.executable, '-c',
                               'import os, subprocess, sys, time\n'
                               f'p = subprocess.Popen({hog!r}, start_new_session=True)\n'
                               f'open({str(pids)!r}, "w").write(str(p.pid))\n'
                               f'while not os.path.exists({str(go)!r}):\n'
                               '    time.sleep(0.05)\n'])
    hog_pid = None
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), 'the hog never came up'
        hog_pid = int(pids.read_text())
        known = {}
        before = sweep_tool.tree_rss(os.getpid(), known=known)
        go.touch()
        middle.wait(timeout=30)
        after_plain = sweep_tool.tree_rss(os.getpid())
        after_known = sweep_tool.tree_rss(os.getpid(), known=known)
        print(f'tree_rss with the daemon in the tree {before}, after it left: plain {after_plain}, '
              f'kept {after_known} bytes')
        # Known-negative: the plain walk no longer sees it (the #136 r5 gap); the kept set still does.
        assert before - after_plain >= 64 * 2**20, (before, after_plain)
        assert after_known - after_plain >= 64 * 2**20, (after_plain, after_known)
    finally:
        if hog_pid and _alive(hog_pid):
            os.kill(hog_pid, 9)
        if middle.poll() is None:
            middle.kill()
            middle.wait()


TIMED = 'tests/test_cli_import_budget.py::timed'


def test_the_import_budget_wall_check_start_is_a_reasoned_not_executed(monkeypatch, tmp_path):
    # apuq #131 merged FULL (bf91d889 on be01023b): the sweep failed with one finding,
    # `not-executed: tests/test_cli_import_budget.py::timed`. `timed` is the helper inside
    # test_server_status_costs_less_than_loading_the_server_stack, which skips unless
    # APUQ_WALL_CHECKS=1, so no census pass ever runs its start. A real sweep of that file:
    monkeypatch.delenv('APUQ_WALL_CHECKS', raising=False)
    report = sweep_tool.sweep(ROOT, paths=('tests/test_cli_import_budget.py',), work=tmp_path / 'w')
    # Known-negative: the start really is not executed, so the reason below is not vacuous.
    assert report['not_executed'] == [TIMED], sweep_tool.render(report)
    # Judge only the not-executed finding: a one-file sweep with no env-passing start also
    # reports `empty`, which the merged FULL over tests/ never does.
    assert report['found']['not-executed'] == [], sweep_tool.render(report)


NEVER = 'tests/test_nested.py::never'


def test_known_negative_a_nested_helper_never_called_and_not_skipped_fails_as_not_executed(tmp_path):
    # apuq #131r: `timed` is a nested helper the census never runs because
    # its test skips. A nested helper whose test RUNS but never calls it is not executed either, has
    # no skip and no NOT_EXECUTED_OK entry, so the sweep (default reasons) must fail and name it.
    nested = HEAD + f'''
def test_outer():
    def never():
        env = dict(os.environ)
        subprocess.run({OK}, env=env, check=True)
    assert callable(never)
'''
    root = _suite(tmp_path, {'test_clean.py': FAKES['test_clean.py'], 'test_nested.py': nested})
    report = sweep_tool.sweep(root, work=tmp_path / 'w')
    assert not report['ok'], sweep_tool.render(report)
    assert report['not_executed'] == [NEVER], sweep_tool.render(report)
    assert _found(report) == {'not-executed': [NEVER]}, sweep_tool.render(report)

def test_each_not_executed_reason_names_a_scanned_start():
    # A reason that outlives its start would hide a new start with the same name later.
    stale = sorted(set(sweep_tool.NOT_EXECUTED_OK) - sweep_tool.scanned_starts(ROOT))
    assert not stale, stale
    assert all(reason.strip() for reason in sweep_tool.NOT_EXECUTED_OK.values())


# ---- #136 forward CSO (fresh CSO 14:2xZ 2026-12-15): B1, N1, N2, N3 ----

_DIR_HOLDER = ('import os, sys, time\n'
               'fd = os.open(sys.argv[1], os.O_RDONLY)\n'   # an open dir fd under the pass dir, cwd elsewhere
               'open(sys.argv[2], "w").close()\n'
               'time.sleep(120)\n')


def _hold_dir(tmp_path, held: Path, name: str):
    """A process in its own session (ppid this test, never a pass's) holding a dir fd on `held`. Its
    environment is this process's (set by the caller's monkeypatch), so the test passes no env= of its own."""
    import subprocess
    import sys
    ready = tmp_path / f'{name}.ready'
    proc = subprocess.Popen([sys.executable, '-c', _DIR_HOLDER, str(held), str(ready)], cwd=str(tmp_path),
                            start_new_session=True)
    deadline = time.monotonic() + 30
    while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ready.exists(), 'the holder never came up'
    return proc


def _killed(proc, wait: float) -> bool:
    import subprocess
    try:
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == -signal.SIGKILL


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_reap_leaked_never_signals_a_holder_that_is_not_the_passs_own(tmp_path, monkeypatch):
    # B1: reap_leaked killed any process whose cwd or fd was under the pass dirs. A seat's du/find, the
    # prune or disk_governor walking /tmp/claude-1000 holds such dir fds; the CSO probe killed one.
    held = tmp_path / 'pass-tmp'
    held.mkdir()
    monkeypatch.delenv('APUQ_SWEEP_PASS', raising=False)
    outsider = _hold_dir(tmp_path, held, 'outsider')
    try:
        assert sweep_tool.reap_leaked([held]) == 1, 'the holder was not counted (it must fail the sweep)'
        assert not _killed(outsider, 1.0), 'reap_leaked signalled a process that is not the pass\'s own'
    finally:
        if outsider.poll() is None:
            outsider.kill()
        outsider.wait()


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
@pytest.mark.parametrize('carried, killed', [('mark', True), ('tmpdir', True), ('longer-mark', False),
                                             ('no-mark', False)])
def test_known_negative_reap_leaked_kills_only_an_exact_pass_mark(tmp_path, monkeypatch, carried, killed):
    # The pass's own leaked daemon (it inherits the pass env) is still killed; a near-miss value is not.
    held = tmp_path / 'pass-tmp'
    held.mkdir()
    token = 'f' * 32
    monkeypatch.delenv('APUQ_SWEEP_PASS', raising=False)
    if carried == 'mark':
        monkeypatch.setenv('APUQ_SWEEP_PASS', token)
    elif carried == 'longer-mark':
        monkeypatch.setenv('APUQ_SWEEP_PASS', token + '0')
    elif carried == 'tmpdir':
        monkeypatch.setenv('TMPDIR', str(held))
    marks = (b'APUQ_SWEEP_PASS=' + token.encode(), b'TMPDIR=' + os.fsencode(str(held)))
    proc = _hold_dir(tmp_path, held, carried)
    try:
        assert sweep_tool.reap_leaked([held], marks) == 1
        assert _killed(proc, 5.0 if killed else 1.0) is killed, carried
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
@pytest.mark.parametrize('same_start', [True, False])
def test_reap_leaked_kills_a_holder_the_meter_saw_only_with_its_start_time(tmp_path, monkeypatch, same_start):
    # A daemon whose env lost the mark is still the sweep's when the meter saw it in the tree; a pid the
    # meter saw with another start time names another process (pid reuse) and is not signalled.
    held = tmp_path / 'pass-tmp'
    held.mkdir()
    monkeypatch.delenv('APUQ_SWEEP_PASS', raising=False)
    proc = _hold_dir(tmp_path, held, 'seen')
    try:
        start = sweep_tool._start_time(proc.pid)
        assert start is not None
        known = {proc.pid: start if same_start else start + 1}
        assert sweep_tool.reap_leaked([held], (), known) == 1
        assert _killed(proc, 5.0 if same_start else 1.0) is same_start
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_without_a_pidfd_reap_leaked_counts_but_never_kills(tmp_path, monkeypatch):
    # N1: the os.kill fallback signalled a pid after the check, which a reused pid could fail.
    held = tmp_path / 'pass-tmp'
    held.mkdir()
    token = 'e' * 32
    monkeypatch.setenv('APUQ_SWEEP_PASS', token)
    proc = _hold_dir(tmp_path, held, 'nopidfd')
    monkeypatch.delattr(os, 'pidfd_open', raising=False)
    try:
        assert sweep_tool.reap_leaked([held], (b'APUQ_SWEEP_PASS=' + token.encode(),)) == 1
        assert not _killed(proc, 1.0), 'killed without a pidfd'
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


SLOW = '''import time


def test_slow():
    time.sleep(40)
'''


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_an_over_budget_sweep_stops_its_running_pass_at_once(tmp_path, capsys):
    # N2: the budget was judged only after the sweep, so an over-budget pass ran on to its end and the
    # next one still started. Now the first sample over it kills the running pass and starts no new one.
    began = time.monotonic()
    report = sweep_tool.sweep(_suite(tmp_path, {'test_slow.py': SLOW}), work=tmp_path / 'w', jobs=1,
                              mem_budget=2**20)
    took = time.monotonic() - began
    memory = report['memory']
    assert memory['over'] and memory['stopped'] and not report['ok'], memory
    assert took < 30, f'the over-budget census ran on for {took:.1f} s'
    assert report['passes'] == [] and not any(report['found'].values()), sweep_tool.render(report)
    assert 'the sweep was stopped there' in sweep_tool.render(report)
    assert not sweep_tool._STOPPING.is_set(), 'a budget stop left the next sweep unable to start a pass'
    assert 'exec pass' not in capsys.readouterr().err


def test_a_budget_stop_before_the_census_ends_the_sweep_over_budget(tmp_path, monkeypatch, capsys):
    # merge-review #136 NIT-1: the pre-census stop made deterministic. The meter's first sample, taken before the
    # census starts, is over the budget: the sweep ends over budget and stopped, never as "the census pass
    # (k=0) could not run", and no pass is started.
    def over_at_the_first_sample(self):
        sweep_tool._METER = self
        self.samples, self.peak, self.stopped = 1, 2 * 2**20, True
        sweep_tool._stop_live()
        return self
    monkeypatch.setattr(sweep_tool.MemoryMeter, '__enter__', over_at_the_first_sample)
    report = sweep_tool.sweep(_suite(tmp_path, {'test_ok.py': 'def test_ok():\n    pass\n'}), work=tmp_path / 'w',
                              jobs=1, mem_budget=2**20)
    memory = report['memory']
    assert memory['over'] and memory['stopped'] and not report['ok'], memory
    assert report['passes'] == [] and not any(report['found'].values()), sweep_tool.render(report)
    assert not sweep_tool._STOPPING.is_set(), 'a budget stop left the next sweep unable to start a pass'
    assert 'exec pass' not in capsys.readouterr().err


def test_the_default_is_one_job(monkeypatch, capsys):
    # N3: --jobs defaulted to 2, so every caller that names no --jobs (the merged FULL) went parallel.
    import inspect
    assert inspect.signature(sweep_tool.sweep).parameters['jobs'].default == 1
    seen = []

    def fake_sweep(root, paths, keep, jobs, mem_budget):
        seen.append(jobs)
        return {'ok': True}
    monkeypatch.setattr(sweep_tool, 'sweep', fake_sweep)
    monkeypatch.setattr(sweep_tool, 'render', lambda report, notes=(): 'rendered')
    assert sweep_tool.main([]) == 0
    assert seen == [1], seen


# ---- merge-review pre-read of 48646830..1cef303f (ceo 14:4xZ): N1, N2 ----

@pytest.mark.skipif(not os.path.isdir('/proc/1'), reason='needs a pid 1 in /proc')
def test_reap_leaked_never_opens_a_pidfd_for_pid_1(tmp_path, monkeypatch):
    # N1: the init process (and pid 0) are never candidates: skip them before any pidfd or /proc read.
    opened, real = [], os.pidfd_open

    def spy(pid, *a):
        opened.append(pid)
        return real(pid, *a)
    monkeypatch.setattr(os, 'pidfd_open', spy)
    held = tmp_path / 'pass-tmp'
    held.mkdir()
    assert sweep_tool.reap_leaked([held]) == 0
    assert opened, 'no pidfd was opened at all: the test proves nothing'
    assert not [pid for pid in opened if pid <= 1], opened


@pytest.mark.skipif(not os.path.isdir('/proc/self'), reason='reads process state from /proc')
def test_a_pass_known_set_holds_only_its_own_groups_processes(tmp_path, monkeypatch):
    # N2: at --jobs 2 the meter's known set held both passes' processes, so pass A's end could kill a
    # process of pass B that held a path under A's dirs. Each pass now gets only what was seen in its group.
    import subprocess
    import sys
    child = 'import subprocess, sys, time\np = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])\n' \
            'open(sys.argv[1], "w").write(str(p.pid))\ntime.sleep(120)\n'
    passes, kids = [], {}
    try:
        for name in ('a', 'b'):
            note = tmp_path / f'{name}.pid'
            proc = subprocess.Popen([sys.executable, '-c', child, str(note)], process_group=0)
            passes.append(proc)
            deadline = time.monotonic() + 30
            while not (note.exists() and note.read_text()) and time.monotonic() < deadline:
                time.sleep(0.05)
            kids[name] = int(note.read_text())
        monkeypatch.setattr(sweep_tool, '_OWN_GROUP', {'process_group': 0})
        fakes = [_FakePass(p.pid, None) for p in passes]
        sweep_tool._LIVE.update(fakes)
        try:
            meter = sweep_tool.MemoryMeter()
            meter.sample()
        finally:
            sweep_tool._LIVE.difference_update(fakes)
        lead = {p.pid: sweep_tool._start_time(p.pid) for p in passes}
        a, b = meter.known(passes[0].pid, lead[passes[0].pid]), meter.known(passes[1].pid, lead[passes[1].pid])
        assert kids['a'] in a and passes[0].pid in a, a
        assert kids['b'] in b and passes[1].pid in b, b
        assert kids['b'] not in a and passes[1].pid not in a, 'pass A would be handed pass B\'s processes'
        assert kids['a'] not in b and passes[0].pid not in b
        assert meter.known(2**22 + 99, 1) == {}, 'a group the meter never saw has no known processes'
        assert meter.known(passes[0].pid, lead[passes[0].pid] + 1) == {}, 'another start time is another leader'
    finally:
        # merge-review #136 NIT-2: each pass is its own group (process_group=0), so killing the group ends its
        # grandchild too, even one whose pid was never written to its note.
        for proc in passes:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()


def test_a_reused_leader_pid_never_merges_two_passes_records(monkeypatch):
    # CSO #136 fwd 5183e80f N1: the per-pass record was keyed by the leader pid alone. Pass A (leader 500)
    # ends and is reaped, leaving its setsid daemon 501; a new pass B gets the freed pid 500 (a pid wrap)
    # before A's record is forgotten. Its processes were merged into A's record, so A's reap could kill
    # pass B's leader and child. Each record is now keyed by the leader's pid and start time.
    tables = iter([
        {100: (1, 100, 4096, 1), 500: (100, 500, 4096, 10), 501: (500, 500, 4096, 11)},
        {100: (1, 100, 4096, 1), 501: (1, 501, 4096, 11), 500: (100, 500, 4096, 20), 502: (500, 500, 4096, 21)},
    ])
    monkeypatch.setattr(sweep_tool, '_proc_table', lambda with_start=False: next(tables))
    by_group: dict = {}
    sweep_tool.tree_rss(100, [500], known={}, by_group=by_group)
    sweep_tool.tree_rss(100, [500], known={}, by_group=by_group)
    records = [set(record) for record in by_group.values()]
    assert any(501 in record for record in records), f'pass A\'s daemon is not recorded at all: {by_group}'
    assert any(502 in record for record in records), f'pass B\'s child is not recorded at all: {by_group}'
    assert not [record for record in records if 501 in record and record & {500, 502}], \
        f'pass A\'s record holds pass B\'s processes: {by_group}'


def test_forgetting_a_reaped_pass_keeps_the_record_of_a_pass_that_reused_its_pid(monkeypatch):
    # CSO #136 fwd 5183e80f N1, the meter's side: known() and forget() of pass A (leader 500, start 10) neither
    # hand out nor drop the record of pass B, whose leader got pid 500 later (start 20).
    me = os.getpid()  # the meter's top; the fake pass pids are far from any real pid in its record
    tables = iter([
        {me: (1, me, 4096, 1), 500: (me, 500, 4096, 10), 501: (500, 500, 4096, 11)},
        {me: (1, me, 4096, 1), 501: (1, 501, 4096, 11), 500: (me, 500, 4096, 20), 502: (500, 500, 4096, 21)},
    ])
    monkeypatch.setattr(sweep_tool, '_proc_table', lambda with_start=False: next(tables))
    monkeypatch.setattr(sweep_tool, '_own_rss', lambda: 4096)
    monkeypatch.setattr(sweep_tool, '_OWN_GROUP', {'process_group': 0})
    fake = _FakePass(500, None)
    sweep_tool._LIVE.add(fake)
    try:
        meter = sweep_tool.MemoryMeter()
        meter.sample()
        meter.sample()
    finally:
        sweep_tool._LIVE.discard(fake)
    assert meter.known(500, 10) == {501: 11}, meter.known(500, 10)
    assert meter.known(500, 20) == {500: 20, 502: 21}, meter.known(500, 20)
    meter.forget(500, 10)
    assert meter.known(500, 10) == {} and meter.known(500, 20) == {500: 20, 502: 21}


def _sampled_meter(monkeypatch, *tables):
    """A MemoryMeter that took one sample of each fake /proc table, with pass group 500 running meanwhile."""
    me = os.getpid()  # the meter's top; the fake pass pids are far from any real pid in its record
    reads = iter([{me: (1, me, 4096, 1), **table} for table in tables])
    monkeypatch.setattr(sweep_tool, '_proc_table', lambda with_start=False: next(reads))
    monkeypatch.setattr(sweep_tool, '_own_rss', lambda: 4096)
    monkeypatch.setattr(sweep_tool, '_OWN_GROUP', {'process_group': 0})
    fake = _FakePass(500, None)
    sweep_tool._LIVE.add(fake)
    try:
        meter = sweep_tool.MemoryMeter()
        for _ in tables:
            meter.sample()
    finally:
        sweep_tool._LIVE.discard(fake)
    return meter


def test_forgetting_a_pass_whose_leader_start_was_not_read_drops_its_record(monkeypatch):
    # #151 CSO NIT (9b7c0c563): run_pass reads its leader's start time to key the meter's record; where it reads
    # None, the meter still recorded the group under the real start (10), so forget(500, None) dropped nothing and
    # the record stayed until the sweep ended. Once the pass is reaped, no live process has pid 500.
    meter = _sampled_meter(monkeypatch, {500: (os.getpid(), 500, 4096, 10), 501: (500, 500, 4096, 11)})
    assert meter.known(500, 10) == {500: 10, 501: 11}, meter.known(500, 10)
    monkeypatch.setattr(sweep_tool, '_start_time', lambda pid: None)
    meter.forget(500, None)
    assert [key for key in meter._by_group if key[0] == 500] == [], meter._by_group


def test_forgetting_with_no_start_keeps_the_record_of_a_live_pass_that_reused_the_pid(monkeypatch):
    # Known-negative for the test above: pass B's leader got pid 500 (start 20) before pass A, read with no start,
    # was forgotten. Only A's record goes; B's, whose leader is the live process at pid 500, stays.
    me = os.getpid()
    meter = _sampled_meter(monkeypatch,
                           {500: (me, 500, 4096, 10), 501: (500, 500, 4096, 11)},
                           {501: (1, 501, 4096, 11), 500: (me, 500, 4096, 20), 502: (500, 500, 4096, 21)})
    monkeypatch.setattr(sweep_tool, '_start_time', lambda pid: 20 if pid == 500 else None)
    meter.forget(500, None)
    assert meter.known(500, 10) == {} and (500, 10) not in meter._by_group, meter._by_group
    assert meter.known(500, 20) == {500: 20, 502: 21}, meter._by_group
