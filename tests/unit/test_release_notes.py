"""scripts/release_notes.py: the CHANGELOG section a tag's GitHub release gets (#176)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from scripts import release_notes

CHANGELOG = """# Changelog

## 0.3.0

Third.

### Fixes

- a fix

```bash
## not a heading, inside a fence
```

## 0.2.0

Second.

## 0.1.0

First.
- last line
"""


def test_middle_section_stops_at_next_heading() -> None:
    assert release_notes.extract(CHANGELOG, "0.2.0") == "Second.\n"


def test_first_section_keeps_subsections_and_fenced_hash_lines() -> None:
    notes = release_notes.extract(CHANGELOG, "0.3.0")
    assert notes.startswith("Third.\n")
    assert "### Fixes" in notes
    assert "## not a heading, inside a fence" in notes
    assert notes.endswith("```\n")
    assert "Second." not in notes


def test_last_section_runs_to_end_of_file() -> None:
    assert release_notes.extract(CHANGELOG, "0.1.0") == "First.\n- last line\n"


def test_heading_is_not_in_the_notes() -> None:
    assert "## 0.2.0" not in release_notes.extract(CHANGELOG, "0.2.0")


@pytest.mark.parametrize("version", ["0.4.0", "0.2", "0.2.0.1", ""])
def test_missing_version_fails(version: str) -> None:
    with pytest.raises(release_notes.NoSectionError, match="no '## "):
        release_notes.extract(CHANGELOG, version)


def test_empty_section_fails() -> None:
    with pytest.raises(release_notes.NoSectionError, match="empty"):
        release_notes.extract("## 1.0.0\n\n\n## 0.9.0\n\nx\n", "1.0.0")


def test_main_exits_1_with_reason_on_missing_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(CHANGELOG)
    assert release_notes.main(["9.9.9", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no '## 9.9.9' section" in captured.err


def test_main_prints_section(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(CHANGELOG)
    assert release_notes.main(["0.2.0", str(path)]) == 0
    assert capsys.readouterr().out == "Second.\n"


def test_real_changelog_has_current_version() -> None:
    # Runs in the release workflow's `check` job, so a tag whose version has no
    # CHANGELOG section fails before anything publishes, not after PyPI.
    root = Path(__file__).resolve().parents[2]
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    assert release_notes.extract((root / "CHANGELOG.md").read_text(), version).strip()
