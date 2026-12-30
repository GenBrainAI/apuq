"""Child pytest runs must not inherit the outer run's plugin list.

Some tests start a child pytest with their own PYTHONPATH. If the outer run
loads a plugin by PYTEST_PLUGINS from a path the child no longer sees, the
child stops at "Error importing plugin" and the test fails for a reason that
has nothing to do with APUQ. This test starts such an outer run on purpose.
"""
import ast
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tokenize
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = 'apuq_outer_only_plugin'
# A test file that starts a child pytest with a PYTHONPATH of its own.
STARTS_CHILD = re.compile(r"""['"]-m['"],\s*['"]pytest['"]|pytest\.main\(""")
SETS_PATH = re.compile(r"""['"]PYTHONPATH['"]\s*:""")
KNOWN = {'test_test_extra_preflight.py', 'test_m5_fixture_signals_only_its_own.py'}


def _child_runners():
    found = set()
    for path in sorted((ROOT / 'tests').rglob('test_*.py')):
        if path.name == Path(__file__).name:
            continue
        text = path.read_text()
        if STARTS_CHILD.search(text) and SETS_PATH.search(text):
            found.add(path.relative_to(ROOT).as_posix())
    return found


def test_discovery_finds_the_known_child_runners():
    # Known-negative for the scan: if it ever found nothing, the test below
    # would pass without running anything.
    names = {Path(p).name for p in _child_runners()}
    assert KNOWN <= names, sorted(names)


def test_child_runs_pass_when_the_outer_plugin_is_off_their_path(tmp_path):
    outer = tmp_path / 'outer'
    outer.mkdir()
    loaded = tmp_path / 'loaded'
    (outer / f'{PLUGIN}.py').write_text(
        'import os\n'
        "with open(os.environ['APUQ_OUTER_PLUGIN_LOG'], 'a') as f:\n"
        "    f.write(str(os.getpid()) + '\\n')\n")
    env = QuietEnv({**os.environ, 'PYTEST_PLUGINS': PLUGIN, 'APUQ_OUTER_PLUGIN_LOG': str(loaded),
                    'PYTHONPATH': os.pathsep.join([str(outer), str(ROOT)])})
    env.pop('PYTEST_ADDOPTS', None)
    with quiet_start():
        result = quiet(subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                                       '--basetemp', str(tmp_path / 'bt'), *sorted(_child_runners())],
                                      cwd=ROOT, env=env, capture_output=True, text=True, timeout=900))
    # Booleans only: the child's output can hold the env, and assertion rewriting or `-l` would
    # print it (tests/test_child_failure_hides_env.py).
    plugin_loaded = loaded.exists() and bool(loaded.read_text().strip())
    passed = result.returncode == 0
    import_error = 'Error importing plugin' in result.stdout + result.stderr
    assert plugin_loaded, 'the outer run did not load the plugin: the check is vacuous'
    assert passed, 'a child runner failed with the outer plugin off its path'
    assert not import_error, 'a child pytest inherited the outer plugin list'


def _value(node, function):
    """A node itself, or, for a name, the one value assigned to it in the
    function (or, failing that, the module); None when that is not one value."""
    if not isinstance(node, ast.Name):
        return node
    for scope in (function, getattr(function, '_module', None)):
        if scope is None:
            continue
        values = [a.value for a in ast.walk(scope) if isinstance(a, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == node.id for t in a.targets)]
        if len(values) == 1:
            return values[0]
        if values:
            return None
    return None


# `-c` code that runs pytest: pytest.main, an alias's .main, or `from pytest import main`.
CODE_RUNS_PYTEST = re.compile(
    r"pytest\.main\b|\bimport\s+pytest\s+as\s+(?P<alias>\w+)[^'\"]*?\b(?P=alias)\.main\b"
    r"|\bfrom\s+pytest\s+import\s[^'\"\n]*\bmain\b")
# Every text form that starts a child pytest. One that lies in no node the AST
# scan judged is flagged where it stands, so a form the scan cannot see fails closed.
STARTS_PYTEST = re.compile(
    r"""['"]-m['"]\s*,\s*['"]py\.?test['"]|-m\s*py\.?test\b|\[\s*['"]py\.?test['"]"""
    r"|\brunpytest|pytest\.main\b|\bimport\s+pytest\s+as\s+(?P<alias>\w+)[^'\"]*?\b(?P=alias)\.main\b"
    r"|\bfrom\s+pytest\s+import\s[^'\"\n]*\bmain\b"
    # runpy.run_module('pytest'), __import__('pytest').main(), the console script by
    # shutil.which('pytest') or by a path ending in /pytest (apuq #105 CSO N1)
    r"""|\brun_module\(\s*['"]py\.?test\b|\b__import__\(\s*['"]py\.?test\b|\bwhich\(\s*['"]py\.?test\b"""
    r"""|[/\\]py\.?test(?:\.exe)?['"]"""
    # importlib.import_module('pytest'), pytest.console_main, _pytest.config.main, and the console
    # script as the last argument of a join or the right side of a Path `/` (apuq #109 CSO N1)
    r"""|\bimport_module\(\s*['"]_?py\.?test\b|\b__import__\(\s*['"]_py\.?test\b|\bconsole_main\b"""
    r"""|\b_pytest\.config\b[^'"\n]*\bmain\b|\bfrom\s+_pytest\.config\s+import\s[^'"\n]*\bmain\b"""
    r"""|\bjoin\(.*?,\s*['"]py\.?test(?:\.exe)?['"]\s*\)|/\s*['"]py\.?test(?:\.exe)?['"]"""
    # ... or of a Path.joinpath, or as a Path.with_name/with_stem (apuq #109 r2 CSO N2)
    r"""|\bjoinpath\(.*?['"]py\.?test(?:\.exe)?['"]\s*\)|\bwith_(?:name|stem)\(\s*['"]py\.?test\b""")


def _mentions_pytest_main(node):
    """Any string piece of a literal, f-string or concatenation runs pytest."""
    return node is not None and any(
        isinstance(n, ast.Constant) and isinstance(n.value, str) and CODE_RUNS_PYTEST.search(n.value)
        for n in ast.walk(node))


def _is_child_pytest(call, function):
    """The nodes that make `call` a child pytest (its argv literal and, for `-c`,
    the code), or None. argv is a literal or a name assigned one: '-m', 'pytest'
    in a row, '-mpytest', or '-c' with code that runs pytest."""
    argv = [*call.args[:1], *(k.value for k in call.keywords if k.arg == 'args')]
    for arg in argv:
        arg = _value(arg, function)
        if not isinstance(arg, (ast.List, ast.Tuple)):
            continue
        words = [e.value if isinstance(e, ast.Constant) else None for e in arg.elts]
        for i, word in enumerate(words):
            following = words[i + 1] if i + 1 < len(words) else None
            if word == '-mpytest' or (word == '-m' and following in ('pytest', 'py.test')):
                return [arg]
            if word == '-c' and i + 1 < len(arg.elts):
                code = _value(arg.elts[i + 1], function)
                if _mentions_pytest_main(code):
                    return [arg, code]
    return None


def _constants(node, function):
    """The string constants of a literal tuple/list/set, or of a name assigned
    one in the function (or, failing that, the module); None for anything else."""
    node = _value(node, function)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return {e.value for e in node.elts if isinstance(e, ast.Constant)}
    return None


def _excludes_plugins(cond, key, function):
    """A comprehension condition on `key` that is False for PYTEST_PLUGINS:
    `key not in DROP` with it in DROP, `key != 'PYTEST_PLUGINS'`, or
    `not key.startswith(prefix)` with a prefix of it."""
    if (isinstance(cond, ast.Compare) and isinstance(cond.left, ast.Name)
            and cond.left.id == key and len(cond.ops) == 1):
        right = cond.comparators[0]
        if isinstance(cond.ops[0], ast.NotIn):
            return 'PYTEST_PLUGINS' in (_constants(right, function) or ())
        return (isinstance(cond.ops[0], ast.NotEq) and isinstance(right, ast.Constant)
                and right.value == 'PYTEST_PLUGINS')
    if not (isinstance(cond, ast.UnaryOp) and isinstance(cond.op, ast.Not)):
        return False
    call = cond.operand
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == 'startswith' and isinstance(call.func.value, ast.Name)
            and call.func.value.id == key and len(call.args) == 1 and not call.keywords):
        return False
    prefix = call.args[0]
    prefixes = ({prefix.value} if isinstance(prefix, ast.Constant)
                else _constants(prefix, function) or set())
    return any(isinstance(p, str) and 'PYTEST_PLUGINS'.startswith(p) for p in prefixes)


def _is_filter(node, function, name):
    """`name = {k: v for k, v in ... if <cond>}` whose condition drops PYTEST_PLUGINS."""
    if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.DictComp)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)):
        return False
    comp = node.value
    if len(comp.generators) != 1 or not isinstance(comp.key, ast.Name):
        return False
    return any(_excludes_plugins(cond, comp.key.id, function) for cond in comp.generators[0].ifs)


def _is_pop(node, name, key=None):
    """The statement `name.pop('PYTEST_PLUGINS', ...)`, or with `key`, `name.pop(key, ...)`."""
    call = node.value if isinstance(node, ast.Expr) else None
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == 'pop' and isinstance(call.func.value, ast.Name)
            and call.func.value.id == name and call.args):
        return False
    first = call.args[0]
    if key is not None:
        return isinstance(first, ast.Name) and first.id == key
    return isinstance(first, ast.Constant) and first.value == 'PYTEST_PLUGINS'


def _is_loop_pop(node, function, name):
    """`for k in DROP: name.pop(k)` or `name.pop(k, <constant>)` with PYTEST_PLUGINS
    in DROP (a literal or a name assigned one), the pop the whole body, the loop
    variable not `name`, and no else. Anything more in the body could put the key
    back after its pop, and the drop's subtree is exempt from the later-write check."""
    if not (isinstance(node, ast.For) and isinstance(node.target, ast.Name)
            and node.target.id != name and not node.orelse and len(node.body) == 1
            and 'PYTEST_PLUGINS' in (_constants(node.iter, function) or ())
            and _is_pop(node.body[0], name, node.target.id)):
        return False
    call = node.body[0].value
    return (not call.keywords and len(call.args) <= 2
            and all(isinstance(a, ast.Constant) for a in call.args[1:]))


def _is_del(node, name):
    """The statement `del name['PYTEST_PLUGINS']`."""
    return isinstance(node, ast.Delete) and any(
        isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == name
        and isinstance(t.slice, ast.Constant) and t.slice.value == 'PYTEST_PLUGINS'
        for t in node.targets)


def _is_drop(node, function, name):
    return (_is_pop(node, name) or _is_loop_pop(node, function, name)
            or _is_del(node, name) or _is_filter(node, function, name))


def _statements_before(call, function):
    """Statements that always run before `call` on its way through the function:
    the earlier statements of every block that encloses it, up to the function body."""
    parents = {child: parent for parent in ast.walk(function) for child in ast.iter_child_nodes(parent)}
    node, before = call, []
    while node is not function and node in parents:
        parent = parents[node]
        for field in ('body', 'orelse', 'finalbody'):
            block = getattr(parent, field, None)
            if isinstance(block, list) and node in block:
                before.extend(block[:block.index(node)])
        node = parent
    return before


def _writes(node, name):
    """Stores into, rebinds, or updates `name` (after the drop that would undo it)."""
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store):
            yield n
        elif (isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name)
              and n.value.id == name and isinstance(n.ctx, ast.Store)):
            yield n
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and isinstance(n.func.value, ast.Name) and n.func.value.id == name
              and n.func.attr in ('update', 'setdefault', '__setitem__', '__ior__')):
            yield n


def _is_bare(value, name):
    """`value` is `name` itself, or holds it as an element: `e2 = env` or
    `a, b = env, x`. A copy (`dict(env)`, `{**env}`) is not."""
    if isinstance(value, ast.Name):
        return value.id == name
    if isinstance(value, (ast.Tuple, ast.List)):
        return any(_is_bare(e.value if isinstance(e, ast.Starred) else e, name) for e in value.elts)
    return False


def _aliases(function, name):
    """Bindings of `name` to another name anywhere in the function: an alias can
    write to the env before or after the drop."""
    for n in ast.walk(function):
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and _is_bare(n.value, name):
            yield n


def _helpers(function, name, call):
    """Calls other than `call` that are handed `name` other than as `env=`: a
    helper can write to the env."""
    for n in ast.walk(function):
        if isinstance(n, ast.Call) and n is not call and (
                any(_is_bare(a.value if isinstance(a, ast.Starred) else a, name) for a in n.args)
                or any(_is_bare(k.value, name) for k in n.keywords if k.arg != 'env')):
            yield n


def _binds_environ(function, name):
    """`name` is assigned os.environ itself (not a copy) in the function or the
    module: a write through os.environ after the drop puts the key back."""
    module = getattr(function, '_module', None)
    statements = [*ast.walk(function), *(module.body if module is not None else ())]
    imports = [*ast.walk(function), *(ast.walk(module) if module is not None else ())]
    # `from os import environ [as E]` anywhere in the function or the module (apuq #109 CSO N2)
    environs = {'environ'} | {a.asname or a.name for n in imports if isinstance(n, ast.ImportFrom)
                              and n.module == 'os' for a in n.names if a.name == 'environ'}

    def is_environ(value):
        # Either branch of a conditional or an operand of `or`/`and` can be os.environ itself, and so
        # can vars(os)['environ'] or os.__dict__['environ'] (apuq #109 r2 CSO N3).
        if isinstance(value, ast.IfExp):
            return is_environ(value.body) or is_environ(value.orelse)
        if isinstance(value, ast.BoolOp):
            return any(is_environ(v) for v in value.values)
        if (isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Constant)
                and value.slice.value == 'environ'):
            return True
        return ((isinstance(value, ast.Attribute) and value.attr == 'environ')
                or (isinstance(value, ast.Name) and value.id in environs)
                or (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                    and value.func.id == 'getattr' and len(value.args) >= 2
                    and isinstance(value.args[1], ast.Constant) and value.args[1].value == 'environ'))

    return any(
        isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and n.value is not None
        and any(isinstance(t, ast.Name) and t.id == name
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target]))
        and is_environ(n.value)
        for n in statements)


def _params(function):
    args = function.args
    return {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg] if a}


def _root_name(node):
    while isinstance(node, (ast.Subscript, ast.Attribute, ast.Starred)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _merged_names(env):
    """Names whose mapping `env` merges in: `**p` in a dict display, `p | q`, a
    `dict(p, **q)` argument, or `p` itself (`kw['env']` counts as `kw`)."""
    found = {_root_name(env)}
    for n in ast.walk(env):
        if isinstance(n, ast.Dict):
            found.update(_root_name(v) for k, v in zip(n.keys, n.values) if k is None)
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr):
            found.update((_root_name(n.left), _root_name(n.right)))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'dict':
            found.update(_root_name(a) for a in n.args)
            found.update(_root_name(k.value) for k in n.keywords if k.arg is None)
    return found - {None}


def _passes_env_through(function, name, call):
    """`call` gets the parameter `name` itself, and the function never writes to
    it, aliases it, or hands it to another call: the caller's drop still holds."""
    return (not any(_writes(function, name)) and not any(_aliases(function, name))
            and not any(_helpers(function, name, call)))


def _params_env_rebuilt(tree, parents, judged):
    """`(function, call)` for every call not judged a child pytest whose `env=`
    comes from a parameter of its function in any way but passing it through: a
    wrapper can re-merge os.environ into the env its caller dropped the key from,
    so it is not judged (apuq #105 CSO N1)."""
    for function in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        params = _params(function)
        for call in ast.walk(function):
            if not isinstance(call, ast.Call) or id(call) in judged:
                continue
            env = next((k.value for k in call.keywords if k.arg == 'env'), None)
            owner = parents[call]
            while not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                owner = parents[owner]
            if env is None or owner is not function or not _merged_names(env) & params:
                continue
            if not (isinstance(env, ast.Name) and _passes_env_through(function, env.id, call)):
                yield function, call


def _pops_plugins(function, name, call):
    """The env `name` passed to `call` has PYTEST_PLUGINS dropped by a statement
    that always runs before the call, nothing writes to `name` after it, no
    alias of it exists, and no helper is handed it after the drop."""
    drops = [s for s in _statements_before(call, function) if _is_drop(s, function, name)]
    if not drops:
        return False
    last = max(d.lineno for d in drops)
    inside = {n for d in drops for n in ast.walk(d)}
    later = [w for w in _writes(function, name) if w.lineno > last and w not in inside]
    later += [h for h in _helpers(function, name, call) if h.lineno > last and h not in inside]
    return not later and not any(_aliases(function, name)) and not _binds_environ(function, name)


def _unjudged_starts(text, tree, judged):
    """Lines where the text names a child-pytest start that lies in no node the
    AST scan judged, outside comments and docstrings."""
    lines = text.splitlines(keepends=True) or ['']
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))

    def offset(row, col_bytes):
        return starts[row - 1] + len(lines[row - 1].encode('utf-8')[:col_bytes].decode('utf-8', 'replace'))

    def span(node):
        return offset(node.lineno, node.col_offset), offset(node.end_lineno, node.end_col_offset)

    seen = [span(n) for n in judged]
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.COMMENT:
            begin = starts[tok.start[0] - 1] + tok.start[1]
            seen.append((begin, begin + len(tok.string)))
    for owner in ast.walk(tree):
        if isinstance(owner, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = owner.body[0] if owner.body else None
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                seen.append(span(first.value))
    return {text.count('\n', 0, m.start()) + 1 for m in STARTS_PYTEST.finditer(text)
            if not any(a <= m.start() < b for a, b in seen)}


def _argv_names(call):
    """The names a judged child `call` reads its argv or `-c` code through: its
    argv argument itself, and the element after a `-c` in an argv literal."""
    argv = [*call.args[:1], *(k.value for k in call.keywords if k.arg == 'args')]
    names = [a for a in argv if isinstance(a, ast.Name)]
    for a in argv:
        if isinstance(a, (ast.List, ast.Tuple)):
            names.extend(e for e in a.elts if isinstance(e, ast.Name))
    return names


def _every_use_judged(node, tree, parents, uses):
    """A judged argv or code node that is a literal in its call, or a value
    assigned to names every load of which (in the scope that assignment binds)
    is a judged call's argv or code. A shared definition judged at one clean
    call does not cover another use (`[*PYTEST, 'x']`, `argv = PYTEST`)."""
    assign = parents.get(node)
    if not (isinstance(assign, ast.Assign) and assign.value is node):
        return True
    names = {t.id for t in assign.targets if isinstance(t, ast.Name)}
    scope = parents.get(assign)
    while scope is not None and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        scope = parents.get(scope)
    scope = scope or tree

    def binds(function):
        return any(isinstance(n, ast.Name) and n.id in names and isinstance(n.ctx, ast.Store)
                   for n in ast.walk(function))

    shadowed = set()
    if scope is tree:  # a function that assigns the name reads its own value
        for f in ast.walk(tree):
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and binds(f):
                shadowed.update(ast.walk(f))
    loads = [n for n in ast.walk(scope) if isinstance(n, ast.Name) and n.id in names
             and isinstance(n.ctx, ast.Load) and n not in shadowed]
    return all(n in uses for n in loads)


def _child_calls(tree, parents):
    """(function, call, nodes) for every call that starts a child pytest the AST
    scan can judge, in the innermost function that makes it."""
    for function in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        function._module = tree
        for call in ast.walk(function):
            nodes = _is_child_pytest(call, function) if isinstance(call, ast.Call) else None
            if not nodes:
                continue
            owner = parents[call]
            while not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                owner = parents[owner]
            if owner is function:  # else judged in the nested function that makes the call
                yield function, call, nodes


def child_pytest_sites(root):
    """`path::function` of every function in a test file (this one included)
    that starts a child pytest the scan judges: the site list other suite-wide
    checks of child runs must cover."""
    sites = set()
    for path in sorted((root / 'tests').rglob('*.py')):
        tree = ast.parse(path.read_text(), str(path))
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        sites.update(f'{path.relative_to(root).as_posix()}::{function.name}'
                     for function, _, _ in _child_calls(tree, parents))
    return sites


# Calls that take the env by position, and its index (None: the last positional argument).
ENV_BY_POSITION = {'execve': 2, 'execvpe': 2, 'spawnve': 3, 'spawnvpe': 3, 'execle': None,
                   'execlpe': None, 'spawnle': None, 'spawnlpe': None, 'Popen': 10, 'run': 10,
                   'call': 10, 'check_call': 10, 'check_output': 10,
                   'posix_spawn': 2, 'posix_spawnp': 2}  # posix_spawn[p]: apuq #109 r2 CSO N4


def _hands_an_env(call):
    """`call` is given an env: by `env=`, by a `**{'env': ...}` literal, or by position to a call
    in ENV_BY_POSITION (apuq #109 CSO N3)."""
    if any(k.arg == 'env' or (k.arg is None and isinstance(k.value, ast.Dict) and any(
            isinstance(key, ast.Constant) and key.value == 'env' for key in k.value.keys))
           for k in call.keywords):
        return True
    name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, 'id', None)
    if name not in ENV_BY_POSITION:
        return False
    index = ENV_BY_POSITION[name]
    return len(call.args) > (index if index is not None else 1)


def env_passing_starts(root):
    """`path::function` of every function in a test file that hands a call an env (see
    _hands_an_env) and is no child-pytest site: starts only the exec failure of
    tests/test_child_failure_hides_env.py reaches, which that file must classify (apuq #108 CSO N2).
    Not seen: an env inside a `**kwargs` mapping or a `*args` sequence built elsewhere."""
    sites = set()
    for path in sorted((root / 'tests').rglob('*.py')):
        tree = ast.parse(path.read_text(), str(path))
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        judged = {id(call) for _, call, _ in _child_calls(tree, parents)}
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and id(call) not in judged
                    and _hands_an_env(call)):
                continue
            owner = parents.get(call)
            while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = parents.get(owner)
            sites.add(f'{path.relative_to(root).as_posix()}::{owner.name if owner else "<module>"}')
    return sites - child_pytest_sites(root)


def child_runs_keeping_outer_plugins(root):
    """Every child pytest started by subprocess, in any test file, whatever it
    does with PYTHONPATH, must drop the outer PYTEST_PLUGINS from its env. A
    child start the scan cannot judge is flagged where its text names it."""
    keeping = []
    for path in sorted((root / 'tests').rglob('*.py')):
        if path.name == Path(__file__).name:
            continue
        text = path.read_text()
        tree = ast.parse(text, str(path))
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        judged, uses = [], set()
        for function, call, nodes in _child_calls(tree, parents):
            judged.extend(nodes)
            uses.update(_argv_names(call))
            env = next((k.value for k in call.keywords if k.arg == 'env'), None)
            site = f'{path.relative_to(root).as_posix()}:{call.lineno}'
            if not (isinstance(env, ast.Name) and _pops_plugins(function, env.id, call)):
                keeping.append(site)
        calls = {id(call) for _, call, _ in _child_calls(tree, parents)}
        keeping.extend(f'{path.relative_to(root).as_posix()}:{call.lineno}'
                       for _, call in _params_env_rebuilt(tree, parents, calls))
        judged = [n for n in judged if _every_use_judged(n, tree, parents, uses)]
        keeping.extend(f'{path.relative_to(root).as_posix()}:{line}'
                       for line in _unjudged_starts(text, tree, judged))
    return sorted(set(keeping))


def test_every_child_pytest_run_drops_the_outer_plugin_list():
    # An outer plugin with report hooks could rewrite what the child's
    # junitxml or output says, so no child run may load it (apuq #98 CSO NIT-1).
    assert child_runs_keeping_outer_plugins(ROOT) == []


def test_the_plugin_scan_flags_a_child_run_that_keeps_the_list(tmp_path):
    # Known-negative for the scan above: a child run without the pop, one with
    # env passed inline, and one that pops only PYTEST_ADDOPTS are all flagged.
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_fake_child.py').write_text(
        'import os, subprocess, sys\n'
        'def test_a():\n'
        "    env = {**os.environ}\n"
        "    env.pop('PYTEST_ADDOPTS', None)\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_b():\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env={**os.environ})\n"
        'def test_c():\n'
        "    env = {**os.environ}\n"
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_d():\n'
        "    drop = ('PYTEST_ADDOPTS', 'PIP_CACHE_DIR')\n"
        "    env = {k: v for k, v in os.environ.items() if k not in drop}\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_e():\n'
        "    env = {k: v for k, v in os.environ.items() if k in ('PYTEST_PLUGINS',)}\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_f():\n'
        "    drop = ('PIP_CACHE_DIR', 'PYTEST_PLUGINS')\n"
        "    env = {k: v for k, v in os.environ.items() if k not in drop}\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_g():\n'
        "    env = {k: v for k, v in os.environ.items() if k not in ('PYTEST_PLUGINS',)}\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n")
    # d (drop list lacks it) and e (keeps ONLY it) are flagged; f and g filter it out.
    assert child_runs_keeping_outer_plugins(tmp_path) == [
        'tests/test_fake_child.py:15', 'tests/test_fake_child.py:18',
        'tests/test_fake_child.py:5', 'tests/test_fake_child.py:7']


def test_the_plugin_scan_sees_every_way_a_child_pytest_starts(tmp_path):
    # Known-negative for the scan (apuq #100 CSO B1, N1, N2): a `-c` child whose
    # code calls pytest.main, an argv or code held in a local name, a drop that
    # does not always run before the call, and a write to env after the drop are
    # all flagged; a correct `-c` child, a drop in a block around the call, and a
    # `-c` child that is not pytest are not.
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_fake_child.py').write_text(
        'import os, subprocess, sys\n'
        'def test_h():\n'
        "    env = {**os.environ}\n"
        "    subprocess.run([sys.executable, '-c', 'import pytest; pytest.main([])'], env=env)\n"
        'def test_i():\n'
        "    code = 'import pytest\\nraise SystemExit(pytest.main([]))'\n"
        "    env = {**os.environ}\n"
        "    subprocess.run([sys.executable, '-c', code, 'x'], env=env)\n"
        'def test_j():\n'
        "    argv = [sys.executable, '-m', 'pytest', 'x']\n"
        "    env = {**os.environ}\n"
        "    subprocess.run(argv, env=env)\n"
        'def test_k(flag):\n'
        "    env = {**os.environ}\n"
        '    if flag:\n'
        "        env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_l():\n'
        "    env = {**os.environ}\n"
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    env['PYTEST_PLUGINS'] = 'p'\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_m(extra):\n'
        "    env = {**os.environ}\n"
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    env.update(**extra)\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_n():\n'
        "    env = {**os.environ}\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        "    env.pop('PYTEST_PLUGINS', None)\n"
        'def test_o():\n'
        "    env = {**os.environ}\n"
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([sys.executable, '-c', f'import pytest; pytest.main([{1}])'], env=env)\n"
        'def test_p(tmp_path):\n'
        '    with open(tmp_path) as f:\n'
        "        env = {**os.environ}\n"
        "        env.pop('PYTEST_PLUGINS', None)\n"
        '        for _ in range(2):\n'
        "            subprocess.run(args=[sys.executable, '-mpytest', 'x'], env=env)\n"
        'def test_q():\n'
        "    subprocess.run([sys.executable, '-c', 'print(1)'], env={**os.environ})\n")
    assert child_runs_keeping_outer_plugins(tmp_path) == sorted(
        f'tests/test_fake_child.py:{n}' for n in (4, 8, 12, 17, 22, 27, 30))


def test_the_plugin_scan_accepts_every_drop_form_and_fails_closed(tmp_path):
    # Known-negative for the scan (apuq #100 r6 CSO NIT-1, NIT-2, NIT-3).
    # NIT-1: a loop pop over a literal or a constant holding the key, `del`, and a
    # prefix filter are correct drops and are not flagged; a loop over a tuple
    # without the key, and a `del` under an `if`, are flagged.
    # NIT-2: a child start the scan cannot judge (argv built by `+`, a starred
    # argv, a reassigned argv, a class attribute, `['pytest', ...]`, a shell
    # string, `-c` code with an alias or `from pytest import main`, pytester, a
    # module-level child) is flagged where its text names it, not passed.
    # NIT-3: an alias of the env, or the env handed to a helper after the drop, is
    # flagged. A comment or a docstring naming `python -m pytest` is not a child.
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_fake_drops.py').write_text(
        '"""Run: python -m pytest -q tests/test_fake_drops.py"""\n'
        'import os, subprocess, sys\n'
        "DROP = ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS')\n"
        'def test_a():\n'
        '    env = dict(os.environ)\n'
        "    for k in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS'):\n"
        '        env.pop(k, None)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)  # -m pytest\n"
        'def test_b():\n'
        '    env = dict(os.environ)\n'
        '    for k in DROP:\n'
        '        env.pop(k, None)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_c():\n'
        '    env = dict(os.environ)\n'
        "    del env['PYTEST_PLUGINS']\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_d():\n'
        "    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTEST_')}\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_e():\n'
        '    env = dict(os.environ)\n'
        "    for k in ('PYTEST_ADDOPTS',):\n"
        '        env.pop(k, None)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_f(flag):\n'
        '    env = dict(os.environ)\n'
        '    if flag:\n'
        "        del env['PYTEST_PLUGINS']\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n")
    (tests / 'test_fake_unseen.py').write_text(
        'import os, subprocess, sys\n'
        "PYTEST = [sys.executable, '-m', 'pytest']\n"
        'def test_g(files):\n'
        '    env = dict(os.environ)\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([sys.executable, '-m', 'pytest'] + files, env=dict(os.environ))\n"
        'def test_h():\n'
        "    subprocess.run([*PYTEST, 'x'], env=dict(os.environ))\n"
        'def test_i():\n'
        "    argv = [sys.executable, '-m', 'pytest', 'x']\n"
        "    argv = [sys.executable, '-m', 'pytest', 'y']\n"
        '    subprocess.run(argv, env=dict(os.environ))\n'
        'class TestJ:\n'
        "    ARGV = [sys.executable, '-m', 'pytest', 'x']\n"
        '    def test_j(self):\n'
        '        subprocess.run(self.ARGV, env=dict(os.environ))\n'
        'def test_k():\n'
        "    subprocess.run(['pytest', 'x'], env=dict(os.environ))\n"
        'def test_l():\n'
        "    subprocess.run('python -m pytest x', shell=True, env=dict(os.environ))\n"
        'def test_m():\n'
        "    subprocess.run([sys.executable, '-c', 'import pytest as p; p.main([])'], env=dict(os.environ))\n"
        'def test_n():\n'
        "    subprocess.run([sys.executable, '-c', 'from pytest import main; main([])'], env=dict(os.environ))\n"
        'def test_o(pytester):\n'
        "    pytester.runpytest_subprocess('x')\n"
        "subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=dict(os.environ))\n")
    (tests / 'test_fake_alias.py').write_text(
        'import os, subprocess, sys\n'
        'def _add(env):\n'
        "    env['PYTEST_PLUGINS'] = 'p'\n"
        'def test_p():\n'
        '    env = dict(os.environ)\n'
        '    e2 = env\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        '    e2.update(os.environ)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_q():\n'
        '    env = dict(os.environ)\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        '    _add(env)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_r():\n'
        '    env = dict(os.environ)\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n")
    found = child_runs_keeping_outer_plugins(tmp_path)
    drops = sorted(s for s in found if 'drops' in s)
    unseen = sorted(s for s in found if 'unseen' in s)
    alias = sorted(s for s in found if 'alias' in s)
    assert drops == sorted(f'tests/test_fake_drops.py:{n}' for n in (25, 30))
    assert unseen == sorted(f'tests/test_fake_unseen.py:{n}' for n in (2, 6, 10, 11, 14, 18, 20, 22, 24, 26, 27))
    assert alias == sorted(f'tests/test_fake_alias.py:{n}' for n in (9, 14))


def test_the_plugin_scan_judges_the_loop_body_and_every_use_of_a_shared_argv(tmp_path):
    # Known-negative for the scan.
    # B1: a drop loop is a drop only when its body is the pop of the loop
    # variable alone: a loop that re-adds the key, hands the env to a helper, or
    # computes the pop's default by a call after the pop is flagged.
    # B2: a shared argv judged at one clean call does not cover its other uses:
    # an unsafe `[*PYTEST, 'x']` child is flagged with or without a clean
    # `subprocess.run(PYTEST, env=env)` beside it; a shared argv whose every use
    # is a clean judged call is not.
    tests = tmp_path / 'tests'
    tests.mkdir()
    loop = (
        'import os, subprocess, sys\n'
        'def _add(env):\n'
        "    env['PYTEST_PLUGINS'] = 'p'\n"
        "DROP = ('PYTEST_PLUGINS', 'PYTEST_ADDOPTS')\n"
        'def test_a():\n'
        '    env = dict(os.environ)\n'
        "    for k in ('PYTEST_PLUGINS',):\n"
        '        env.pop(k, None)\n'
        "        env['PYTEST_PLUGINS'] = 'outer'\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_b():\n'
        '    env = dict(os.environ)\n'
        "    for k in ('PYTEST_PLUGINS',):\n"
        '        env.pop(k, None)\n'
        '        _add(env)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_c():\n'
        '    env = dict(os.environ)\n'
        '    for k in DROP:\n'
        '        env.pop(k, _add(env))\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_d():\n'
        '    env = dict(os.environ)\n'
        '    for env in DROP:\n'
        '        env.pop(env, None)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_e():\n'
        '    env = dict(os.environ)\n'
        '    for k in DROP:\n'
        '        env.pop(k, None)\n'
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n")
    (tests / 'test_fake_loop.py').write_text(loop)
    shared = (
        'import os, subprocess, sys\n'
        "PYTEST = [sys.executable, '-m', 'pytest']\n"
        'def test_f():\n'
        '    env = dict(os.environ)\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        '    subprocess.run(PYTEST, env=env)\n'
        "    subprocess.run([*PYTEST, 'x'], env=dict(os.environ))\n")
    (tests / 'test_fake_shared.py').write_text(shared)
    (tests / 'test_fake_shared_alone.py').write_text(shared.replace('    subprocess.run(PYTEST, env=env)\n', ''))
    (tests / 'test_fake_shared_alias.py').write_text(
        shared.replace("    subprocess.run([*PYTEST, 'x'], env=dict(os.environ))\n",
                       '    argv = PYTEST\n    subprocess.Popen(argv, env=dict(os.environ))\n'))
    (tests / 'test_fake_shared_clean.py').write_text(
        'import os, subprocess, sys\n'
        "PYTEST = [sys.executable, '-m', 'pytest']\n"
        "CODE = 'import pytest; pytest.main([])'\n"
        'def test_g():\n'
        '    env = dict(os.environ)\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        '    subprocess.run(PYTEST, env=env)\n'
        "    subprocess.run([sys.executable, '-c', CODE], env=env)\n"
        'def test_h():\n'
        '    env = dict(os.environ)\n'
        "    del env['PYTEST_PLUGINS']\n"
        '    subprocess.run(PYTEST, env=env)\n'
        "    subprocess.run([sys.executable, '-c', CODE], env=env)\n")
    found = child_runs_keeping_outer_plugins(tmp_path)
    assert sorted(s for s in found if 'loop' in s) == sorted(
        f'tests/test_fake_loop.py:{n}' for n in (10, 16, 21, 26))
    assert sorted(s for s in found if 'shared' in s) == [
        'tests/test_fake_shared.py:2', 'tests/test_fake_shared_alias.py:2',
        'tests/test_fake_shared_alone.py:2']


def test_the_plugin_scan_flags_the_child_starts_it_still_passed(tmp_path):
    # Known-negative for the scan (apuq #105 CSO N1): a `-c` child run by runpy.run_module or by
    # __import__('pytest').main(), the pytest console script by shutil.which or by a path, a wrapper
    # that rebuilds the env it is handed from os.environ, and an env that is os.environ itself, written
    # after the drop, are all flagged; a wrapper that passes its env through untouched, called after a
    # drop, and a dropped os.environ.copy() are not.
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_fake_n1.py').write_text(
        'import os, shutil, subprocess, sys\n'
        'def test_r():\n'
        '    env = {**os.environ}\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        """    subprocess.run([sys.executable, '-c', 'import runpy; runpy.run_module("pytest")'], env=env)\n"""
        'def test_s():\n'
        '    env = {**os.environ}\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        """    subprocess.run([sys.executable, '-c', '__import__("pytest").main()'], env=env)\n"""
        'def test_t():\n'
        '    env = {**os.environ}\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([shutil.which('pytest'), 'x'], env=env)\n"
        'def run(argv, env):\n'
        '    return subprocess.run(argv, env={**os.environ, **env})\n'
        'def test_u():\n'
        '    env = {**os.environ}\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_v():\n'
        '    env = os.environ\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    os.environ['PYTEST_PLUGINS'] = 'p'\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"
        'def test_w():\n'
        '    env = {**os.environ}\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([os.path.dirname(sys.executable) + '/pytest', 'x'], env=env)\n"
        'def passthrough(argv, env):\n'
        '    return subprocess.run(argv, env=env)\n'
        'def test_x():\n'
        '    env = os.environ.copy()\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    passthrough([sys.executable, '-m', 'pytest', 'x'], env=env)\n")
    assert child_runs_keeping_outer_plugins(tmp_path) == sorted(
        f'tests/test_fake_n1.py:{n}' for n in (5, 9, 13, 15, 24, 28))


def test_the_plugin_scan_flags_the_child_starts_and_environ_binds_cso_109_found(tmp_path):
    # Known-negative for the scan (apuq #109 CSO N1, N2): a `-c` child that reaches pytest by
    # importlib.import_module, pytest.console_main, `from pytest import console_main` or
    # _pytest.config.main, the console script by os.path.join or a Path `/`, and an env that is
    # os.environ itself through `from os import environ as E` or getattr(os, 'environ'), written
    # after the drop, are all flagged; a dropped copy of the aliased environ is not.
    tests = tmp_path / 'tests'
    tests.mkdir()
    drop = "    env = {**os.environ}\n    env.pop('PYTEST_PLUGINS', None)\n"
    (tests / 'test_fake_109.py').write_text(
        'import os, subprocess, sys\n'
        'from os import environ as E\n'
        'from pathlib import Path\n'
        'def test_a():\n' + drop +  # 4-7
        """    subprocess.run([sys.executable, '-c', 'import importlib; importlib.import_module("pytest").main()'], env=env)\n"""
        'def test_b():\n' + drop +  # 8-11
        """    subprocess.run([sys.executable, '-c', 'import pytest; pytest.console_main()'], env=env)\n"""
        'def test_c():\n' + drop +  # 12-15
        """    subprocess.run([sys.executable, '-c', 'from pytest import console_main; console_main()'], env=env)\n"""
        'def test_d():\n' + drop +  # 16-19
        """    subprocess.run([sys.executable, '-c', '__import__("_pytest.config").config.main()'], env=env)\n"""
        'def test_e():\n' + drop +  # 20-23
        "    subprocess.run([os.path.join(os.path.dirname(sys.executable), 'pytest'), 'x'], env=env)\n"
        'def test_f():\n' + drop +  # 24-27
        "    subprocess.run([str(Path(sys.executable).parent / 'pytest'), 'x'], env=env)\n"
        'def test_g():\n'  # 28
        '    env = E\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    os.environ['PYTEST_PLUGINS'] = 'p'\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"  # 32
        'def test_h():\n'
        "    env = getattr(os, 'environ')\n"
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    os.environ['PYTEST_PLUGINS'] = 'p'\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n"  # 37
        'def test_i():\n'
        '    env = dict(E)\n'
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n")  # 41: control
    assert child_runs_keeping_outer_plugins(tmp_path) == sorted(
        f'tests/test_fake_109.py:{n}' for n in (7, 11, 15, 19, 23, 27, 32, 37))


def test_the_plugin_scan_flags_the_child_starts_and_environ_binds_cso_109_r2_found(tmp_path):
    # Known-negative for the scan (apuq #109 r2 CSO N2, N3): the console script by Path.joinpath or
    # Path.with_name, and an env that is os.environ itself through a conditional, an `or`, or
    # vars(os)['environ'], written after the drop, are flagged; a dropped copy of either is not.
    tests = tmp_path / 'tests'
    tests.mkdir()
    drop = "    env = {**os.environ}\n    env.pop('PYTEST_PLUGINS', None)\n"
    bind = ("    env.pop('PYTEST_PLUGINS', None)\n"
            "    os.environ['PYTEST_PLUGINS'] = 'p'\n"
            "    subprocess.run([sys.executable, '-m', 'pytest', 'x'], env=env)\n")
    (tests / 'test_fake_109r2.py').write_text(
        'import os, subprocess, sys\n'
        'from pathlib import Path\n'
        'def test_a():\n' + drop +  # 3-6
        "    subprocess.run([str(Path(sys.executable).parent.joinpath('pytest')), 'x'], env=env)\n"
        'def test_b():\n' + drop +  # 7-10
        "    subprocess.run([str(Path(sys.executable).with_name('pytest')), 'x'], env=env)\n"
        'def test_c(flag):\n'  # 11
        '    env = os.environ if flag else {}\n' + bind +  # 12-15
        'def test_d(given):\n'  # 16
        '    env = given or os.environ\n' + bind +  # 17-20
        'def test_e():\n'  # 21
        "    env = vars(os)['environ']\n" + bind +  # 22-25
        'def test_f(flag):\n'  # 26
        '    env = dict(os.environ if flag else {})\n' + bind)  # 27-30: control, a copy
    assert child_runs_keeping_outer_plugins(tmp_path) == sorted(
        f'tests/test_fake_109r2.py:{n}' for n in (6, 10, 15, 20, 25))
