"""Shared pytest fixtures."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from spanreed import sleeper_runner
from spanreed import store as store_module
from spanreed.store import StateStore

# The live suite (tests/live/) calls real models and writes to $HOME, so a plain
# `pytest` or `make check` never collects it. `make live` sets SPANREED_LIVE=1.
collect_ignore = [] if os.environ.get("SPANREED_LIVE") == "1" else ["live"]


@pytest.fixture
def state_root(tmp_path: Path) -> Path:
    """A pristine state root under pytest's tmp dir."""
    root = tmp_path / "spanreed-state"
    root.mkdir()
    return root


@pytest.fixture
def store(state_root: Path) -> Iterator[StateStore]:
    """A StateStore bound to a pristine per-test directory."""
    yield StateStore(root=state_root)


@pytest.fixture(autouse=True)
def no_real_tmux(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test launches a real tmux session by accident.

    Mail to a sleeper wakes it, and a wake runs ``tmux new-session``. A test that
    sends to a sleeper would otherwise start a session on the developer's tmux
    server. Tests of waking replace this with their own fake.
    """

    def refuse(*_args: object, **_kwargs: object) -> int:
        raise sleeper_runner.LaunchError("tests do not launch tmux")

    monkeypatch.setattr(sleeper_runner, "_launch_runner", refuse)


@pytest.fixture(autouse=True)
def no_real_claude_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No test reads or writes the developer's Claude Code state.

    ``sleeper create --trust`` writes ``~/.claude.json``, and transcript lookups
    read ``~/.claude/projects``. Both follow ``CLAUDE_CONFIG_DIR``, so it points at
    an empty per-test directory unless a test sets its own.
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config-isolated"))


@pytest.fixture(autouse=True)
def no_default_state_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Fail any test that falls back to the default state root (#150).

    The default is the developer's live bus, ``~/.claude/spanreed``. A test must
    choose its root: the ``store`` fixture, or ``SPANREED_STATE_ROOT`` set from
    ``state_root``. This fixture first points ``SPANREED_STATE_ROOT`` at a trap
    directory, so a test that forgets is redirected rather than writing to the
    live bus, and a child process it starts inherits the trap. It then fails the
    test if either:

    - code in this process resolved ``default_state_root()`` to the trap, even
      only to read it, or even inside a ``try`` that swallows the error, or
    - anything, this process or a child, created the trap directory.

    A test that sets ``SPANREED_STATE_ROOT`` itself replaces the trap and passes.
    """
    trap = tmp_path / "default-state-root-trap"
    monkeypatch.setenv("SPANREED_STATE_ROOT", str(trap))
    resolved: list[Path] = []
    real = store_module.default_state_root

    def guarded() -> Path:
        root = real()
        if root == trap:
            resolved.append(root)
        return root

    # Modules bind the function by name (``from .store import default_state_root``),
    # so every module holding it is patched, test modules included, not only
    # spanreed.store. The module's ``__dict__`` rather than ``getattr`` on it, so
    # a lazy module ``__getattr__`` is never run (sys.modules may also hold None).
    for module in list(sys.modules.values()):
        if getattr(module, "__dict__", {}).get("default_state_root") is real:
            monkeypatch.setattr(module, "default_state_root", guarded)
    yield
    if resolved or trap.exists():
        pytest.fail(
            "this test fell back to the default state root, which outside the "
            "test suite is the live ~/.claude/spanreed; use the store or "
            "state_root fixture, or set SPANREED_STATE_ROOT",
            pytrace=False,
        )
