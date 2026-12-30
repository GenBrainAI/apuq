"""G061: a clean `pip install -e '.[test]'` must be enough to run the suite.

APUQ main 7bd1d8e was release-ready except that 6 tests in tests/test_kind_runner.py failed in a clean venv with
"missing prerequisite: jsonschema": tools/m5-kind-check.py runs tools/check-aws.py, which imports jsonschema, and no
extra declared it. This test reads every third-party import in tests/ and in the tools/ scripts the tests run (AST,
nothing imported), and requires each to be a runtime dependency or in the [test] extra. An import that the tests guard
with pytest.importorskip (today only mcp) may instead be declared in another extra.
"""
import ast
from pathlib import Path
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
DISTRIBUTION = {'yaml': 'pyyaml', '_pytest': 'pytest'}  # import name -> distribution name, where they differ (pytest ships _pytest)


def requirement_names(requirements):
    """Normalized distribution names from PEP 508 strings ("pytest>=8" -> "pytest")."""
    names = set()
    for requirement in requirements:
        name = requirement.split(';')[0]
        for stop in '<>=!~[ (@':
            name = name.split(stop)[0]
        names.add(name.strip().lower().replace('_', '-'))
    return names


def third_party_imports(roots):
    """{import name: [files]} for absolute imports that are neither stdlib nor this repo's own modules."""
    files = [f for root in roots for f in (sorted(root.rglob('*.py')) if root.is_dir() else [root])]
    local = {f.stem for f in files} | {'apuq'}
    found = {}
    for f in files:
        for node in ast.walk(ast.parse(f.read_text(encoding='utf-8'))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split('.')[0]
                if top not in sys.stdlib_module_names and top not in local:
                    found.setdefault(top, []).append(str(f.relative_to(f.parents[1])))
    return found


def guarded_optionals(root):
    """Names the tests import only behind pytest.importorskip("<name>")."""
    names = set()
    for f in root.rglob('*.py'):
        for node in ast.walk(ast.parse(f.read_text(encoding='utf-8'))):
            if (isinstance(node, ast.Call) and getattr(node.func, 'attr', None) == 'importorskip'
                    and node.args and isinstance(node.args[0], ast.Constant)):
                names.add(node.args[0].value)
    return names


def undeclared(root):
    project = tomllib.loads((root / 'pyproject.toml').read_text())['project']
    extras = project.get('optional-dependencies', {})
    required = requirement_names(project.get('dependencies', [])) | requirement_names(extras.get('test', []))
    elsewhere = requirement_names(r for name, reqs in extras.items() if name != 'test' for r in reqs)
    optional = guarded_optionals(root / 'tests')
    missing = {}
    for name, files in third_party_imports([root / 'tests', root / 'tools']).items():
        dist = DISTRIBUTION.get(name, name).lower().replace('_', '-')
        if dist in required or (name in optional and dist in elsewhere):
            continue
        missing[name] = sorted(set(files))
    return missing


def test_the_test_extra_declares_every_test_time_import():
    assert undeclared(ROOT) == {}, 'add these to [project.optional-dependencies] test in pyproject.toml'


def test_an_undeclared_import_is_caught(tmp_path):
    # Known-negative: the same check flags an import nobody declares, in tests/ and in tools/.
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tools').mkdir()
    (tmp_path / 'pyproject.toml').write_text('[project]\nname = "x"\ndependencies = ["fastapi"]\n'
                                             '[project.optional-dependencies]\ntest = ["pytest>=8"]\nmcp = ["mcp"]\n')
    (tmp_path / 'tests' / 'test_a.py').write_text('import pytest\nimport fastapi\npytest.importorskip("mcp")\nimport mcp\n')
    assert undeclared(tmp_path) == {}
    (tmp_path / 'tools' / 'helper.py').write_text('import jsonschema\nimport yaml\n')
    assert set(undeclared(tmp_path)) == {'jsonschema', 'yaml'}


def test_the_test_extra_carries_mcp():
    # Maintainer Mac run: a clean `pip install -e '.[test]'` left 4 tests failing with
    # ModuleNotFoundError: mcp, because tests/test_response_bodies.py imports apuq.mcp_server without a guard.
    # The mcp extra alone does not cover that install, so the test extra must carry mcp itself.
    extras = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['optional-dependencies']
    assert 'mcp' in requirement_names(extras.get('test', [])), 'add "mcp>=1.26,<2" to the test extra'
