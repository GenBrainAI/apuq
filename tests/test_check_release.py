"""tools/check-release.py: stale pre-release wording fails; the goal-state name `in-progress` passes."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_release", ROOT / "tools" / "check-release.py")
check_release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_release)


@pytest.mark.parametrize("text", [
    "`todo`, `in-progress`, `testing` and `blocked` files become goals in `todo`",
    "the assignee claims its in-progress and testing goals again",
    "Spec: [`spec.md`](spec.md). Version: v1.0. See [release notes](CHANGELOG.md).",
])
def test_real_state_names_pass(text):
    assert not check_release.stale_readme(text)


@pytest.mark.parametrize("text", [
    "Spec: [`spec.md`](spec.md). Status: v1 in progress.",   # the wording #18 removed
    "Status: v1 in-progress.",
    "Version: 1.0 in-progress",
    "This is beta software.",
    "A pre-release build.",
    "Work in progress on the HTTP API.",
])
def test_known_negative_stale_wording_fails(text):
    assert check_release.stale_readme(text)


def test_the_readme_at_this_head_passes_and_names_every_open_state():
    readme = (ROOT / "README.md").read_text()
    assert not check_release.stale_readme(readme)
    assert "`todo`, `in-progress`, `testing` and `blocked` files become goals" in readme


def test_known_negative_the_old_regex_rejected_the_state_name():
    import re
    old = re.compile(r'(?i)\bin[ -]progress\b|\bbeta\b|\bpre-release\b')
    assert old.search("`todo`, `in-progress`, `testing` and `blocked` files")  # why #18 rewrote the README


def test_prepare_passes_on_this_tree():
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "check-release.py"), "--prepare"],
                       capture_output=True, text=True)
    out = json.loads(r.stdout)
    diagnostic_ok = r.returncode == 0 and out['result'] == 'pass'
    assert diagnostic_ok, 'release preparation failed'
