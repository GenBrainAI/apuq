"""G088 CSO NIT 4: the README must not call the merged G088 tools candidates."""
from pathlib import Path

README = Path(__file__).resolve().parents[1] / "README.md"


def test_g088_readme_status_is_not_candidate():
    text = README.read_text(encoding="utf-8")
    heading = next((line for line in text.splitlines() if "### Work-cycle tools" in line), None)
    assert heading is not None, "README has no ### Work-cycle tools heading"
    assert "candidate" not in heading and "pending peer" not in heading, heading
