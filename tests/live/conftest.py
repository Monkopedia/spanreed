"""Fixtures for the live suite. See ``docs/development.md``, "Live tests"."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.live import harness
from tests.live.harness import REPO, Bus, Tmux, Usage


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Sorted cheapest and least shared first, so a broken setup fails before money is spent.
    order = ["test_conjoin", "test_codex", "test_agy", "test_claude"]
    items.sort(key=lambda i: next((n for n, m in enumerate(order) if m in i.nodeid), 99))


@pytest.fixture(autouse=True, scope="session")
def disposable_home() -> None:
    """The suite writes to HOME, so it runs only where HOME may be thrown away."""
    if os.environ.get("SPANREED_LIVE_DISPOSABLE_HOME") != "1":
        harness.missing(
            "the live suite writes to $HOME (~/.claude, ~/.gemini, ~/.codex, ~/.ssh); run it "
            "with `make live`, which sandboxes HOME, or on a disposable runner with "
            "SPANREED_LIVE_DISPOSABLE_HOME=1"
        )


# The unit suite's autouse fixtures stop tests from starting tmux and point
# CLAUDE_CONFIG_DIR at an empty directory. The live suite needs the real tmux and
# the real Claude Code config (in a disposable HOME), so it overrides both by name.
# `no_default_state_root` is kept: every live test still names its state root.
@pytest.fixture(autouse=True)
def no_real_tmux() -> None:
    return None


@pytest.fixture(autouse=True)
def no_real_claude_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


@pytest.fixture
def tmux() -> Iterator[Tmux]:
    harness.require_cli("tmux")
    t = Tmux()
    yield t
    t.kill_server()


@pytest.fixture
def bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bus:
    monkeypatch.setenv("SPANREED_STATE_ROOT", str(tmp_path / "state"))
    b = Bus(tmp_path / "state")
    b.register_tester()
    return b


# --------------------------------------------------------------------- Claude Code


@pytest.fixture(scope="session")
def claude_home() -> Iterator[Path]:
    """Claude Code in HOME, set up for headless sessions with the spanreed plugin.

    - The API key reaches Claude Code through ``apiKeyHelper`` reading a 0600 file,
      not through the environment: a woken sleeper's environment is an allowlist
      that drops it (architecture.md, "Environment"), and an interactive session
      given ANTHROPIC_API_KEY stops to ask whether to use it.
    - Onboarding is marked done, so the first launch goes straight to the prompt.
    - The spanreed MCP tools are allowed, and sessions run in ``dontAsk`` mode, so
      nothing waits on a permission prompt nobody can answer.
    - The plugin is installed from this checkout, and its commands (``spanreed``,
      ``spanreed-mcp``) resolve to this checkout's venv on PATH.
    """
    harness.require_key("ANTHROPIC_API_KEY")
    claude = harness.require_cli("claude")
    key = harness.key_file("ANTHROPIC_API_KEY")
    config = Path.home() / ".claude"
    config.mkdir(exist_ok=True)
    settings = {
        "apiKeyHelper": f"cat {key}",
        "model": harness.CLAUDE_MODEL,
        "permissions": {"allow": ["mcp__plugin_spanreed_spanreed"]},
        "env": {"DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1"},
    }
    (config / "settings.json").write_text(json.dumps(settings, indent=2))
    state = Path.home() / ".claude.json"
    data: dict[str, Any] = json.loads(state.read_text()) if state.exists() else {}
    data["hasCompletedOnboarding"] = True
    # Claude Code writes this table on its first run; `sleeper create --trust`
    # refuses a file without it, and on a fresh HOME no session has run yet.
    data.setdefault("projects", {})
    state.write_text(json.dumps(data, indent=2))
    env = harness.scrubbed_env()
    for args in (
        ["plugin", "marketplace", "add", str(REPO)],
        ["plugin", "install", "spanreed@spanreed", "--scope", "user"],
    ):
        done = harness.subprocess.run(
            [claude, *args], env=env, capture_output=True, text=True, timeout=120
        )
        assert done.returncode == 0, f"claude {' '.join(args)}: {done.stdout}{done.stderr}"
    yield config
    key.unlink(missing_ok=True)
    total = Usage()
    for transcript in (config / "projects").glob("*/*.jsonl"):
        total.add(harness.claude_usage(transcript))
    harness.record_usage("claude", total)


def trust(folder: Path) -> None:
    """Mark ``folder`` trusted, as accepting Claude Code's dialog does (findings Test 14)."""
    state = Path.home() / ".claude.json"
    data: dict[str, Any] = json.loads(state.read_text()) if state.exists() else {}
    projects: dict[str, Any] = data.setdefault("projects", {})
    projects.setdefault(str(folder), {})["hasTrustDialogAccepted"] = True
    state.write_text(json.dumps(data, indent=2))


# ---------------------------------------------------------------------------- agy


@pytest.fixture(scope="session")
def agy_home() -> Iterator[Path]:
    """agy in HOME with the Gemini provider and the spanreed-agy plugin installed."""
    harness.require_key("GEMINI_API_KEY")
    agy = harness.require_cli("agy")
    key = harness.key_file("GEMINI_API_KEY")
    cli = Path.home() / ".gemini" / "antigravity-cli"
    cli.mkdir(parents=True, exist_ok=True)
    settings = cli / "settings.json"
    data: dict[str, Any] = json.loads(settings.read_text()) if settings.exists() else {}
    data["modelProvider"] = "gemini"
    settings.write_text(json.dumps(data, indent=2))
    # A fresh HOME opens agy at its first-run screens (terms and privacy links, then
    # "Done"), which nothing in a detached pane can answer. agy 1.5.28 records that
    # they were seen here; the same file a person's completed onboarding leaves.
    (cli / "cache").mkdir(exist_ok=True)
    (cli / "cache" / "onboarding.json").write_text(
        json.dumps(
            {
                "consumerOnboardingComplete": True,
                "enterpriseOnboardingComplete": False,
                "onboardingComplete": True,
            }
        )
    )
    env = harness.scrubbed_env(GEMINI_API_KEY=os.environ["GEMINI_API_KEY"])
    done = harness.subprocess.run(
        [agy, "plugin", "install", str(REPO / "plugins" / "spanreed-agy")],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, f"agy plugin install: {done.stdout}{done.stderr}"
    yield key
    key.unlink(missing_ok=True)
    total = Usage(note="inferred from agy's conversation store (undocumented)")
    for db in (cli / "conversations").glob("*.db"):
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
                for (blob,) in conn.execute("select data from gen_metadata"):
                    call = harness.agy_call_usage(blob)
                    if call is not None:
                        total.add(call)
        except sqlite3.Error:
            continue
    harness.record_usage("agy", total)


def agy_trust(folder: Path) -> None:
    settings = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    data = json.loads(settings.read_text())
    data.setdefault("trustedWorkspaces", []).append(str(folder))
    settings.write_text(json.dumps(data, indent=2))


# -------------------------------------------------------------------------- Codex


@pytest.fixture(scope="session")
def codex_home() -> Path:
    """Codex logged in with the API key, under ~/.codex (not under /tmp: codex
    refuses to create its helper binaries in a CODEX_HOME there)."""
    harness.require_key("OPENAI_API_KEY")
    codex = harness.require_cli("codex")
    home = Path.home() / ".codex"
    home.mkdir(exist_ok=True)
    done = harness.subprocess.run(
        [codex, "login", "--with-api-key"],
        input=os.environ["OPENAI_API_KEY"],
        env=harness.scrubbed_env(CODEX_HOME=str(home)),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, f"codex login: {done.stdout}{done.stderr}"
    return home


# ------------------------------------------------------------------------- report


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if not harness.USAGE:
        return
    terminalreporter.section("live suite: model usage")
    report = {}
    for service, u in sorted(harness.USAGE.items()):
        line = (
            f"{service}: {u.turns} turns, {u.calls} model calls; tokens: input {u.input}, "
            f"cached input {u.cached_input}, cache write {u.cache_write}, output {u.output}; "
            f"models {sorted(u.models) or '?'}"
        )
        terminalreporter.write_line(line + (f" ({u.note})" if u.note else ""))
        report[service] = {**u.__dict__, "models": sorted(u.models)}
    directory = harness.artifacts_dir()
    if directory is not None:
        (directory / "usage.json").write_text(json.dumps(report, indent=2))
