"""Print one version's section of CHANGELOG.md, for the GitHub release's notes (#176).

    python scripts/release_notes.py X.Y.Z [CHANGELOG]

The section is everything after the `## X.Y.Z` heading up to the next `## `
heading or the end of the file, with the heading itself left out (the release's
title carries the version) and blank lines trimmed from both ends. Lines inside
fenced code blocks are never taken as headings. Exits 1, saying why on stderr, if
there is no section for the version or it is empty.
"""

from __future__ import annotations

import sys
from pathlib import Path

DEFAULT_CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"


class NoSectionError(Exception):
    pass


def extract(text: str, version: str) -> str:
    lines = text.splitlines()
    start: int | None = None
    end = len(lines)
    fence: str | None = None
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            continue
        if not line.startswith("## "):
            continue
        if start is not None:
            end = i
            break
        if line[3:].strip() == version:
            start = i + 1
    if start is None:
        raise NoSectionError(f"CHANGELOG has no '## {version}' section")
    body = "\n".join(lines[start:end]).strip("\n")
    if not body.strip():
        raise NoSectionError(f"CHANGELOG's '## {version}' section is empty")
    return body + "\n"


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        print("usage: release_notes.py X.Y.Z [CHANGELOG]", file=sys.stderr)
        return 2
    path = Path(argv[1]) if len(argv) == 2 else DEFAULT_CHANGELOG
    try:
        sys.stdout.write(extract(path.read_text(encoding="utf-8"), argv[0]))
    except NoSectionError as e:
        print(f"release_notes: {path}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
