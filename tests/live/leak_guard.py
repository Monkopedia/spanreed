"""Fail if a model key appears in any file under the given directories (#157).

    python tests/live/leak_guard.py DIR [DIR ...]

Looks for the values of ANTHROPIC_API_KEY, GEMINI_API_KEY and OPENAI_API_KEY,
when set, and for anything shaped like one of those keys. Reports the file, the
line and which kind matched, never the matched text. Exits 1 on a find, 0
otherwise; a directory that does not exist is skipped.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

KEY_VARS = ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY")

SHAPES = {
    "an Anthropic key": re.compile(rb"sk-ant-[A-Za-z0-9_-]{16,}"),
    # Not preceded by a word character, so "task-..." and "disk-..." do not match.
    "an OpenAI key": re.compile(
        rb"(?<![A-Za-z0-9_-])sk-(?!ant-)(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}"
    ),
    "a Google API key": re.compile(rb"AIza[0-9A-Za-z_-]{30,}"),
}


def files(roots: Iterable[Path]) -> Iterator[Path]:
    for root in roots:
        if root.is_file():
            yield root
        elif root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    yield path


def scan(roots: Iterable[Path], secrets: dict[str, str]) -> list[str]:
    """One line per finding: ``<file>:<line>: <what matched>``."""
    values = {name: value.encode() for name, value in secrets.items() if len(value) >= 8}
    found: list[str] = []
    for path in files(roots):
        try:
            data = path.read_bytes()
        except OSError as exc:
            found.append(f"{path}: unreadable, so not checked ({exc.strerror})")
            continue
        for number, line in enumerate(data.splitlines(), start=1):
            for name, value in values.items():
                if value in line:
                    found.append(f"{path}:{number}: the value of {name}")
            for what, shape in SHAPES.items():
                if shape.search(line):
                    found.append(f"{path}:{number}: something shaped like {what}")
    return found


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    secrets = {name: os.environ[name] for name in KEY_VARS if os.environ.get(name)}
    found = scan([Path(a) for a in argv], secrets)
    for line in found:
        print(f"LEAK: {line}")
    if found:
        print(f"{len(found)} finding(s); nothing should be uploaded.", file=sys.stderr)
        return 1
    print(f"no key found under {', '.join(argv)} ({len(secrets)} key value(s) checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
