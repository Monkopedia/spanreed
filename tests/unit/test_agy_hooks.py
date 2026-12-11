"""The spanreed plugin's agy hooks (#140, stage 2): delivery, settling, the conversation rule."""

from __future__ import annotations

import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import textwrap
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spanreed import agy_hooks
from spanreed.agy_hooks import Clock, Output
from spanreed.agy_record import AgyDir, AgyRecord, InboxSeen, NoticePending
from tests.unit.test_agy_record import make_record

CONV = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
AGENT = "agent-agy-w"
SESSION_PID = os.getppid()
"""find_session requires the hook's parent; in-process, that is pytest's parent."""


class Bus:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.dir = AgyDir(root / "agy")
        self.inbox = root / "inboxes" / f"{AGENT}.jsonl"
        self.inbox.parent.mkdir(parents=True, exist_ok=True)
        self.held: set[str] = {CONV}
        self.unreadable = False
        monkeypatch.setenv("SPANREED_AGY_SESSION", str(SESSION_PID))
        monkeypatch.setenv("SPANREED_STATE_ROOT", str(root))
        # As the launcher writes it for an empty inbox: every line is after launch.
        self.put(make_record(SESSION_PID, agent_id=AGENT, reannounce_checked=""))
        self.n = 0

    def put(self, record: AgyRecord) -> None:
        with self.dir.lock(record.pid, timeout=1):
            self.dir.write(record)

    @property
    def record(self) -> AgyRecord:
        record = self.dir.read(SESSION_PID)
        assert record is not None
        return record

    def mail(self, sender: str = "agent-peer") -> str:
        self.n += 1
        msg_id = f"msg-{self.n:04d}"
        line = {
            "msg_id": msg_id,
            "from_agent": sender,
            "to_agent": AGENT,
            "body": f"SECRET BODY {self.n}",
            "ts": datetime.now(UTC).isoformat(),
        }
        with self.inbox.open("a") as f:
            f.write(json.dumps(line) + "\n")
        return msg_id

    def holds(self, _pid: int, conv: str, _timeout: float) -> bool | None:
        return None if self.unreadable else conv in self.held

    def run(self, which: str, clock: Clock | None = None, **data: object) -> str:
        out = io.BytesIO()
        agy_hooks.main(
            which,
            state_root=self.root,
            stdin=io.StringIO(json.dumps(data)),
            output=Output(out),
            clock=clock or Clock(age_at_start=0.0),
            holds=self.holds,
            arm=False,
        )
        return out.getvalue().decode()

    def pre(self, inv: int, conv: str = CONV, clock: Clock | None = None) -> str:
        return self.run("pre-invocation", clock, conversationId=conv, invocationNum=inv)

    def stop(self, reason: str = "NO_TOOL_CALL", conv: str = CONV) -> str:
        return self.run("stop", conversationId=conv, terminationReason=reason)

    def start(self, conv: str = CONV) -> str:
        return self.run("session-start", conversationId=conv)

    def read_all(self) -> None:
        """What the session's MCP server records when recv_messages returns the inbox."""
        self.dir.write_read_marker(SESSION_PID, f"msg-{self.n:04d}")

    def fast(self) -> str:
        path = self.dir.fast_path(SESSION_PID)
        return path.read_text() if path.exists() else ""


@pytest.fixture
def bus(state_root: Path, monkeypatch: pytest.MonkeyPatch) -> Bus:
    return Bus(state_root, monkeypatch)


def notice(out: str) -> str:
    return json.loads(out)["injectSteps"][0]["systemMessage"]["systemMessage"]


class TestNoSession:
    def test_plain_agy_session_start_tells_the_person_only(
        self, state_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SPANREED_AGY_SESSION", raising=False)
        out = io.BytesIO()
        agy_hooks.main(
            "session-start",
            state_root=state_root,
            stdin=io.StringIO("{}"),
            output=Output(out),
            arm=False,
        )
        step = json.loads(out.getvalue())["injectSteps"][0]
        assert "systemMessage" not in step
        assert "spanreed agy" in step["errorMessage"]["userMessage"]

    def test_other_hooks_print_nothing(self, state_root: Path) -> None:
        out = io.BytesIO()
        agy_hooks.main(
            "pre-invocation",
            state_root=state_root,
            stdin=io.StringIO("{}"),
            output=Output(out),
            arm=False,
        )
        assert out.getvalue() == b"{}"

    def test_a_session_var_that_is_not_the_parent_is_ignored(
        self, bus: Bus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SPANREED_AGY_SESSION", str(os.getpid()))
        bus.put(make_record(os.getpid(), agent_id=AGENT))
        bus.mail()
        assert bus.pre(0) == "{}"


class TestSessionStart:
    def test_adopts_a_held_conversation_and_injects_the_topology(self, bus: Bus) -> None:
        text = notice(bus.start())
        assert AGENT in text and "recv_messages" in text
        assert "Do NOT call the spanreed register_agent tool" in text
        rec = bus.record
        assert rec.conversation_id == CONV and rec.conversation_seen_by == "SessionStart"

    def test_does_not_adopt_a_conversation_agy_does_not_hold(self, bus: Bus) -> None:
        bus.held = set()
        bus.start()
        assert bus.record.conversation_id is None


class TestDelivery:
    def test_notice_names_senders_and_ids_never_bodies(self, bus: Bus) -> None:
        bus.start()
        a = bus.mail("agent-alice")
        b = bus.mail("agent-bob")
        text = notice(bus.pre(0))
        assert a in text and b in text and "agent-alice" in text and "agent-bob" in text
        assert "SECRET BODY" not in text
        policy = bus.root / "disposition-policy.md"
        assert text.endswith(f"read the policy at {policy}, then act on it.")
        rec = bus.record
        assert rec.notice_pending == NoticePending(
            through=b, invocation_num=0, conversation_id=CONV
        )
        assert rec.announced_through is None, "injected is not delivered"
        assert rec.inbox_size_seen == InboxSeen(
            offset=bus.inbox.stat().st_size, inode=bus.inbox.stat().st_ino
        )
        assert bus.fast() == "", ".fast is empty while a notice is pending"

    def test_a_later_call_commits_and_fast_follows(self, bus: Bus) -> None:
        bus.start()
        last = bus.mail()
        bus.pre(0)
        bus.read_all()  # the model fetched it, as it usually does before the next call
        assert bus.pre(1) == "{}"
        rec = bus.record
        assert rec.announced_through == last and rec.notice_pending is None
        st = bus.inbox.stat()
        assert bus.fast() == f"{st.st_size} {st.st_ino} {bus.inbox}\n"

    def test_stop_no_tool_call_commits(self, bus: Bus) -> None:
        bus.start()
        last = bus.mail()
        bus.pre(0)
        bus.stop("NO_TOOL_CALL")
        assert bus.record.announced_through == last

    @pytest.mark.parametrize("reason", ["USER_CANCELED", "ERROR", "MAX_INVOCATIONS"])
    def test_any_other_stop_rolls_back(self, bus: Bus, reason: str) -> None:
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.stop(reason)
        rec = bus.record
        assert rec.announced_through is None and rec.notice_pending is None
        assert rec.inbox_size_seen is None

    def test_a_new_turn_rolls_back_and_announces_again(self, bus: Bus) -> None:
        bus.start()
        m = bus.mail()
        bus.pre(0)
        bus.read_all()
        bus.pre(3)  # commits
        m2 = bus.mail()
        bus.pre(4)  # pending m2 at 4
        # Cancelled with no Stop (measured): the next turn starts at 0.
        text = notice(bus.pre(0))
        assert f"{m2} from" in text and f"{m} from" not in text
        rec = bus.record
        assert rec.announced_through == m
        assert rec.notice_pending is not None and rec.notice_pending.invocation_num == 0

    @pytest.mark.parametrize("inv", [2, 1])
    def test_equal_or_lower_numbering_rolls_back(self, bus: Bus, inv: int) -> None:
        bus.start()
        m = bus.mail()
        bus.pre(0)
        bus.pre(2)  # commits m
        m2 = bus.mail()
        bus.pre(2)  # pending m2 at 2
        bus.pre(inv)  # equal or lower: rolled back, then announced again
        rec = bus.record
        assert rec.announced_through == m
        assert rec.notice_pending == NoticePending(
            through=m2, invocation_num=inv, conversation_id=CONV
        )

    def test_nothing_new_skips_without_writing(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.read_all()
        bus.pre(1)
        before = bus.dir.record_path(SESSION_PID).stat().st_mtime_ns
        assert bus.pre(2) == "{}"
        assert bus.dir.record_path(SESSION_PID).stat().st_mtime_ns == before

    def test_no_inbox_leaves_fast_empty(self, bus: Bus) -> None:
        bus.start()
        assert bus.pre(0) == "{}"
        assert bus.record.inbox_size_seen is None and bus.fast() == ""

    def test_rewritten_inbox_announces_every_line_and_says_so(self, bus: Bus) -> None:
        rec = bus.record
        rec.announced_through = "msg-gone"
        bus.put(rec)
        bus.start()
        m = bus.mail()
        text = notice(bus.pre(0))
        assert m in text and "no longer in the inbox" in text

    def test_a_long_backlog_is_counted_not_listed(self, bus: Bus) -> None:
        bus.start()
        ids = [bus.mail() for _ in range(25)]
        text = notice(bus.pre(0))
        assert ids[19] in text and ids[20] not in text and "5 more" in text
        assert bus.record.notice_pending is not None
        assert bus.record.notice_pending.through == ids[-1]

    def test_commit_resets_the_ring_count(self, bus: Bus) -> None:
        rec = bus.record
        rec.rings_undelivered = 2
        bus.put(rec)
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.pre(1)
        assert bus.record.rings_undelivered == 0


class TestDeadline:
    def test_late_before_print_prints_nothing_and_records_nothing(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        assert bus.pre(0, clock=Clock(age_at_start=3.5)) == "{}"
        assert bus.record.notice_pending is None

    def test_late_after_print_is_a_duplicate_not_a_record(
        self, bus: Bus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bus.start()
        bus.mail()
        clock = Clock(age_at_start=0.0)
        real_emit = Output.emit

        def emit_then_late(self: Output, payload: str) -> None:
            real_emit(self, payload)
            clock.age_at_start = 10.0

        monkeypatch.setattr(Output, "emit", emit_then_late)
        out = bus.pre(0, clock=clock)
        assert "injectSteps" in out
        assert bus.record.notice_pending is None

    def test_settlement_is_written_whatever_the_deadline(self, bus: Bus) -> None:
        bus.start()
        m = bus.mail()
        bus.pre(0)
        assert bus.pre(1, clock=Clock(age_at_start=3.5)) == "{}"
        assert bus.record.announced_through == m

    def test_a_held_record_lock_gives_up(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        held = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with bus.dir.lock(SESSION_PID, timeout=1):
                held.set()
                release.wait(5)

        t = threading.Thread(target=holder)
        t.start()
        held.wait(5)
        try:
            assert bus.pre(0, clock=Clock(age_at_start=2.8)) == "{}"
        finally:
            release.set()
            t.join()
        assert bus.record.notice_pending is None


class TestReannounce:
    """G19 (#171): mail announced but never fetched is shown again, once, at the
    first call of the next turn. It never rings, and the marker keeps one writer."""

    def _skipped_mid_turn(self, bus: Bus) -> str:
        bus.start()
        m = bus.mail()
        bus.pre(0)
        bus.pre(1)  # committed; the model never called recv_messages
        return m

    def test_unread_mail_is_reannounced_once_at_the_next_turn(self, bus: Bus) -> None:
        m = self._skipped_mid_turn(bus)
        assert bus.fast() == "", "the shim must not skip while the check is due"
        bus.stop("NO_TOOL_CALL")
        text = notice(bus.pre(0))
        assert text.startswith(f"spanreed: reminder: the mail through {m} ") and f"{m} from" in text
        rec = bus.record
        assert rec.reannounce_checked == m and rec.announced_through == m
        assert rec.notice_pending is not None and rec.notice_pending.through == m
        bus.stop("NO_TOOL_CALL")  # commits the re-announcement; still unread
        assert bus.pre(0) == "{}", "once only: the turn after shows nothing"
        st = bus.inbox.stat()
        assert bus.fast() == f"{st.st_size} {st.st_ino} {bus.inbox}\n"

    def test_only_the_first_call_of_a_turn_reannounces(self, bus: Bus) -> None:
        self._skipped_mid_turn(bus)
        assert bus.pre(2) == "{}"
        assert bus.record.reannounce_checked == ""

    def test_reannouncement_lists_new_mail_too(self, bus: Bus) -> None:
        m = self._skipped_mid_turn(bus)
        bus.stop("NO_TOOL_CALL")
        m2 = bus.mail()
        text = notice(bus.pre(0))
        assert f"{m} from" in text and f"{m2} from" in text
        assert bus.record.notice_pending is not None
        assert bus.record.notice_pending.through == m2

    def test_mail_read_before_the_commit_is_not_reannounced(self, bus: Bus) -> None:
        bus.start()
        m = bus.mail()
        bus.pre(0)
        bus.read_all()
        bus.pre(1)
        assert bus.record.reannounce_checked == m
        bus.stop("NO_TOOL_CALL")
        assert bus.pre(0) == "{}"

    def test_mail_read_later_in_the_turn_is_found_read(self, bus: Bus) -> None:
        m = self._skipped_mid_turn(bus)
        bus.read_all()
        assert bus.pre(2) == "{}"
        assert bus.record.reannounce_checked == m
        assert bus.fast() != "", "the fast path is back once the check is done"

    def test_read_since_by_the_next_turn_is_not_reannounced(self, bus: Bus) -> None:
        m = self._skipped_mid_turn(bus)
        bus.stop("NO_TOOL_CALL")
        bus.read_all()
        assert bus.pre(0) == "{}"
        assert bus.record.reannounce_checked == m

    def test_a_late_hook_records_nothing_so_the_next_turn_tries_again(self, bus: Bus) -> None:
        m = self._skipped_mid_turn(bus)
        bus.stop("NO_TOOL_CALL")
        assert bus.pre(0, clock=Clock(age_at_start=3.5)) == "{}"
        assert bus.record.reannounce_checked == ""
        assert notice(bus.pre(0)).startswith(f"spanreed: reminder: the mail through {m} ")

    def test_each_message_is_reminded_once_not_once_per_new_mail(self, bus: Bus) -> None:
        # Review 6299088357, defect 1: A was listed again with every new mail.
        a = self._skipped_mid_turn(bus)
        bus.stop("NO_TOOL_CALL")
        assert f"{a} from" in notice(bus.pre(0))  # turn 2 reminds A
        bus.stop("NO_TOOL_CALL")
        b = bus.mail()
        bus.pre(0)  # turn 3 announces B
        bus.stop("NO_TOOL_CALL")
        text = notice(bus.pre(0))  # turn 4 reminds B only
        assert f"{b} from" in text and f"{a} from" not in text
        assert f'since_msg_id="{a}"' in text

    def _launched_after(self, bus: Bus, old: int) -> str:
        """``old`` pre-launch lines, then a launch as the launcher writes it."""
        last = ""
        for _ in range(old):
            last = bus.mail()
        bus.put(
            make_record(SESSION_PID, agent_id=AGENT).model_copy(
                update={"announced_through": last, "reannounce_checked": last}
            )
        )
        return last

    @pytest.mark.parametrize("marker", [None, "garbage\x00", "msg-from-another-inbox"])
    def test_no_usable_read_marker_never_lists_pre_launch_mail(
        self, bus: Bus, marker: str | None
    ) -> None:
        # Review 6299088357, defect 2: no `.read` listed the whole inbox.
        last = self._launched_after(bus, 3)
        if marker is not None:
            bus.dir.write_read_marker(SESSION_PID, marker)
        bus.start()
        new = bus.mail()
        bus.pre(0)
        bus.stop("NO_TOOL_CALL")
        text = notice(bus.pre(0))
        assert f"{new} from" in text and "msg-0001 from" not in text
        assert text.count(" from agent-peer") == 1
        assert f'since_msg_id="{last}"' in text

    def test_an_upgraded_record_lists_nothing_old(self, bus: Bus) -> None:
        # A session running at upgrade: no reannounce_checked, launch point unknown.
        # Its first check takes the marker it finds as the launch point.
        last = self._launched_after(bus, 2)
        bus.put(bus.record.model_copy(update={"reannounce_checked": None}))
        bus.start()
        new = bus.mail()
        bus.pre(0)
        assert bus.record.reannounce_checked == last
        bus.stop("NO_TOOL_CALL")
        text = notice(bus.pre(0))
        assert f"{new} from" in text and text.count(" from agent-peer") == 1

    def test_pre_launch_mail_is_never_reannounced(self, bus: Bus) -> None:
        old = bus.mail()
        bus.put(
            make_record(SESSION_PID, agent_id=AGENT).model_copy(
                update={"announced_through": old, "reannounce_checked": old}
            )
        )
        bus.start()
        assert bus.pre(0) == "{}"


class TestConversationRule:
    def test_a_conversation_agy_no_longer_holds_is_ignored(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        bus.held = set()
        assert bus.pre(0) == "{}"
        assert bus.record.notice_pending is None

    def test_ignored_event_still_rolls_back_its_own_pending_notice(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.held = set()
        assert bus.pre(0) == "{}"
        assert bus.record.notice_pending is None

    def test_ignored_event_never_commits(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.held = set()
        bus.pre(1)
        bus.stop("NO_TOOL_CALL")
        rec = bus.record
        assert rec.announced_through is None and rec.notice_pending is not None

    def test_the_newly_shown_conversation_is_adopted(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.held = {OTHER}  # /clear
        text = notice(bus.pre(0, conv=OTHER))
        assert "msg-0001" in text
        rec = bus.record
        assert rec.conversation_id == OTHER and rec.conversation_seen_by == "PreInvocation"
        assert rec.notice_pending is not None and rec.notice_pending.conversation_id == OTHER

    def test_resumed_conversation_is_adopted_by_stop(self, bus: Bus) -> None:
        bus.start()
        bus.held = {OTHER}
        bus.stop(conv=OTHER)
        assert bus.record.conversation_seen_by == "Stop"

    def test_session_start_adoption_restores_the_fast_path(self, bus: Bus) -> None:
        # Review 6290568127: after /clear, SessionStart adopts the new conversation.
        # It must rewrite .fast after that write, or every later call runs Python.
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.read_all()
        bus.pre(1)  # commits; .fast is written
        assert bus.fast() != ""
        bus.held = {OTHER}  # /clear
        bus.start(OTHER)
        assert bus.record.conversation_id == OTHER
        for inv in range(3):
            assert bus.pre(inv, conv=OTHER) == "{}"
        st = bus.inbox.stat()
        assert bus.fast() == f"{st.st_size} {st.st_ino} {bus.inbox}\n"

    def test_both_held_is_ignored(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        bus.held = {CONV, OTHER}
        assert bus.pre(0, conv=OTHER) == "{}"
        assert bus.record.conversation_id == CONV

    def test_an_unreadable_lock_table_is_ignored_not_fallen_back(self, bus: Bus) -> None:
        bus.start()
        bus.mail()
        bus.unreadable = True
        assert bus.pre(0) == "{}"

    def test_lock_table_unavailable_falls_back_to_the_conversation_id(self, bus: Bus) -> None:
        rec = bus.record
        rec.lock_table = "unavailable: lsof reported no lock"
        bus.put(rec)
        bus.unreadable = True
        bus.start()
        assert bus.record.conversation_id == CONV
        bus.mail()
        assert "injectSteps" in bus.pre(0)
        assert bus.pre(0, conv=OTHER) == "{}", "PreInvocation never adopts in the fallback"
        bus.stop(conv=OTHER)
        assert bus.record.conversation_id == OTHER


def test_hard_limit_exits_with_os_exit_and_prints_once(tmp_path: Path) -> None:
    script = textwrap.dedent(
        """
        import time
        from spanreed.agy_hooks import Clock, Output, arm_hard_limit
        out = Output()
        clock = Clock(age_at_start=4.4)
        arm_hard_limit(clock, out)
        try:
            time.sleep(5)
        finally:
            print("finally ran")
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=10, check=False
    )
    assert done.stdout == "{}"
    assert done.returncode == 0

    script_printed = script.replace(
        "arm_hard_limit(clock, out)", "out.emit('X'); arm_hard_limit(clock, out)"
    )
    done = subprocess.run(
        [sys.executable, "-c", script_printed],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert done.stdout == "X"


SHIM = Path(__file__).resolve().parents[2] / "plugins" / "spanreed-agy" / "pre-invocation.sh"


class TestShim:
    """The POSIX ``sh`` shim never skips an event the Python hook would deliver on."""

    def _run(self, tmp_path: Path, env: dict[str, str]) -> str:
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        fake = bindir / "spanreed"
        fake.write_text("#!/bin/sh\nprintf PY\n")
        fake.chmod(0o755)
        full = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path), **env}
        return subprocess.run(
            ["/bin/sh", str(SHIM)], env=full, capture_output=True, text=True, check=True
        ).stdout

    def _setup(self, tmp_path: Path, fast: str | None) -> dict[str, str]:
        root = tmp_path / "state"
        (root / "agy").mkdir(parents=True)
        inbox = root / "inboxes" / "a b.jsonl"
        inbox.parent.mkdir()
        inbox.write_text('{"msg_id": "m"}\n')
        st = inbox.stat()
        if fast is not None:
            (root / "agy" / "42.fast").write_text(
                fast.format(size=st.st_size, ino=st.st_ino, path=inbox)
            )
        return {
            "SPANREED_STATE_ROOT": str(root),
            "SPANREED_AGY_SESSION": "42",
            "SPANREED_AGY_STAT": "gnu" if sys.platform.startswith("linux") else "bsd",
        }

    def test_match_skips_python(self, tmp_path: Path) -> None:
        env = self._setup(tmp_path, "{size} {ino} {path}\n")
        assert self._run(tmp_path, env) == "{}"

    @pytest.mark.parametrize(
        "fast", [None, "", "{size} {ino}\n", "1 {ino} {path}\n", "{size} 7 {path}\n"]
    )
    def test_anything_else_runs_python(self, tmp_path: Path, fast: str | None) -> None:
        env = self._setup(tmp_path, fast)
        assert self._run(tmp_path, env) == "PY"

    def test_grown_inbox_runs_python(self, tmp_path: Path) -> None:
        env = self._setup(tmp_path, "{size} {ino} {path}\n")
        inbox = Path(env["SPANREED_STATE_ROOT"]) / "inboxes" / "a b.jsonl"
        with inbox.open("a") as f:
            f.write('{"msg_id": "n"}\n')
        assert self._run(tmp_path, env) == "PY"

    def test_no_session_or_no_stat_form_runs_python(self, tmp_path: Path) -> None:
        env = self._setup(tmp_path, "{size} {ino} {path}\n")
        assert self._run(tmp_path, {**env, "SPANREED_AGY_SESSION": ""}) == "PY"
        assert self._run(tmp_path, {**env, "SPANREED_AGY_STAT": ""}) == "PY"

    def test_python_hook_writes_what_the_shim_reads(self, bus: Bus, tmp_path: Path) -> None:
        bus.start()
        bus.mail()
        bus.pre(0)
        bus.read_all()
        bus.pre(1)
        env = {
            "SPANREED_STATE_ROOT": str(bus.root),
            "SPANREED_AGY_SESSION": str(SESSION_PID),
            "SPANREED_AGY_STAT": "gnu" if sys.platform.startswith("linux") else "bsd",
        }
        assert self._run(tmp_path, env) == "{}"
        bus.mail()
        assert self._run(tmp_path, env) == "PY"


HOOKS_JSON = SHIM.parent / "hooks.json"


def _hook_commands() -> list[str]:
    events = json.loads(HOOKS_JSON.read_text())["spanreed"]
    return [hook["command"] for hooks in events.values() for hook in hooks]


@pytest.mark.parametrize("command", _hook_commands())
@pytest.mark.parametrize("shell", ["sh", "dash", "bash", "zsh"])
def test_every_hook_runs_as_a_child_of_agy(tmp_path: Path, command: str, shell: str) -> None:
    """agy runs a hook as ``sh -c <command>``, and the hook counts only when its
    parent is agy (find_session). Ubuntu's dash 0.5.12 forks even for one simple
    command, so without ``exec`` the parent is that ``sh`` (findings.md, Test 20).
    The fake ``spanreed`` prints its parent pid, which must be this process's."""
    # The behaviour below shows the bug only on a forking shell, which this host's
    # may not be, so the rule is also checked as written.
    assert command.startswith("exec "), command
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell} here")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "spanreed"
    fake.write_text('#!/bin/sh\nprintf %s "$PPID"\n')
    fake.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    done = subprocess.run(
        [shell, "-c", command],
        cwd=SHIM.parent,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout == str(os.getpid())


REMINDED = re.compile(r"^  - (msg-\d+) from", re.M)


@pytest.mark.parametrize("seed", range(300))
def test_no_message_is_reminded_twice(
    seed: int, state_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Property (review 6299088357): across random sequences of mail, model calls,
    commits and rollbacks, reads, /clear, late hooks and a corrupt ``.read``, every
    message appears in at most one reminder, and pre-launch mail in none."""
    rng = random.Random(seed)
    bus = Bus(state_root, monkeypatch)
    pre_launch = {bus.mail() for _ in range(rng.randint(0, 3))}
    if pre_launch:
        last = f"msg-{bus.n:04d}"
        bus.put(
            bus.record.model_copy(update={"announced_through": last, "reannounce_checked": last})
        )
    conv, other = CONV, OTHER
    bus.start(conv)
    inv = 0
    reminded: dict[str, int] = {}
    for _ in range(40):
        op = rng.choice(
            [
                "mail",
                "mail",
                "call",
                "call",
                "turn",
                "stop",
                "cancel",
                "read",
                "clear",
                "late",
                "corrupt",
            ]
        )
        out = ""
        announced = None
        if op == "mail":
            bus.mail()
        elif op == "call":
            inv += 1
            out = bus.pre(inv, conv=conv)
        elif op == "turn":
            inv = 0
            announced = bus.record.announced_through
            out = bus.pre(0, conv=conv)
        elif op == "stop":
            bus.stop("NO_TOOL_CALL", conv=conv)
        elif op == "cancel":
            bus.stop("USER_CANCELED", conv=conv)
        elif op == "read" and bus.n:
            bus.dir.write_read_marker(SESSION_PID, f"msg-{rng.randint(1, bus.n):04d}")
        elif op == "clear":
            conv, other = other, conv
            bus.held = {conv}
            bus.start(conv)
            inv = 0
        elif op == "late":
            out = bus.pre(0, conv=conv, clock=Clock(age_at_start=3.5))
        elif op == "corrupt":
            bus.dir.write_read_marker(SESSION_PID, "\x00not a msg id")
        if out and out != "{}":
            text = notice(out)
            if text.startswith("spanreed: reminder"):
                # Re-announced: listed at or before the marker; later lines are new.
                assert announced is not None, "a reminder outside a turn's first call"
                for msg_id in REMINDED.findall(text):
                    if msg_id <= announced:
                        reminded[msg_id] = reminded.get(msg_id, 0) + 1
    assert all(n == 1 for n in reminded.values()), reminded
    assert not pre_launch & set(reminded), "pre-launch mail was reminded"
