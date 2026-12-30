"""Current 1.3.0 release metadata and preserved historical migration guidance.

1.3.0 adds the local server, batches and worker identities after the queue protocols of 1.2.0. All published versions
agree, backup guidance remains explicit, and the release checker rejects drift.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import apuq
from apuq.http import create_app

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.3.0"


def test_every_version_string_is_1_3_0(tmp_path):
    assert tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"] == VERSION
    assert apuq.__version__ == VERSION
    assert yaml.safe_load((ROOT / "docs" / "api" / "openapi.yaml").read_text())["info"]["version"] == VERSION
    app = create_app(str(tmp_path / "q.db"), {hashlib.sha256(b"t").hexdigest(): "o"})
    assert TestClient(app).get("/openapi.json").json()["info"]["version"] == VERSION


def test_changelog_keeps_1_1_0_migration_guidance():
    text = (ROOT / "CHANGELOG.md").read_text()
    heads = re.findall(r"^## (.+)$", text, re.M)
    # "## Unreleased" (test_changelog_schema.py) holds merged-but-unreleased work; it is no release.
    releases = [h for h in heads if h != "Unreleased"]
    assert releases[:4] == [VERSION, "1.2.0", "1.1.0", "1.0.0"], heads
    section = text.split("## 1.1.0\n", 1)[1].split("\n## ", 1)[0]
    assert "`result`" in section
    assert "back up" in section.lower() and "rollback is not possible" in section.lower()
    assert "apuq#25" not in "\n".join(h for h in heads)          # no "Unreleased (with apuq#25)" left


def test_changelog_1_2_0_names_protocol_and_migration():
    text = (ROOT / "CHANGELOG.md").read_text()
    section = text.split("## 1.2.0\n", 1)[1].split("\n## ", 1)[0]
    assert "`protocol`" in section
    assert "back up" in section.lower() and "rollback is not possible" in section.lower()


def test_changelog_1_3_0_names_its_migration():
    text = (ROOT / "CHANGELOG.md").read_text()
    section = text.split("## 1.3.0\n", 1)[1].split("\n## ", 1)[0]
    assert "`Goal.source`" in section and "`apuq server start" in section
    assert "back up" in section.lower() and "rollback is not possible" in section.lower()


def test_readme_names_this_version():
    readme = (ROOT / "README.md").read_text()
    assert "Version: v1.3." in readme


def run_check(*extra):
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "check-release.py"), "--prepare", *extra],
                       capture_output=True, text=True)
    return r.returncode, json.loads(r.stdout)


def test_release_check_reads_the_version_from_pyproject():
    rc, out = run_check()
    diagnostic_ok = rc == 0 and out['result'] == 'pass'
    assert diagnostic_ok, 'release preparation failed'
    diagnostic_ok = out.get('version') == VERSION
    assert diagnostic_ok, 'release version mismatch'


def test_known_negative_a_changelog_without_the_version_fails(tmp_path):
    for name in ("pyproject.toml", "README.md"):
        (tmp_path / name).write_text((ROOT / name).read_text())
    (tmp_path / "CHANGELOG.md").write_text((ROOT / "CHANGELOG.md").read_text().replace(f"## {VERSION}", "## 9.9.9"))
    rc, out = run_check("--repo", str(tmp_path))
    diagnostic_ok = rc == 1 and out['checks']['release_notes'] is False
    assert diagnostic_ok, 'missing release notes not detected'


@pytest.mark.parametrize("removed", ["`result`", "back up", "rollback is not possible"])
def test_historic_release_guard_detects_missing_guidance(tmp_path, monkeypatch, removed):
    text = (ROOT / "CHANGELOG.md").read_text()
    before, historic = text.split("## 1.1.0\n", 1)
    section, after = historic.split("\n## ", 1)
    assert removed in section
    (tmp_path / "CHANGELOG.md").write_text(before + "## 1.1.0\n" + re.sub(re.escape(removed), "REMOVED", section, flags=re.I) + "\n## " + after)
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    with pytest.raises(AssertionError):
        test_changelog_keeps_1_1_0_migration_guidance()
