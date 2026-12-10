"""Tests for the spanreed CLI.

Calls ``cli.main(argv)`` with stdout captured. State root is per-test via the
``SPANREED_STATE_ROOT`` env var (so each test gets a pristine bus).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spanreed import cli
from spanreed.identity import derive_agent_identity
from spanreed.protocol import Agent, PeerLink
from spanreed.store import StateStore, pid_start_time


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, state_root: Path, tmp_path: Path) -> Iterator[Path]:
    """Bind CLI to a per-test state root and a per-test cwd for identity derivation."""
    monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
    monkeypatch.delenv("SPANREED_AGENT_NAME", raising=False)
    # Inherited from the real session when the suite is run inside Claude Code.
    # Left set, it would make identity resolution depend on the developer's
    # machine; tests that care set it themselves.
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    session_cwd = tmp_path / "session-cwd"
    session_cwd.mkdir()
    monkeypatch.chdir(session_cwd)
    yield session_cwd


def _register_peer(agent_id: str) -> None:
    """Put a recipient on the registry so ``send`` accepts it (state root via env).

    ``send_message`` now rejects unregistered recipients to stop messages being
    silently dropped into an inbox no one reads.
    """
    StateStore().register_agent(
        name=agent_id, working_dir="/tmp", pid=os.getpid(), agent_id=agent_id
    )


def _dead_pid() -> int:
    """Spawn-and-reap a subprocess to get a PID guaranteed not in use."""
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str]:
    rc = cli.main(argv)
    return rc, capsys.readouterr().out


# ---------------------------------------------------------------- identity


class TestIdentity:
    def test_agent_id_is_deterministic(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc1, out1 = _run(capsys, ["agent-id"])
        rc2, out2 = _run(capsys, ["agent-id"])
        assert rc1 == rc2 == 0
        assert out1.strip() == out2.strip()
        assert out1.startswith("agent-")

    def test_agent_id_changes_with_cwd(
        self,
        monkeypatch: pytest.MonkeyPatch,
        cli_env: Path,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        _, out1 = _run(capsys, ["agent-id"])
        other = tmp_path / "elsewhere"
        other.mkdir()
        monkeypatch.chdir(other)
        _, out2 = _run(capsys, ["agent-id"])
        assert out1.strip() != out2.strip()

    def test_env_var_overrides_identity(
        self,
        monkeypatch: pytest.MonkeyPatch,
        cli_env: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("SPANREED_AGENT_NAME", "alice")
        _, out = _run(capsys, ["agent-id"])
        assert out.strip() == "agent-alice"


# ---------------------------------------------------------------- register/list/deregister


class TestRegistry:
    def test_register_outputs_agent_json(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out = _run(capsys, ["register"])
        assert rc == 0
        agent = json.loads(out)
        assert agent["agent_id"].startswith("agent-")
        assert agent["working_dir"] == str(cli_env)

    def test_register_with_explicit_name_and_id(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out = _run(capsys, ["register", "--agent-id", "agent-fixed", "--name", "alice"])
        assert rc == 0
        agent = json.loads(out)
        assert agent["agent_id"] == "agent-fixed"
        assert agent["name"] == "alice"

    def test_register_then_list(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(capsys, ["register"])
        rc, out = _run(capsys, ["list", "--json"])
        assert rc == 0
        agents = json.loads(out)
        assert len(agents) == 1
        assert agents[0]["working_dir"] == str(cli_env)

    def test_deregister_removes_from_list(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, reg_out = _run(capsys, ["register"])
        agent_id = json.loads(reg_out)["agent_id"]
        rc, _ = _run(capsys, ["deregister", agent_id])
        assert rc == 0
        _, list_out = _run(capsys, ["list", "--json"])
        assert json.loads(list_out) == []

    def test_register_uses_ppid_by_default(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out = _run(capsys, ["register"])
        agent = json.loads(out)
        assert agent["pid"] == os.getppid()

    def test_register_uses_explicit_pid(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out = _run(capsys, ["register", "--pid", "12345"])
        agent = json.loads(out)
        assert agent["pid"] == 12345


# ---------------------------------------------------------------- send/recv


class TestMessages:
    def test_send_outputs_message_json(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _register_peer("agent-B")
        rc, out = _run(
            capsys,
            ["send", "--from", "agent-A", "--to", "agent-B", "--body", "hello"],
        )
        assert rc == 0
        msg = json.loads(out)
        assert msg["body"] == "hello"
        assert msg["from_agent"] == "agent-A"
        assert msg["to_agent"] == "agent-B"

    def test_send_then_recv_round_trip(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _register_peer("agent-B")
        _run(
            capsys,
            ["send", "--from", "agent-A", "--to", "agent-B", "--body", "one"],
        )
        _run(
            capsys,
            ["send", "--from", "agent-A", "--to", "agent-B", "--body", "two"],
        )
        rc, out = _run(capsys, ["recv", "agent-B"])
        assert rc == 0
        msgs = json.loads(out)
        bodies = [m["body"] for m in msgs]
        assert bodies == ["one", "two"]

    def test_send_default_from_uses_session_identity(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _register_peer("agent-B")
        _, id_out = _run(capsys, ["agent-id"])
        my_id = id_out.strip()
        _run(capsys, ["send", "--to", "agent-B", "--body", "hi"])
        _, recv_out = _run(capsys, ["recv", "agent-B"])
        msgs = json.loads(recv_out)
        assert msgs[0]["from_agent"] == my_id

    def test_send_with_in_reply_to(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _register_peer("agent-B")
        rc, out = _run(
            capsys,
            [
                "send",
                "--from",
                "agent-A",
                "--to",
                "agent-B",
                "--body",
                "pong",
                "--in-reply-to",
                "msg-1",
            ],
        )
        assert rc == 0
        msg = json.loads(out)
        assert msg["in_reply_to"] == "msg-1"

    def test_recv_with_since(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _register_peer("agent-B")
        _, m1_out = _run(
            capsys,
            ["send", "--from", "agent-A", "--to", "agent-B", "--body", "one"],
        )
        _run(
            capsys,
            ["send", "--from", "agent-A", "--to", "agent-B", "--body", "two"],
        )
        m1_id = json.loads(m1_out)["msg_id"]
        _, recv_out = _run(capsys, ["recv", "agent-B", "--since", m1_id])
        msgs = json.loads(recv_out)
        bodies = [m["body"] for m in msgs]
        assert bodies == ["two"]


# ---------------------------------------------------------------- inbox-path


class TestInboxPath:
    def test_inbox_path_for_agent_id(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out = _run(capsys, ["inbox-path", "agent-alice"])
        assert rc == 0
        assert out.strip().endswith("/inboxes/agent-alice.jsonl")


# ---------------------------------------------------------------- session-start


class TestSessionStart:
    def test_session_start_registers_and_emits_hook_json(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out = _run(capsys, ["session-start"])
        assert rc == 0
        payload = json.loads(out)
        hook = payload["hookSpecificOutput"]
        assert hook["hookEventName"] == "SessionStart"
        context = hook["additionalContext"]
        assert "Spanreed inter-agent message bus" in context
        # The agent should also now appear in the registry.
        _, list_out = _run(capsys, ["list", "--json"])
        agents = json.loads(list_out)
        assert any(a["working_dir"] == str(cli_env) for a in agents)

    def test_session_start_tightens_state_an_older_spanreed_left_loose(
        self, cli_env: Path, state_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # #18: an inbox written by a pre-#18 spanreed, for a session that will
        # never write again, would otherwise stay 0644 forever.
        old = state_root / "inboxes" / "agent-gone.jsonl"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("history\n")
        old.chmod(0o644)
        state_root.chmod(0o755)
        rc, _ = _run(capsys, ["session-start"])
        assert rc == 0
        assert oct(old.stat().st_mode & 0o777) == "0o600"
        assert oct(state_root.stat().st_mode & 0o777) == "0o700"

    def test_session_start_context_includes_identity(
        self,
        monkeypatch: pytest.MonkeyPatch,
        cli_env: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("SPANREED_AGENT_NAME", "alice")
        rc, out = _run(capsys, ["session-start"])
        assert rc == 0
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert "agent-alice" in context
        assert "alice" in context

    def test_session_start_mentions_focus_capabilities(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out = _run(capsys, ["session-start"])
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert "set_focus" in context
        assert "request_focus_update" in context
        assert "FOCUS_UPDATE_REQUEST" in context

    def test_session_start_writes_disposition_policy_file(
        self, cli_env: Path, state_root: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, _ = _run(capsys, ["session-start"])
        assert rc == 0
        policy = (state_root / "disposition-policy.md").read_text()
        # The terse Monitor description points here; the full rules must live in it.
        assert "recv_messages" in policy
        assert "FOCUS_UPDATE_REQUEST" in policy
        assert "PushNotification" in policy

    def test_inbox_watch_writes_disposition_policy_file(
        self, cli_env: Path, state_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Monitor command must ensure the file it points agents at exists,
        even if session-start never ran. inbox-watch execs tail, so stub execvp."""
        policy_file = state_root / "disposition-policy.md"
        assert not policy_file.exists()  # session-start did not run in this test

        captured: list[list[str]] = []

        def fake_execvp(_file: str, args: list[str]) -> None:
            captured.append(args)

        monkeypatch.setattr(cli.os, "execvp", fake_execvp)
        cli.main(["inbox-watch"])
        assert policy_file.read_text()  # written before exec
        assert captured and captured[0][0] == "tail"


# ---------------------------------------------------------------- focus


class TestFocus:
    def test_focus_show_when_unset_prints_nothing(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        rc, out = _run(capsys, ["focus"])
        assert rc == 0
        assert out.strip() == ""

    def test_focus_set_then_show(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(capsys, ["register"])
        rc, _ = _run(capsys, ["focus", "implementing auth refactor"])
        assert rc == 0
        _, out = _run(capsys, ["focus"])
        assert out.strip() == "implementing auth refactor"

    def test_focus_clear(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(capsys, ["register"])
        _run(capsys, ["focus", "the focus"])
        rc, _ = _run(capsys, ["focus", "--clear"])
        assert rc == 0
        _, out = _run(capsys, ["focus"])
        assert out.strip() == ""

    def test_focus_appears_in_list_output(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        _run(capsys, ["focus", "the focus"])
        _, out = _run(capsys, ["list", "--json"])
        agents = json.loads(out)
        assert agents[0]["focus"] == "the focus"

    def test_focus_set_auto_registers_if_missing(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Calling `focus` before `register` shouldn't fail — it auto-registers."""
        rc, _ = _run(capsys, ["focus", "initial focus"])
        assert rc == 0
        _, out = _run(capsys, ["list", "--json"])
        agents = json.loads(out)
        assert len(agents) == 1
        assert agents[0]["focus"] == "initial focus"

    def test_focus_preserved_across_session_start(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Re-running session-start (as the hook does on restart) preserves focus."""
        _run(capsys, ["session-start"])
        _run(capsys, ["focus", "the focus"])
        # Simulate session restart by re-running session-start.
        _run(capsys, ["session-start"])
        _, out = _run(capsys, ["focus"])
        assert out.strip() == "the focus"


# ---------------------------------------------------------------- status


class TestStatus:
    def test_status_set_then_show(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(capsys, ["register"])
        rc, _ = _run(capsys, ["status", "working"])
        assert rc == 0
        _, out = _run(capsys, ["status"])
        assert out.strip() == "working"

    def test_status_appears_in_list(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        _run(capsys, ["status", "blocked"])
        _, out = _run(capsys, ["list", "--json"])
        assert json.loads(out)[0]["status"] == "blocked"

    def test_status_auto_registers_if_missing(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, _ = _run(capsys, ["status", "needs_input"])
        assert rc == 0
        _, out = _run(capsys, ["list", "--json"])
        assert json.loads(out)[0]["status"] == "needs_input"

    def test_status_rejects_invalid_level(self, cli_env: Path) -> None:
        # argparse choices → SystemExit(2) on an unknown level.
        with pytest.raises(SystemExit):
            cli.main(["status", "bogus"])

    def test_status_reset_across_session_start(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Unlike focus, status is reset when the SessionStart hook re-runs."""
        _run(capsys, ["session-start"])
        _run(capsys, ["status", "blocked"])
        _run(capsys, ["session-start"])
        _, out = _run(capsys, ["status"])
        assert out.strip() == ""


class TestStatusTracking:
    def test_default_off_and_toggle(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _, out = _run(capsys, ["status-tracking"])
        assert out.strip() == "off"
        _run(capsys, ["status-tracking", "on"])
        _, out = _run(capsys, ["status-tracking"])
        assert out.strip() == "on"

    def test_instruction_gated_by_flag(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Off: session-start context must NOT carry the status instruction.
        _, out = _run(capsys, ["session-start"])
        ctx_off = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert "set_status" not in ctx_off

        # On: it must appear.
        _run(capsys, ["status-tracking", "on"])
        _, out = _run(capsys, ["session-start"])
        ctx_on = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert "set_status" in ctx_on
        assert len(ctx_on) > len(ctx_off)


# ---------------------------------------------------------------- name


class TestName:
    def test_name_show_when_registered(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        rc, out = _run(capsys, ["name"])
        assert rc == 0
        assert out.strip() == cli_env.name  # basename of the session cwd

    def test_name_set_then_show(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(capsys, ["register"])
        rc, _ = _run(capsys, ["name", "main-coordinator"])
        assert rc == 0
        _, out = _run(capsys, ["name"])
        assert out.strip() == "main-coordinator"

    def test_name_appears_in_list_output(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        _run(capsys, ["name", "main-coordinator"])
        _, out = _run(capsys, ["list", "--json"])
        agents = json.loads(out)
        assert agents[0]["name"] == "main-coordinator"

    def test_name_preserved_across_session_start(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Re-running session-start preserves a manual rename."""
        _run(capsys, ["session-start"])
        _run(capsys, ["name", "renamed"])
        _run(capsys, ["session-start"])
        _, out = _run(capsys, ["name"])
        assert out.strip() == "renamed"

    def test_name_set_auto_registers_if_missing(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, _ = _run(capsys, ["name", "fresh-name"])
        assert rc == 0
        _, out = _run(capsys, ["list", "--json"])
        agents = json.loads(out)
        assert len(agents) == 1
        assert agents[0]["name"] == "fresh-name"


# ---------------------------------------------------------------- activity log


class TestActivityLog:
    def test_activity_log_defaults_off(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out = _run(capsys, ["activity-log"])
        assert rc == 0
        assert out.strip() == "off"

    def test_activity_log_toggle(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(capsys, ["activity-log", "on"])
        _, out = _run(capsys, ["activity-log"])
        assert out.strip() == "on"
        _run(capsys, ["activity-log", "off"])
        _, out = _run(capsys, ["activity-log"])
        assert out.strip() == "off"

    def test_log_empty_when_no_activity(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, out = _run(capsys, ["log"])
        assert rc == 0
        assert out.strip() == ""

    def test_log_dumps_jsonl_when_enabled(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["activity-log", "on"])
        _run(capsys, ["focus", "vim-scroll cluster"])
        _run(capsys, ["status", "blocked"])
        rc, out = _run(capsys, ["log"])
        assert rc == 0
        records = [json.loads(line) for line in out.splitlines() if line.strip()]
        kinds = [(r["kind"], r["value"]) for r in records]
        assert ("focus", "vim-scroll cluster") in kinds
        assert ("status", "blocked") in kinds

    def test_log_filters_by_agent(self, cli_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _run(capsys, ["activity-log", "on"])
        _run(capsys, ["focus", "mine"])
        _, id_out = _run(capsys, ["agent-id"])
        my_id = id_out.strip()
        _, out = _run(capsys, ["log", "--agent", my_id])
        assert len([line for line in out.splitlines() if line.strip()]) == 1
        _, none_out = _run(capsys, ["log", "--agent", "nobody"])
        assert none_out.strip() == ""

    def test_log_invalid_since_errors(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rc, _ = _run(capsys, ["log", "--since", "5x"])
        assert rc == 2


# Aliased once so the private stays private: the parser has its own grammar
# worth pinning directly, and one alias costs a single ignore instead of one
# per call site.
_parse_since = cli._parse_since  # pyright: ignore[reportPrivateUsage]


class TestParseSince:
    """The ``--since`` grammar: a relative age, or an ISO-8601 timestamp.

    Colocated with the ``log --since`` CLI case above so all ``--since``
    behavior reads in one place. ``_parse_since`` is a pure function — no bus
    state — so these need no ``cli_env``.
    """

    @pytest.mark.parametrize(
        ("value", "delta"),
        [
            ("30m", timedelta(minutes=30)),
            ("24h", timedelta(hours=24)),
            ("7d", timedelta(days=7)),
            ("90m", timedelta(minutes=90)),
        ],
    )
    def test_relative_age_backs_off_from_now(self, value: str, delta: timedelta) -> None:
        before = datetime.now(UTC)
        parsed = _parse_since(value)
        after = datetime.now(UTC)
        # Bracket the call rather than assert an exact instant: `now` moves.
        assert before - delta <= parsed <= after - delta

    def test_iso_with_offset_preserves_instant(self) -> None:
        parsed = _parse_since("2026-07-27T12:00:00+02:00")
        assert parsed == datetime(2026, 7, 27, 10, 0, tzinfo=UTC)

    def test_iso_naive_is_coerced_to_utc(self) -> None:
        """A naive timestamp is read as UTC, not as local time."""
        parsed = _parse_since("2026-07-27T12:00:00")
        assert parsed.tzinfo is not None
        assert parsed == datetime(2026, 7, 27, 12, 0, tzinfo=UTC)

    @pytest.mark.parametrize(
        "value",
        [
            "5x",  # unknown unit
            "",  # empty
            "h",  # unit with no magnitude (len < 2, falls through to ISO)
            "90",  # magnitude with no unit (falls through to ISO)
            "-1h",  # non-digit magnitude (falls through to ISO)
            "1.5h",  # fractional magnitude is not supported
        ],
    )
    def test_malformed_raises_value_error(self, value: str) -> None:
        with pytest.raises(ValueError):
            _parse_since(value)


# ------------------------------------------------- identity follows the session


class TestIdentityFollowsTheSession:
    """#23: commands took their identity from the cwd, so a ``cd`` renamed you.

    These test the *wiring* — that each command consults
    ``session_agent_identity`` — which the unit tests for the resolver itself
    cannot show.
    """

    @pytest.fixture
    def drifted(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> str:
        """Register from the session cwd, then stand somewhere else."""
        _, out = _run(capsys, ["register"])
        registered: str = json.loads(out)["agent_id"]
        monkeypatch.setenv("CLAUDE_PID", str(os.getppid()))
        elsewhere = cli_env.parent / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        return registered

    def test_agent_id_after_cd(self, drifted: str, capsys: pytest.CaptureFixture[str]) -> None:
        _, out = _run(capsys, ["agent-id"])
        assert out.strip() == drifted

    def test_send_after_cd_is_attributed_to_the_session(
        self, drifted: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _register_peer("agent-peer")
        _run(capsys, ["send", "--to", "agent-peer", "--body", "hi"])
        inbox = StateStore().recv_messages("agent-peer")
        # Pre-fix this was the id of whatever directory the command ran in, so
        # the peer's reply went to an inbox this session does not tail.
        assert [m.from_agent for m in inbox] == [drifted]

    def test_send_from_a_neighbours_directory_is_not_attributed_to_the_neighbour(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The actual misdelivery control, end to end.

        ``test_send_after_cd_...`` walks into a directory no agent owns, so it
        only discriminates "me" from "nobody". This walks into a directory that
        a *live peer* is registered under — the real shape of the bug, where
        ``cd ~/git`` lands on main-coordinator — and asserts the message is
        attributed to the sender rather than to the neighbour whose doorstep it
        was sent from.
        """
        _, out = _run(capsys, ["register"])
        me: str = json.loads(out)["agent_id"]
        monkeypatch.setenv("CLAUDE_PID", str(os.getppid()))

        neighbour_dir = cli_env.parent / "neighbour"
        neighbour_dir.mkdir()
        # The explicit --pid is what makes this test bite, and it is worth being
        # exact about why. Without it `register` defaults to os.getppid(), which
        # in a test is the single shell registering BOTH agents; two entries then
        # claim one pid, resolution hits the ambiguity branch, falls back to the
        # cwd, and the test fails *with the fix present*. Verified by removing it.
        #
        # (Neighbour liveness, by contrast, is irrelevant here — checked: a dead
        # neighbour discriminates just as well. `from_agent` never consults the
        # recipient-side registry, and send_message validates only `to_agent`.
        # The neighbour has to be a real registered id, not a live session.)
        _, out = _run(
            capsys,
            ["register", "--working-dir", str(neighbour_dir), "--pid", str(os.getpid())],
        )
        neighbour: str = json.loads(out)["agent_id"]
        assert neighbour != me

        _register_peer("agent-peer")
        monkeypatch.chdir(neighbour_dir)
        _run(capsys, ["send", "--to", "agent-peer", "--body", "hi"])

        attributed = [m.from_agent for m in StateStore().recv_messages("agent-peer")]
        assert attributed == [me]
        # The failure this replaces: the peer would reply to the neighbour, and
        # the neighbour would receive an answer to a question it never asked.
        assert neighbour not in attributed

    def test_focus_after_cd_updates_the_session_not_a_stranger(
        self, drifted: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["focus", "still me"])
        entry = next(
            a for a in StateStore().list_agents(include_stale=True) if a.agent_id == drifted
        )
        assert entry.focus == "still me"
        # And no second entry was invented for the directory we were standing in.
        assert len(StateStore().list_agents(include_stale=True)) == 1

    def test_status_after_cd_updates_the_session(
        self, drifted: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["status", "working"])
        entry = next(
            a for a in StateStore().list_agents(include_stale=True) if a.agent_id == drifted
        )
        assert entry.status == "working"

    def test_name_after_cd_updates_the_session(
        self, drifted: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["name", "renamed"])
        entry = next(
            a for a in StateStore().list_agents(include_stale=True) if a.agent_id == drifted
        )
        assert entry.name == "renamed"

    def test_drift_is_announced_on_stderr_not_stdout(
        self, drifted: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Rule 7, visibility over hiding: the agent is told, and stdout stays
        parseable for the callers that consume it."""
        cli.main(["agent-id"])
        captured = capsys.readouterr()
        assert captured.out.strip() == drifted
        assert "registered as" in captured.err
        assert drifted in captured.err


# ------------------------------------------------- `pid` is the claude pid (#29)


class TestRegisterRecordsTheClaudePid:
    """Owner ruling 2026-08-23: `pid` is the claude pid of the process whose
    liveness the entry tracks. Under a Bash tool `os.getppid()` is an ephemeral
    zsh, so every in-session write recorded a doomed pid — which hid the agent
    from `list_agents` and made #28's resolver silently fall back to the cwd."""

    def test_session_start_records_the_session_not_the_hooks_shell(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("CLAUDE_PID", "770001")
        _run(capsys, ["session-start"])
        entry = StateStore().list_agents(include_stale=True)[0]
        assert entry.pid == 770001

    def test_register_records_the_session(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("CLAUDE_PID", "770002")
        _, out = _run(capsys, ["register"])
        assert json.loads(out)["pid"] == 770002

    def test_auto_register_does_NOT_stamp_the_session_onto_a_foreign_id(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`_ensure_registered` is the one writer that must keep `getppid()`.

        An earlier revision of this PR switched it to `session_pid()` and this
        test asserted that — encoding the bug. Reaching that path from inside a
        session means the anchor found nothing, so the id is cwd-derived and
        not known to be ours (it may be another directory's). Stamping
        `$CLAUDE_PID` there attaches our liveness to a foreign entry
        permanently: it never decays, `is_stale`
        confirms it, and the resolver then sees two live entries claiming one
        pid. A doomed shell pid is right because it fails closed.
        """
        monkeypatch.setenv("CLAUDE_PID", "770003")
        _run(capsys, ["focus", "hello"])
        entry = StateStore().list_agents(include_stale=True)[0]
        assert entry.pid == os.getppid()
        assert entry.pid != 770003

    def test_a_human_at_a_terminal_still_gets_their_shell(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No CLAUDE_PID means no session: the parent shell IS the process whose
        liveness matters, so `getppid()` is the right answer, not a fallback we
        tolerate. This is the path the three auto-register tests exercise."""
        _, out = _run(capsys, ["register"])
        assert json.loads(out)["pid"] == os.getppid()

    def test_a_non_decimal_digit_anchor_falls_back_instead_of_raising(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """#94 settled that a `$CLAUDE_PID` that is not a positive decimal
        integer matches nothing. `register`'s refusal guard tested it with
        `isdigit`, which "²" passes and `int()` then rejects, so `register`
        died with a traceback instead of falling back to `getppid()`."""
        monkeypatch.setenv("CLAUDE_PID", "²")
        rc, out = _run(capsys, ["register"])
        assert rc == 0
        assert json.loads(out)["pid"] == os.getppid()


class TestRegisteringSomeoneElse:
    """The refusal branch. A live session writing a third party's entry with its
    own `$CLAUDE_PID` would fail OPEN — `is_stale` confirms it forever, because
    pid-alive and `pid_start` both hold of the registrar's real process."""

    def test_refuses_a_foreign_id_once_this_session_is_registered(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The guard is the ANCHOR: a live entry already holds our pid, so
        defaulting would put our liveness on a second, foreign entry."""
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        _run(capsys, ["register"])
        before = len(StateStore().list_agents(include_stale=True))

        rc = cli.main(["register", "--agent-id", "agent-someone-else", "--name", "other"])

        captured = capsys.readouterr()
        assert rc == 1
        assert "refusing to register" in captured.err
        assert len(StateStore().list_agents(include_stale=True)) == before, "nothing written"

    def test_a_corrupt_session_may_repair_its_own_entry_from_anywhere(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """#29's victim must be able to fix itself, and the first predicate
        refused exactly that — naming a session that did not exist.

        Its entry holds a dead pid, so no live entry claims ours, so the anchor
        is empty. Empty is positive evidence that nothing live is being taken
        over, which makes the repair safe to allow.
        """
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        _, out = _run(capsys, ["register", "--pid", "999999"])  # the corrupt state
        mine: str = json.loads(out)["agent_id"]
        assert StateStore().list_agents() == [], "precondition: filtered out as stale"

        elsewhere = cli_env.parent / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        rc, out = _run(capsys, ["register", "--agent-id", mine, "--working-dir", str(cli_env)])

        assert rc == 0
        assert json.loads(out)["pid"] == os.getpid()
        assert [a.agent_id for a in StateStore().list_agents()] == [mine]

    def test_a_drifted_register_cannot_mint_a_new_id_under_our_pid(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The other half the first predicate got backwards: plain `register`
        with no --agent-id from a drifted cwd was ALLOWED, minting a fresh id
        carrying our live pid."""
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        _run(capsys, ["register"])
        elsewhere = cli_env.parent / "elsewhere2"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        rc = cli.main(["register"])

        assert rc == 1
        assert "refusing to register" in capsys.readouterr().err
        assert len(StateStore().list_agents()) == 1

    def test_allows_a_foreign_id_with_an_explicit_pid(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`--pid` is the documented escape hatch — how a repair is done."""
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        rc, out = _run(
            capsys,
            ["register", "--agent-id", "agent-someone-else", "--name", "other", "--pid", "770004"],
        )
        assert rc == 0
        assert json.loads(out)["pid"] == 770004

    def test_registering_your_own_id_explicitly_is_not_refused(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("CLAUDE_PID", "770005")
        mine = derive_agent_identity(cli_env)[0]
        rc, out = _run(capsys, ["register", "--agent-id", mine])
        assert rc == 0
        assert json.loads(out)["pid"] == 770005

    def test_a_human_registering_a_foreign_id_is_not_refused(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No session, so nothing to mis-stamp — the refusal must not leak into
        the manual path it was never about."""
        rc, out = _run(capsys, ["register", "--agent-id", "agent-someone-else", "--name", "other"])
        assert rc == 0
        assert json.loads(out)["pid"] == os.getppid()

    def test_cannot_overwrite_a_LIVE_third_party_entry(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The second operand. Guarding only *our* pid left this open.

        An unanchored session registering a healthy peer's id took that peer's
        entry: the peer fell back to a cwd-derived id and the registrar resolved
        as them on the anchor. Strictly worse than the doomed shell pid this
        used to write, which made the victim go stale visibly rather than
        handing their identity over.
        """
        peer_dir = cli_env.parent / "peer"
        peer_dir.mkdir()
        peer = derive_agent_identity(peer_dir)[0]
        _run(capsys, ["register", "--agent-id", peer, "--name", "peer", "--pid", str(os.getpid())])
        assert [a.agent_id for a in StateStore().list_agents()] == [peer]

        # A different session, with no entry of its own, defaults the pid.
        monkeypatch.setenv("CLAUDE_PID", "880404")
        rc = cli.main(["register", "--agent-id", peer, "--name", "peer"])

        assert rc == 1
        assert "already registered and LIVE" in capsys.readouterr().err
        assert StateStore().list_agents()[0].pid == os.getpid(), "peer's entry untouched"

    def test_a_STALE_entry_may_be_taken_over(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The live-only qualifier, which is what keeps repair working: a dead
        pid is #29's victim state, not a running agent to protect."""
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        _, out = _run(capsys, ["register", "--pid", "999998"])
        mine: str = json.loads(out)["agent_id"]

        rc, out = _run(capsys, ["register", "--agent-id", mine])

        assert rc == 0
        assert json.loads(out)["pid"] == os.getpid()

    def test_refuses_to_grow_an_ambiguous_registry(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two entries already claim our pid. Falling through to `allowed` made
        it three. `--pid` still bypasses, so the repair command is untouched."""
        mypid = str(os.getpid())
        monkeypatch.setenv("CLAUDE_PID", mypid)
        for name in ("dup-a", "dup-b"):
            d = cli_env.parent / name
            d.mkdir()
            _run(capsys, ["register", "--working-dir", str(d), "--pid", mypid])
        assert len(StateStore().list_agents()) == 2

        rc = cli.main(["register", "--agent-id", "agent-third"])

        assert rc == 1
        assert "ambiguous" in capsys.readouterr().err
        assert len(StateStore().list_agents()) == 2, "not grown"

    def test_explicit_pid_still_bypasses_every_guard(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The escape hatch has to survive all of them, or a real repair is
        impossible from the one state that most needs one."""
        mypid = str(os.getpid())
        monkeypatch.setenv("CLAUDE_PID", mypid)
        for name in ("amb-a", "amb-b"):
            d = cli_env.parent / name
            d.mkdir()
            _run(capsys, ["register", "--working-dir", str(d), "--pid", mypid])

        rc, out = _run(capsys, ["register", "--agent-id", "agent-third", "--pid", "880505"])

        assert rc == 0
        assert json.loads(out)["pid"] == 880505


# ---------------------------------------------------------------- #55: visibility


def _write_peer(host: str, **overrides: object) -> None:
    """Drop a peer record into the CLI's state root (env-bound)."""
    fields: dict[str, object] = {
        "host": host,
        "role": "connect",
        "bridge_pid": os.getpid(),
        "bridge_pid_start": pid_start_time(os.getpid()),
        "attached_at": datetime.now(UTC),
        "last_frame_at": datetime.now(UTC),
    }
    fields.update(overrides)
    StateStore().write_peer_link(PeerLink.model_validate(fields))


class TestListReportsSyncState:
    """#55 secondary finding 2: sync state was invisible from the initiating side.

    The owner's constraint is that the whole diagnosis has to survive being
    pasted out of one terminal, so these assert on what `spanreed list` PRINTS.
    """

    def test_json_still_emits_the_bare_agent_array(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--json is the pre-existing machine shape, unchanged."""
        _run(capsys, ["register"])
        _, out = _run(capsys, ["list", "--json"])
        agents = json.loads(out)
        assert isinstance(agents, list)
        assert agents[0]["working_dir"] == str(cli_env)

    def test_no_peers_says_so_in_words(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        _, out = _run(capsys, ["list"])
        assert "PEERS — cross-host bridges (0 recorded)" in out
        assert "no `spanreed conjoin` has ever attached a peer host to this bus" in out

    def test_an_attached_peer_that_has_never_synced_is_called_out(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The reported fault, made visible. This is the line that was missing."""
        _run(capsys, ["register"])
        _write_peer("macbook", registry_requests_sent=42)
        _, out = _run(capsys, ["list"])
        assert "ATTACHED  macbook" in out
        assert "registry sync: NEVER" in out
        assert "NONE of its agents are addressable from here" in out
        assert "only sync is" in out and "starved" in out
        assert "We have asked" in out and "42" in out

    def test_a_healthy_peer_shows_its_last_sync(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        _write_peer(
            "adolin",
            last_registry_at=datetime.now(UTC),
            last_registry_agents=3,
            peer_registry_rows=4,
            peer_stale_rows=1,
            registry_syncs=99,
        )
        _, out = _run(capsys, ["list"])
        assert "ATTACHED  adolin" in out
        assert "3 agent(s), 99 sync(s) total" in out
        assert "'adolin' held 4 local row(s) then, 1 judged stale there" in out
        assert "registry sync: NEVER" not in out

    def test_a_peer_advertising_zero_agents_points_at_the_peer(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        _write_peer(
            "adolin",
            last_registry_at=datetime.now(UTC),
            last_registry_agents=0,
            peer_registry_rows=4,
            peer_stale_rows=4,
        )
        _, out = _run(capsys, ["list"])
        assert "ZERO AGENTS ADVERTISED" in out
        assert "Fix it on 'adolin', not here." in out

    def test_a_dead_bridge_is_shown_as_detached(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_peer("adolin", bridge_pid=_dead_pid(), bridge_pid_start=None)
        _, out = _run(capsys, ["list"])
        assert "DETACHED  adolin" in out
        assert "no longer running, so its mirrored agents are gone" in out
        assert "mail for this host is REFUSED" in out

    def test_a_dropped_link_with_conjoin_running_is_shown_as_reconnecting(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """#34: the state in which mail for the peer queues."""
        _write_peer("adolin", detached_at=datetime.now(UTC))
        _, out = _run(capsys, ["list"])
        assert "RECONNECTING  adolin" in out
        assert "running, link DOWN and retrying" in out
        assert "mail for them QUEUES until the reconnect drains it" in out
        assert "detached at:" in out

    def test_the_report_warns_that_last_seen_is_not_liveness(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """#55 secondary finding 3 — a stale-looking last_seen on a live agent."""
        _run(capsys, ["register"])
        _, out = _run(capsys, ["list"])
        assert "last_seen is INFORMATIONAL ONLY" in out
        assert "liveness above is the pid check and only the pid check" in out

    def test_a_mirrored_agent_is_labelled_as_coming_from_the_bridge(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run(capsys, ["register"])
        _write_peer("adolin")
        StateStore().sync_remote_agents(
            "adolin",
            [
                Agent(
                    agent_id="agent-r",
                    name="remote",
                    working_dir="/tmp",
                    pid=os.getpid(),
                    last_seen=datetime.now(UTC),
                )
            ],
            os.getpid(),
            pid_start_time(os.getpid()),
        )
        _, out = _run(capsys, ["list"])
        assert "agent-r@adolin" in out
        assert "[mirrored from host adolin by the bridge]" in out


class TestSendReportsDelivery:
    """#55 secondary finding 4: a queued message must not exit 0."""

    def test_a_live_recipient_exits_zero_and_says_delivered(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _register_peer("agent-live")
        rc, out = _run(capsys, ["send", "--from", "agent-x", "--to", "agent-live", "--body", "hi"])
        assert rc == 0
        payload = json.loads(out)
        assert payload["delivered_to_live_session"] is True
        assert "whose session is running" in payload["delivery"]

    def test_a_stopped_recipient_does_not_exit_zero(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        StateStore().register_agent(
            name="gone", working_dir="/tmp", pid=_dead_pid(), agent_id="agent-gone"
        )
        rc = cli.main(["send", "--from", "agent-x", "--to", "agent-gone", "--body", "hi"])
        captured = capsys.readouterr()
        assert rc == cli.SEND_UNDELIVERED_EXIT
        payload = json.loads(captured.out)
        assert payload["delivered_to_live_session"] is False
        assert payload["delivery"].startswith("NOT DELIVERED TO A LIVE SESSION")
        assert "NOT DELIVERED TO A LIVE SESSION" in captured.err
        # The message is still queued — refusing to write it would lose mail a
        # restarting session is entitled to.
        assert [m.body for m in StateStore().recv_messages("agent-gone")] == ["hi"]

    def test_a_name_matching_only_stopped_sessions_is_refused_by_the_cli(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = StateStore()
        store.register_agent(
            name="ksrpc", working_dir="/tmp", pid=_dead_pid(), agent_id="agent-gone"
        )
        rc = cli.main(["send", "--from", "agent-x", "--to", "ksrpc", "--body", "hi"])
        captured = capsys.readouterr()
        assert rc == cli.SEND_UNRESOLVED_EXIT
        assert "every agent carrying it on this bus has STOPPED" in captured.err
        assert store.recv_messages("agent-gone") == []

    def test_an_unresolvable_recipient_is_a_message_not_a_traceback(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The diagnosis has to survive being pasted; a stack trace buries it."""
        _write_peer("macbook")
        rc = cli.main(["send", "--from", "agent-x", "--to", "agent-r@macbook", "--body", "hi"])
        captured = capsys.readouterr()
        assert rc == cli.SEND_UNRESOLVED_EXIT
        assert captured.err.startswith("spanreed send: ")
        assert "has NEVER RECEIVED A REGISTRY SNAPSHOT from 'macbook'" in captured.err
        assert "Traceback" not in captured.err
        assert captured.out == ""


class TestSleeperCommands:
    """``spanreed sleeper create | list | retire`` (stage 1: nothing launches yet)."""

    @pytest.fixture
    def tools_on_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
        """Fake ``claude`` and ``spanreed`` executables, the only things on PATH."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for tool in ("claude", "spanreed"):
            exe = bin_dir / tool
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir))
        return bin_dir

    def test_create_resolves_tools_and_records_the_launch_settings(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        argv = ["sleeper", "create", "--name", "nap", "--cwd", str(cli_env),
                "--permission-mode", "plan", "--idle-timeout", "20m"]  # fmt: skip
        assert cli.main(argv) == 0
        assert "created sleeper nap (agent-nap), ASLEEP" in capsys.readouterr().out
        record = StateStore().sleepers.read("nap")
        assert record is not None
        assert record.claude_path == str(tools_on_path / "claude")
        assert record.spanreed_path == str(tools_on_path / "spanreed")
        assert record.path_env == str(tools_on_path)
        assert (record.permission_mode, record.idle_timeout_s) == ("plan", 1200)
        assert record.cwd == str(cli_env.resolve())

    def test_create_refuses_when_claude_is_not_on_path(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tools_on_path / "claude").unlink()
        assert (
            cli.main(
                [
                    "sleeper",
                    "create",
                    "--name",
                    "nap",
                    "--cwd",
                    str(cli_env),
                    "--permission-mode",
                    "plan",
                ]
            )
            == 1
        )
        assert "claude not found on PATH" in capsys.readouterr().err
        assert StateStore().sleepers.read("nap") is None

    def test_create_refuses_a_bad_duration(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        argv = ["sleeper", "create", "--name", "nap", "--cwd", str(cli_env),
                "--permission-mode", "plan", "--idle-timeout", "soon"]  # fmt: skip
        assert cli.main(argv) == 1
        assert "not a duration" in capsys.readouterr().err

    def test_create_refuses_an_unknown_permission_mode(
        self, cli_env: Path, tools_on_path: Path
    ) -> None:
        argv = ["sleeper", "create", "--name", "nap", "--cwd", str(cli_env),
                "--permission-mode", "yolo"]  # fmt: skip
        with pytest.raises(SystemExit):
            cli.main(argv)

    def test_create_requires_a_permission_mode(self, cli_env: Path, tools_on_path: Path) -> None:
        """#85 decision 2: the mode is chosen at create and always kept. With no flag,
        each launch would take whatever Claude Code's settings said at the time."""
        with pytest.raises(SystemExit):
            cli.main(["sleeper", "create", "--name", "nap", "--cwd", str(cli_env)])
        assert StateStore().sleepers.read("nap") is None

    def test_create_stores_claude_args_after_the_separator(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        argv = [
            "sleeper",
            "create",
            "--name",
            "nap",
            "--cwd",
            str(cli_env),
            "--permission-mode",
            "plan",
            "--",
            "--mcp-config",
            "/abs/servers.json",
            "--append-system-prompt-file",
            "/a b.md",
        ]
        assert cli.main(argv) == 0
        assert "claude args:     --mcp-config /abs/servers.json" in capsys.readouterr().out
        record = StateStore().sleepers.read("nap")
        assert record is not None
        assert record.claude_args == [
            "--mcp-config",
            "/abs/servers.json",
            "--append-system-prompt-file",
            "/a b.md",
        ]
        cli.main(["sleeper", "list"])
        assert "'/a b.md'" in capsys.readouterr().out, "shown shell-quoted"

    def test_create_refuses_a_reserved_claude_arg(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        argv = [
            "sleeper",
            "create",
            "--name",
            "nap",
            "--cwd",
            str(cli_env),
            "--permission-mode",
            "plan",
            "--",
            "--resume",
            "other",
        ]
        assert cli.main(argv) == 1
        assert "not one of the claude flags" in capsys.readouterr().err
        assert StateStore().sleepers.read("nap") is None

    def test_create_refuses_a_name_that_is_not_a_legal_id(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert (
            cli.main(
                [
                    "sleeper",
                    "create",
                    "--name",
                    "a/b",
                    "--cwd",
                    str(cli_env),
                    "--permission-mode",
                    "plan",
                ]
            )
            == 1
        )
        assert "is not legal" in capsys.readouterr().err

    def test_list_and_bus_report_show_it_asleep(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.main(
            [
                "sleeper",
                "create",
                "--name",
                "nap",
                "--cwd",
                str(cli_env),
                "--permission-mode",
                "plan",
            ]
        )
        capsys.readouterr()
        assert cli.main(["sleeper", "list"]) == 0
        assert "nap  ASLEEP  (agent-nap)" in capsys.readouterr().out
        assert cli.main(["list"]) == 0
        assert "ASLEEP  agent-nap  (nap)  no process" in capsys.readouterr().out

    def test_list_marks_a_dead_runner(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.main(
            [
                "sleeper",
                "create",
                "--name",
                "nap",
                "--cwd",
                str(cli_env),
                "--permission-mode",
                "plan",
            ]
        )
        # PATH holds only the fake tools here, so there is no `true` to reap.
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        store = StateStore()
        record = store.sleepers.read("nap")
        assert record is not None
        store.sleepers.write(record.model_copy(update={"state": "awake", "runner_pid": dead.pid}))
        capsys.readouterr()
        cli.main(["sleeper", "list"])
        assert "nap  AWAKE (runner dead)" in capsys.readouterr().out
        cli.main(["list"])
        assert "AWAKE (runner dead)  agent-nap" in capsys.readouterr().out

    def test_retire_removes_it(
        self, cli_env: Path, tools_on_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.main(
            [
                "sleeper",
                "create",
                "--name",
                "nap",
                "--cwd",
                str(cli_env),
                "--permission-mode",
                "plan",
            ]
        )
        assert cli.main(["sleeper", "retire", "nap"]) == 0
        assert cli.main(["sleeper", "retire", "nap"]) == 1
        assert "no sleeper named 'nap'" in capsys.readouterr().err


class TestSleeperTrust:
    """``sleeper create --trust``, and the warnings without it (findings Tests 12, 14)."""

    @pytest.fixture
    def claude_state(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
        config = tmp_path / "claude-config"
        config.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        state = config / ".claude.json"
        state.write_text(json.dumps({"projects": {}}))
        return state

    @pytest.fixture
    def tools(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for tool in ("claude", "spanreed"):
            exe = bin_dir / tool
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir))

    def _create(self, cwd: Path, *extra: str) -> int:
        argv = ["sleeper", "create", "--name", "nap", "--cwd", str(cwd),
                "--permission-mode", "plan", *extra]  # fmt: skip
        return cli.main(argv)

    def test_trust_marks_the_folder_and_says_so(
        self, cli_env: Path, tools: None, claude_state: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._create(cli_env, "--trust") == 0
        out = capsys.readouterr().out
        assert "trusted" in out and "WARNING" not in out
        projects = json.loads(claude_state.read_text())["projects"]
        assert projects[str(cli_env.resolve())]["hasTrustDialogAccepted"] is True

    def test_without_trust_an_untrusted_folder_is_warned_about(
        self, cli_env: Path, tools: None, claude_state: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._create(cli_env) == 0
        assert "WARNING: Claude Code has not trusted" in capsys.readouterr().out
        assert cli.main(["sleeper", "list"]) == 0
        assert "WARNING: Claude Code has not trusted" in capsys.readouterr().out
        assert json.loads(claude_state.read_text()) == {"projects": {}}, "nothing written"

    def test_a_folder_under_a_trusted_one_gets_no_warning(
        self, cli_env: Path, tools: None, claude_state: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        parent = str(cli_env.resolve().parent)
        claude_state.write_text(
            json.dumps({"projects": {parent: {"hasTrustDialogAccepted": True}}})
        )
        assert self._create(cli_env) == 0
        assert "WARNING" not in capsys.readouterr().out

    def test_a_trust_failure_creates_nothing(
        self, cli_env: Path, tools: None, claude_state: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        claude_state.unlink()
        assert self._create(cli_env, "--trust") == 1
        assert "--trust:" in capsys.readouterr().err
        assert StateStore().sleepers.read("nap") is None

    @pytest.fixture
    def home(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A scratch HOME, so nothing here can reach the developer's own."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

    def _trusted(self, claude_state: Path, folder: Path) -> bool:
        projects = json.loads(claude_state.read_text())["projects"]
        return projects.get(str(folder.resolve()), {}).get("hasTrustDialogAccepted") is True

    def test_a_duplicate_name_is_refused_before_anything_is_trusted(
        self,
        cli_env: Path,
        tools: None,
        home: None,
        claude_state: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """#148: the refusal came after the grant, so a refused create trusted the folder."""
        first, second = tmp_path / "d1", tmp_path / "d2"
        first.mkdir()
        second.mkdir()
        assert self._create(first) == 0
        capsys.readouterr()
        assert self._create(second, "--trust") == 1
        assert "a sleeper named 'nap' already exists" in capsys.readouterr().err
        assert not self._trusted(claude_state, second)
        assert StateStore().sleepers.read("nap").cwd == str(first.resolve())  # type: ignore[union-attr]

    def test_a_name_held_by_a_running_agent_is_refused_before_anything_is_trusted(
        self,
        cli_env: Path,
        tools: None,
        home: None,
        claude_state: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        StateStore().register_agent(
            name="nap", working_dir="/tmp", pid=os.getpid(), agent_id="agent-nap"
        )
        assert self._create(cli_env, "--trust") == 1
        assert "held by a running agent" in capsys.readouterr().err
        assert not self._trusted(claude_state, cli_env)
        assert StateStore().sleepers.read("nap") is None

    def test_a_holder_that_registers_during_the_create_is_refused_before_anything_is_trusted(
        self,
        cli_env: Path,
        tools: None,
        home: None,
        claude_state: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The holder registers after the first check: only the one under the registry lock sees it."""
        store = StateStore()
        store.register_agent(
            name="other", working_dir="/tmp", pid=os.getpid(), agent_id="agent-nap"
        )

        def nobody(_self: StateStore, **_kw: object) -> list[Agent]:
            return []

        monkeypatch.setattr(StateStore, "list_agents", nobody)
        assert self._create(cli_env, "--trust") == 1
        assert "was taken by agent-nap" in capsys.readouterr().err
        assert not self._trusted(claude_state, cli_env)
        assert store.sleepers.read("nap") is None


class _Terminal:
    """A stdin that says it is a terminal, with a line already typed."""

    def __init__(self, typed: str) -> None:
        self._typed = typed

    def isatty(self) -> bool:
        return True

    def readline(self) -> str:
        return self._typed


class _Pipe(_Terminal):
    """The same typed line, from a pipe."""

    def isatty(self) -> bool:
        return False


class TestSleeperRemoteAccess:
    """``spanreed sleeper remote-access show|on|off``, the #86 switch."""

    @pytest.fixture(autouse=True)
    def label(self, monkeypatch: pytest.MonkeyPatch) -> str:
        monkeypatch.setattr(cli.socket, "gethostname", lambda: "adolin")
        return "adolin"

    def test_show_says_off_by_default(
        self, cli_env: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["sleeper", "remote-access", "show"]) == 0
        assert "remote sleeper management on adolin: OFF" in capsys.readouterr().out
        assert StateStore().get_sleeper_remote_access() is None

    def test_on_refuses_without_a_terminal(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """SECURITY (an accident guard, #86 decision 7). Catches removal of the
        ``isatty`` check: the right label is piped in, so without the check the
        switch would be turned on."""
        monkeypatch.setattr(sys, "stdin", _Pipe("adolin\n"))
        assert cli.main(["sleeper", "remote-access", "on"]) == 1
        captured = capsys.readouterr()
        assert "stdin is not a terminal" in captured.err
        assert "RUN COMMANDS AS YOU" not in captured.out, "refused before asking"
        assert StateStore().get_sleeper_remote_access() is None
        assert not (StateStore().root / "config.json").exists(), "nothing changed"

    def test_on_needs_the_label_typed_back(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "stdin", _Terminal("yes\n"))
        assert cli.main(["sleeper", "remote-access", "on"]) == 1
        assert "you typed 'yes', not 'adolin'" in capsys.readouterr().err
        assert StateStore().get_sleeper_remote_access() is None

    def test_on_states_the_grant_and_records_path(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("PATH", "/home/u/.local/bin:/usr/bin")
        monkeypatch.setattr(sys, "stdin", _Terminal("adolin\n"))
        assert cli.main(["sleeper", "remote-access", "on"]) == 0
        out = capsys.readouterr().out
        assert "any of them can RUN COMMANDS AS YOU on adolin" in out
        assert "trusting their entire bus and network" in out
        assert "PATH recorded for remote creates: /home/u/.local/bin:/usr/bin" in out
        assert "Type this machine's label (adolin) to turn it on:" in out
        access = StateStore().get_sleeper_remote_access()
        assert access is not None
        assert access.path_env == "/home/u/.local/bin:/usr/bin"
        assert access.enabled_at is not None
        config = json.loads((StateStore().root / "config.json").read_text())
        assert config["sleeper_remote_access"]["enabled"] is True

        assert cli.main(["sleeper", "remote-access", "show"]) == 0
        shown = capsys.readouterr().out
        assert "remote sleeper management on adolin: ON since" in shown
        assert "PATH recorded for remote creates: /home/u/.local/bin:/usr/bin" in shown

    def test_off_needs_no_terminal_and_turns_it_off(
        self, cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        StateStore().set_sleeper_remote_access("/usr/bin")
        monkeypatch.setattr(sys, "stdin", _Pipe(""))
        assert cli.main(["sleeper", "remote-access", "off"]) == 0
        assert "remote sleeper management on adolin: OFF\n" in capsys.readouterr().out
        assert StateStore().get_sleeper_remote_access() is None
        assert cli.main(["sleeper", "remote-access", "off"]) == 0
        assert "(it was already off)" in capsys.readouterr().out
