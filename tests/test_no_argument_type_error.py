"""CI check: apuq never raises argparse.ArgumentTypeError.

Since A-T9 N2, _Parser._get_value replaces argparse's invalid-value message with its own capped, redacted one, so an
ArgumentTypeError's own text is never printed. That is only safe while apuq raises none: test_no_raw_caller_echo.py
lists "apuq raises no ArgumentTypeError" as a reason under argparse. This check holds it. It flags, in every apuq/*.py:
ANY reference to the name ArgumentTypeError (a bare name, an attribute, an import, or the string in a getattr) outside
the exception type of an ``except`` clause, so an alias by assignment, a subclass or getattr cannot hide a raise (security-check
r5 N1-r5). Catching one in an ``except`` is not flagged.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "ArgumentTypeError"


def offences(source: str, label: str) -> list[str]:
    """Every reference to the name outside an except clause's exception type."""
    tree = ast.parse(source)
    allowed = {id(n) for h in ast.walk(tree) if isinstance(h, ast.ExceptHandler) and h.type is not None
               for n in ast.walk(h.type)}
    found = []
    for node in ast.walk(tree):
        if id(node) in allowed:
            continue
        if ((isinstance(node, ast.Name) and node.id == NAME) or (isinstance(node, ast.Attribute) and node.attr == NAME)
                or (isinstance(node, ast.Constant) and node.value == NAME)
                or (isinstance(node, (ast.ImportFrom, ast.Import)) and any(NAME in a.name.split(".") for a in node.names))):
            found.append(f"{label}:{node.lineno}: references {NAME}")
    return sorted(set(found))


def test_apuq_raises_no_argument_type_error():
    files = sorted((ROOT / "apuq").rglob("*.py"))
    assert len(files) > 10, files  # the instrument reads the package, not an empty glob
    bad = [o for f in files for o in offences(f.read_text(encoding="utf-8"), str(f.relative_to(ROOT)))]
    assert bad == [], bad


def test_known_negatives_are_flagged():
    assert offences("import argparse\ndef t(v):\n    raise argparse.ArgumentTypeError(f'bad {v}')\n", "s")
    assert offences("from argparse import ArgumentTypeError\n", "s")
    assert offences("from argparse import ArgumentTypeError as E\n", "s")
    assert offences("import argparse\nerr = argparse.ArgumentTypeError('x')\n", "s")
    assert offences("import argparse\nraise argparse.ArgumentTypeError\n", "s")
    # r5 N1-r5: an alias by assignment, a subclass and getattr.
    assert offences("import argparse\nE = argparse.ArgumentTypeError\nraise E('x')\n", "s")
    assert offences("import argparse\nclass Bad(argparse.ArgumentTypeError):\n    pass\n", "s")
    assert offences("import argparse\nraise getattr(argparse, 'ArgumentTypeError')('x')\n", "s")
    # The body of an except clause is not its type: a re-raise from there is flagged.
    assert offences("import argparse\ntry:\n    pass\nexcept ValueError:\n    raise argparse.ArgumentTypeError('x')\n", "s")


def test_known_positives_pass():
    assert offences("import argparse\ntry:\n    pass\nexcept argparse.ArgumentTypeError:\n    pass\n", "s") == []
    assert offences("import argparse\nraise argparse.ArgumentError(None, 'x')\n", "s") == []
    assert offences("import argparse\ntry:\n    pass\nexcept (ValueError, argparse.ArgumentTypeError) as e:\n    pass\n", "s") == []
