"""Real Claude Code sessions on the bus (#157).

Each session is a real interactive ``claude`` in a detached tmux pane, with the
spanreed plugin installed from this checkout. Nothing is typed into a pane: every
turn is started by bus mail reaching the session through the plugin's inbox
Monitor, which is the path under test. One model turn per message, on the
cheapest model (``harness.CLAUDE_MODEL``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.live import harness
from tests.live.conftest import trust
from tests.live.harness import Bus, Tmux

pytestmark = pytest.mark.usefixtures("claude_home")

REPLY_TIMEOUT = 180


def ask_for(word: str) -> str:
    return f"Live test: please reply to this message with exactly the word {word}."


def test_a_session_registers_is_woken_by_mail_and_replies(
    bus: Bus, tmux: Tmux, tmp_path: Path
) -> None:
    """SessionStart registers the session; mail to the idle session wakes it
    through the Monitor; it replies with send_message, threaded."""
    work = tmp_path / "work"
    work.mkdir()
    trust(work)
    agent = "agent-live-claude"
    tmux.new(
        "live-claude",
        f"claude --permission-mode dontAsk --model {harness.CLAUDE_MODEL}",
        work,
        {"SPANREED_STATE_ROOT": str(bus.root), "SPANREED_AGENT_NAME": "live-claude"},
    )
    try:
        harness.wait_for(f"{agent} to register (SessionStart)", lambda: bus.agent_live(agent), 90)
        harness.wait_for(
            "the inbox Monitor to start",
            lambda: "monitor" in tmux.capture("live-claude"),
            60,
        )
        word = harness.token()
        msg_id = bus.send(agent, ask_for(word))
        reply = bus.reply_to(msg_id, REPLY_TIMEOUT, containing=word)
        assert reply.from_agent == agent
    finally:
        harness.keep("claude-session.pane.txt", tmux.capture("live-claude"))


def sleeper_state(bus: Bus, name: str) -> str | None:
    record = bus.store.sleepers.read(name)
    return None if record is None else record.state


def test_a_sleeper_wakes_on_mail_replies_sleeps_and_resumes(
    bus: Bus, tmux: Tmux, tmp_path: Path
) -> None:
    """create --trust; mail wakes it and it replies; `sleeper sleep` puts it to
    sleep with the message read; more mail resumes the same conversation, and the
    idle timeout puts it to sleep again; `retire` removes it."""
    work = tmp_path / "sleeper"
    work.mkdir()
    name = "live-sleeper"
    agent = f"agent-{name}"
    bus.spanreed(
        "sleeper",
        "create",
        "--name",
        name,
        "--cwd",
        str(work),
        "--permission-mode",
        "dontAsk",
        "--model",
        harness.CLAUDE_MODEL,
        "--idle-timeout",
        "20s",
        "--trust",
    )
    assert sleeper_state(bus, name) == "asleep"
    try:
        first = harness.token()
        msg_id = bus.send(agent, ask_for(first))
        bus.reply_to(msg_id, REPLY_TIMEOUT, containing=first)
        record = bus.store.sleepers.read(name)
        assert record is not None and record.state == "awake", record
        session_id = record.session_id

        bus.spanreed("sleeper", "sleep", name)
        harness.wait_for(
            "`sleeper sleep` to put it to sleep", lambda: sleeper_state(bus, name) == "asleep", 90
        )
        record = bus.store.sleepers.read(name)
        assert record is not None and record.read_through.msg_id == msg_id, record

        second = harness.token()
        msg_id = bus.send(agent, ask_for(second))
        bus.reply_to(msg_id, REPLY_TIMEOUT, containing=second)
        record = bus.store.sleepers.read(name)
        assert record is not None and record.session_id == session_id
        assert record.generation >= 2, "the second message should have been a second wake"

        harness.wait_for(
            "the idle timeout to put it to sleep", lambda: sleeper_state(bus, name) == "asleep", 120
        )
        record = bus.store.sleepers.read(name)
        assert record is not None and record.read_through.msg_id == msg_id, record
    finally:
        listing = bus.spanreed("sleeper", "list", check=False)
        harness.keep("sleeper-list.txt", listing.stdout + listing.stderr)
        bus.spanreed("sleeper", "retire", name, check=False)
    assert bus.store.sleepers.read(name) is None
