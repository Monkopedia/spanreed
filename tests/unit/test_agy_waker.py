"""The waker (#140, stage 3): launch checks, wake states, rings and their backoff.

architecture.md, "Antigravity sessions": "How wake is chosen", "When the waker
rings", "Retries, and when it gives up", "Status" and "Version policy". Every
read the waker makes is faked here: the server, the lock table, liveness and the
clock. The real readers are tested in ``test_agy_platform.py`` and ``test_agy_api.py``.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spanreed import agy_api
from spanreed.agy_launcher import VersionCheck, prepare
from spanreed.agy_platform import LivenessState
from spanreed.agy_record import AgyRecord, NoticePending
from spanreed.agy_waker import Waker
from spanreed.store import StateStore

CONV = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
PORT = 4242
AGENT = "agent-lab"


class FakeServer:
    """Answers like agy 1.5.28 (findings.md, Test 15), unless told otherwise."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.run_state: str | None = "RUN_STATE_IDLE"
        self.status_reply: agy_api.Reply | None = None
        self.ring_status = 200
        self.broken: set[str] = set()

    def __call__(
        self, port: int, path: str, headers: dict[str, str], body: dict[str, Any]
    ) -> agy_api.Reply:
        method = path.rsplit("/", 1)[1]
        self.calls.append((method, body))
        if port != PORT:
            return agy_api.Reply(0, None, "ConnectionRefusedError")
        token = headers.get("x-codeium-csrf-token") or headers.get("x-antigravity-csrf-token")
        if method in self.broken:
            return agy_api.Reply(404, None, "404 page not found")
        if token is None:
            return _json(401, {"code": "unauthenticated", "message": "missing token"})
        if method == "Heartbeat":
            return _json(200, {"lastExtensionHeartbeat": "0"})
        if method == "SendAgentMessage":
            for name in agy_api.SEND_FIELDS:
                if body.get(name) == 0:
                    return _json(
                        400,
                        {
                            "code": "invalid_argument",
                            "message": f"proto: invalid value for string field {name}: 0 (err-1)",
                        },
                    )
            if not body.get("content"):
                return _json(400, {"code": "invalid_argument", "message": "content is required"})
            return _json(self.ring_status, {})
        if method == "GetConversation":
            if body["conversationId"] not in (CONV, OTHER):
                return _json(404, {"code": "not_found", "message": "no such conversation"})
            if self.status_reply is not None:
                return self.status_reply
            return _json(200, {"conversation": {"state": {"runState": self.run_state}}})
        return agy_api.Reply(404, None, "404 page not found")

    def rings(self) -> list[dict[str, Any]]:
        return [b for m, b in self.calls if m == "SendAgentMessage" and b.get("content")]


def _json(status: int, body: dict[str, Any]) -> agy_api.Reply:
    return agy_api.Reply(status, body, json.dumps(body))


class Rig:
    def __init__(self, store: StateStore, tmp_path: Path, *, tested: bool = True) -> None:
        self.store = store
        self.server = FakeServer()
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        self.alive: LivenessState = "alive"
        self.held: set[str] | None = {CONV}
        self.ports: list[int] | None = [PORT, PORT + 1]
        self.selftest: str | None = None
        self.n = 0

        def version(_path: str) -> VersionCheck:
            return VersionCheck("1.5.28" if tested else "9.9.9", tested, None)

        def which(_name: str) -> str:
            return "/opt/bin/agy"

        self.pid = os.getpid()
        prepare(
            store,
            name="lab",
            agy_args=[],
            cwd=tmp_path,
            environ={},
            pid=self.pid,
            which=which,
            version_check=version,
        )
        self.waker = Waker(
            self.pid,
            store.root,
            http=self.server,
            now=lambda: self.now,
            mono=lambda: self.now.timestamp(),
            sleep=self.advance_s,
            liveness=lambda _p, _s: self.alive,
            presence=lambda _p: self.held,
            ports=lambda _p: self.ports,
            selftest=lambda _d: self.selftest,
        )

    def advance_s(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    @property
    def record(self) -> AgyRecord:
        record = self.store.agy.read(self.pid)
        assert record is not None
        return record

    def edit(self, **fields: Any) -> None:
        with self.store.agy.lock(self.pid, timeout=1):
            record = self.record
            for k, v in fields.items():
                setattr(record, k, v)
            self.store.agy.write(record)

    def row(self) -> tuple[str | None, str | None, str | None]:
        (agent,) = [a for a in self.store.list_agents() if a.agent_id == AGENT]
        assert agent.agy is not None
        return agent.agy.wake, agent.agy.note, agent.status

    def mail(self) -> str:
        self.n += 1
        msg_id = f"msg-{self.n:04d}"
        line = {
            "msg_id": msg_id,
            "from_agent": "agent-peer",
            "to_agent": AGENT,
            "body": "SECRET BODY",
            "ts": self.now.isoformat(),
        }
        inbox = self.store.inbox_path(AGENT)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        with inbox.open("a") as f:
            f.write(json.dumps(line) + "\n")
        return msg_id

    def converse(self) -> None:
        """A hook recorded the conversation."""
        self.edit(conversation_id=CONV)

    def commit(self, through: str) -> None:
        """What a hook's commit does to the waker's fields."""
        self.edit(announced_through=through, notice_pending=None, rings_undelivered=0)

    def cycle(self, seconds: float = 2.0) -> bool:
        keep = self.waker.cycle()
        self.advance_s(seconds)
        return keep


@pytest.fixture
def rig(store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    # The row's own liveness and the overlay read the real pid: this test process,
    # alive, with the waker pid recorded as this process too.
    rig = Rig(store, tmp_path)
    rig.edit(waker_pid=os.getpid(), waker_pid_start=rig.record.pid_start)
    return rig


# ---------------------------------------------------------------- launch


class TestLaunch:
    def test_everything_passes_but_no_conversation_yet(self, rig: Rig) -> None:
        rig.waker.launch()
        rec = rig.record
        assert rec.port == PORT and rec.lock_table == "available"
        assert rec.probe is not None and set(rec.probe.values()) == {"pass"}
        assert rec.wake == "no_conversation"
        assert rig.row()[0] == "no_conversation"

    def test_a_tested_version_with_a_conversation_is_on(self, rig: Rig) -> None:
        rig.converse()
        rig.waker.launch()
        assert rig.record.wake == "on" and rig.row()[:2] == ("on", None)

    def test_an_untested_version_is_on_untested(self, store: StateStore, tmp_path: Path) -> None:
        rig = Rig(store, tmp_path, tested=False)
        rig.converse()
        rig.waker.launch()
        assert rig.record.wake == "on_untested"
        assert "9.9.9" in (rig.record.note or "")

    def test_no_port_is_off(self, rig: Rig) -> None:
        rig.ports = [PORT + 1]
        rig.waker.launch()
        rec = rig.record
        assert rec.wake == "off" and "ports: no port answered Heartbeat" in (rec.note or "")
        assert "restart with `spanreed agy`" in (rec.note or "")

    def test_two_ports_answering_is_off_not_a_guess(self, rig: Rig) -> None:
        def ports_both(_p: int) -> list[int]:
            return [PORT, PORT]

        rig.waker._ports = ports_both  # pyright: ignore[reportPrivateUsage]
        rig.waker.launch()
        assert rig.record.wake == "off" and "not guessing" in (rig.record.note or "")

    def test_a_failed_probe_check_is_off_and_named(self, rig: Rig) -> None:
        rig.server.broken = {"SendAgentMessage"}
        rig.waker.launch()
        note = rig.record.note or ""
        assert rig.record.wake == "off"
        assert "send_method" in note and "send_fields" in note

    def test_only_get_conversation_failing_is_blind(self, rig: Rig) -> None:
        rig.server.broken = {"GetConversation"}
        rig.waker.launch()
        assert rig.record.wake == "blind"
        assert "get_conversation" in (rig.record.note or "")

    def test_a_failed_lock_self_test_is_off_and_unavailable(self, rig: Rig) -> None:
        rig.selftest = "the reader did not see the test child's lock"
        rig.waker.launch()
        rec = rig.record
        assert rec.wake == "off"
        assert rec.lock_table == "unavailable: the reader did not see the test child's lock"

    def test_the_log_has_no_token(self, store: StateStore, tmp_path: Path) -> None:
        rig = Rig(store, tmp_path)
        log = io.StringIO()
        rig.waker._log = log  # pyright: ignore[reportPrivateUsage]
        rig.converse()
        rig.waker.launch()
        rig.mail()
        rig.cycle()
        token = store.agy.read_token(rig.pid)
        assert token and token not in log.getvalue()
        assert "probe heartbeat: pass" in log.getvalue() and "rang" in log.getvalue()
        assert "SECRET BODY" not in log.getvalue()


# ---------------------------------------------------------------- the log


class TestLog:
    """A condition that lasts is not logged again on each cycle (#180)."""

    @pytest.fixture
    def log(self, live: Rig) -> io.StringIO:
        log = io.StringIO()
        live.waker._log = log  # pyright: ignore[reportPrivateUsage]
        return log

    @staticmethod
    def texts(log: io.StringIO) -> list[str]:
        return [line.split(" ", 1)[1] for line in log.getvalue().splitlines()]

    def test_a_failing_status_read_is_logged_once_and_its_recovery_counted(
        self, live: Rig, log: io.StringIO
    ) -> None:
        live.server.status_reply = agy_api.Reply(500, None, "internal")
        for _ in range(50):
            live.cycle()
        failing = "status unreadable: HTTP 500 internal"
        assert self.texts(log) == [failing, f"wake blind: {failing}"]
        live.server.status_reply = None
        for _ in range(3):
            live.cycle()
        assert self.texts(log)[2:] == [
            "status read recovered: RUN_STATE_IDLE, after 50 failed read(s), the first 100 s ago",
            "wake on",
        ]

    def test_a_changed_status_error_is_logged(self, live: Rig, log: io.StringIO) -> None:
        live.server.status_reply = agy_api.Reply(500, None, "internal")
        for _ in range(3):
            live.cycle()
        live.server.status_reply = None
        live.server.run_state = "RUN_STATE_NEW"
        for _ in range(3):
            live.cycle()
        reads = [t for t in self.texts(log) if t.startswith("status")]
        assert reads == [
            "status unreadable: HTTP 500 internal",
            "status unreadable: runState 'RUN_STATE_NEW' (changed, after 3 failed read(s), the first 6 s ago)",
        ]
        live.server.run_state = "RUN_STATE_IDLE"
        live.cycle()
        assert any("after 6 failed read(s), the first 12 s ago" in t for t in self.texts(log))

    @staticmethod
    def rpc_error(n: int, status: int = 500, code: str = "internal") -> agy_api.Reply:
        return _json(status, {"code": code, "message": f"RPC error (error ID: {n:08x})"})

    def test_an_error_id_that_differs_on_every_read_is_not_a_change(
        self, live: Rig, log: io.StringIO
    ) -> None:
        for n in range(50):
            live.server.status_reply = self.rpc_error(n)
            live.cycle()
        first = f"status unreadable: {self.rpc_error(0).describe()}"
        assert self.texts(log) == [first, f"wake blind: {first}"]
        assert "00000031" in (live.row()[1] or "")  # the row has the latest text

    def test_another_kind_of_failure_is_logged_on_both_lines(
        self, live: Rig, log: io.StringIO
    ) -> None:
        kinds: list[Callable[[int], agy_api.Reply]] = [
            self.rpc_error,
            lambda n: self.rpc_error(n, code="unavailable"),
            lambda n: self.rpc_error(n, status=503, code="unavailable"),
            lambda _n: agy_api.Reply(0, None, "TimeoutError"),
            lambda _n: agy_api.Reply(0, None, "ConnectionRefusedError"),
        ]
        for i, kind in enumerate(kinds):
            for n in range(5):
                live.server.status_reply = kind(10 * i + n)
                live.cycle()
        texts = self.texts(log)
        assert len([t for t in texts if t.startswith("status unreadable")]) == len(kinds)
        assert len([t for t in texts if t.startswith("wake blind")]) == len(kinds)
        assert len(texts) == 2 * len(kinds)

    def test_another_blind_reason_is_logged_while_the_error_id_varies(
        self, live: Rig, log: io.StringIO
    ) -> None:
        for n in range(15):
            live.held = None if 5 <= n < 10 else {CONV}
            live.server.status_reply = self.rpc_error(n)
            live.cycle()
        wakes = [t for t in self.texts(log) if t.startswith("wake")]
        assert ["presence lock unreadable" in t for t in wakes] == [False, True, False]

    def test_a_second_failure_after_a_recovery_is_logged_again(
        self, live: Rig, log: io.StringIO
    ) -> None:
        for _ in range(2):
            live.server.status_reply = agy_api.Reply(500, None, "internal")
            live.cycle()
            live.cycle()
            live.server.status_reply = None
            live.cycle()
        reads = [t for t in self.texts(log) if t.startswith("status")]
        assert (
            reads
            == [
                "status unreadable: HTTP 500 internal",
                "status read recovered: RUN_STATE_IDLE, after 2 failed read(s), the first 4 s ago",
            ]
            * 2
        )

    def test_a_stalled_turn_is_logged_once_while_the_row_counts_minutes(
        self, live: Rig, log: io.StringIO
    ) -> None:
        live.server.run_state = "RUN_STATE_RUNNING"
        live.mail()
        for _ in range(21):
            live.cycle(60.0)
        assert live.row()[:2] == ("stalled", "turn running for 20 min with mail waiting")
        assert self.texts(log) == ["wake stalled: turn running for 10 min with mail waiting"]
        m = live.mail()
        live.commit(m)
        live.cycle()
        assert self.texts(log)[1:] == [
            "wake on (was stalled: turn running for 20 min with mail waiting)"
        ]


# ---------------------------------------------------------------- the cycle


@pytest.fixture
def live(rig: Rig) -> Rig:
    rig.converse()
    rig.waker.launch()
    return rig


class TestRinging:
    def test_idle_with_mail_rings_once_with_a_doorbell(self, live: Rig) -> None:
        m = live.mail()
        live.cycle()
        (ring,) = live.server.rings()
        assert ring["recipient"] == CONV and ring["senderId"] == "spanreed"
        assert ring["displayTitle"] == f"spanreed: mail for {AGENT}"
        assert m in ring["content"] and "SECRET BODY" not in ring["content"]
        policy = live.store.root / "disposition-policy.md"
        assert ring["content"].endswith(f"read the policy at {policy}, then act on it.")
        assert live.record.rings_undelivered == 1

    def test_no_mail_no_ring(self, live: Rig) -> None:
        live.cycle()
        assert live.server.rings() == []

    def test_announced_but_unread_mail_never_rings(self, live: Rig) -> None:
        """G19 (#171): the re-announcement waits for the next turn; the waker never
        rings for mail that was announced, read or not."""
        m = live.mail()
        live.commit(m)
        for _ in range(3):
            live.cycle(30.0)
        assert live.server.rings() == []

    def test_a_running_turn_is_not_rung(self, live: Rig) -> None:
        live.server.run_state = "RUN_STATE_RUNNING"
        live.mail()
        live.cycle()
        assert live.server.rings() == []
        assert live.row()[2] == "working"

    def test_status_is_written_from_run_state(self, live: Rig) -> None:
        live.cycle()
        assert live.row()[2] == "idle"
        live.server.run_state = "RUN_STATE_CANCELLING"
        live.cycle()
        assert live.row()[2] == "working"

    def test_backoff_then_off_after_three_rings(self, live: Rig) -> None:
        live.mail()
        live.cycle()  # ring 1
        for _ in range(7):  # checked at 2 s to 14 s after the ring: under 15 s
            live.cycle()
        assert len(live.server.rings()) == 1
        live.cycle(seconds=0)  # 16 s after the ring
        assert len(live.server.rings()) == 2
        live.advance_s(59)
        live.cycle(seconds=0)
        assert len(live.server.rings()) == 2
        live.advance_s(1)
        live.cycle(seconds=0)  # ring 3, 60 s after ring 2
        assert len(live.server.rings()) == 3
        live.advance_s(239)
        live.cycle(seconds=0)
        assert live.record.wake == "on"
        live.advance_s(1)
        live.cycle(seconds=0)
        rec = live.record
        assert rec.wake == "off" and len(live.server.rings()) == 3
        assert "3 rings in a row" in (rec.note or "")
        assert "accepted (200) but no turn delivered the mail" in (rec.note or "")
        assert live.row()[0] == "off"

    def test_a_commit_resets_the_count(self, live: Rig) -> None:
        m = live.mail()
        live.cycle()
        live.commit(m)
        live.cycle()
        assert live.record.rings_undelivered == 0
        live.mail()
        live.cycle()
        assert len(live.server.rings()) == 2  # at once: the backoff started over

    def test_nothing_past_the_marker_resets_the_count(self, live: Rig) -> None:
        m = live.mail()
        live.edit(announced_through=m, rings_undelivered=2)
        live.cycle()
        assert live.record.rings_undelivered == 0

    def test_a_pending_notice_is_still_undelivered(self, live: Rig) -> None:
        m = live.mail()
        live.edit(notice_pending=NoticePending(through=m, invocation_num=0, conversation_id=CONV))
        live.cycle()
        assert len(live.server.rings()) == 1

    def test_a_failed_ring_names_its_answer_when_off(self, live: Rig) -> None:
        live.server.ring_status = 500
        live.mail()
        live.cycle()
        for delay in (15, 60, 240):
            live.advance_s(delay)
            live.cycle(seconds=0)
        assert live.record.wake == "off"
        assert "HTTP 500" in (live.record.note or "")

    def test_off_is_terminal(self, live: Rig) -> None:
        live.edit(wake="off", note="x")
        live.mail()
        live.cycle()
        assert live.record.wake == "off" and live.server.rings() == []
        assert not [c for c in live.server.calls if c[0] == "GetConversation"][1:]

    def test_marker_missing_from_the_inbox_is_noted(self, live: Rig) -> None:
        live.edit(announced_through="msg-gone")
        live.mail()
        live.cycle()
        assert "msg-gone is no longer in the inbox" in (live.record.note or "")
        (ring,) = live.server.rings()
        assert "since_msg_id" not in ring["content"]


class TestStates:
    def test_lock_not_held_is_held_and_not_rung(self, live: Rig) -> None:
        live.held = {OTHER}
        live.mail()
        live.cycle()
        assert live.record.wake == "held" and live.server.rings() == []
        assert "no longer open" in (live.record.note or "")

    def test_two_locks_is_held(self, live: Rig) -> None:
        live.held = {CONV, OTHER}
        live.cycle()
        assert live.record.wake == "held" and "2 presence locks" in (live.record.note or "")

    def test_back_to_live_when_the_lock_returns(self, live: Rig) -> None:
        live.held = set()
        live.cycle()
        live.held = {CONV}
        live.cycle()
        assert live.record.wake == "on"

    def test_unreadable_lock_table_is_blind_and_not_rung(self, live: Rig) -> None:
        live.held = None
        live.mail()
        live.cycle()
        assert live.record.wake == "blind" and live.server.rings() == []
        assert live.record.note == "presence lock unreadable"

    def test_unknown_liveness_is_blind_and_deletes_nothing(self, live: Rig) -> None:
        live.alive = "unknown"
        live.cycle()
        assert live.record.wake == "blind" and "liveness unreadable" in (live.record.note or "")

    def test_dead_agy_deletes_the_session_and_exits(self, live: Rig) -> None:
        live.alive = "dead"
        assert live.cycle() is False
        assert live.store.agy.read(live.pid) is None
        assert live.store.agy.read_token(live.pid) is None

    def test_unreadable_inbox_is_blind(self, live: Rig) -> None:
        inbox = live.store.inbox_path(AGENT)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.mkdir()  # reading a directory fails
        live.cycle()
        assert live.record.wake == "blind" and "inbox unreadable" in (live.record.note or "")

    def test_unknown_run_state_is_blind_and_rings_without_the_idle_check(self, live: Rig) -> None:
        live.server.run_state = "RUN_STATE_SOMETHING_NEW"
        live.mail()
        live.cycle()
        assert live.record.wake == "blind"
        assert "RUN_STATE_SOMETHING_NEW" in (live.record.note or "")
        assert len(live.server.rings()) == 1
        assert live.record.rings_undelivered == 0  # a 200 does not count while blind
        live.cycle()
        assert len(live.server.rings()) == 1  # but it is still backed off

    def test_blind_counts_only_failed_rings(self, live: Rig) -> None:
        live.server.status_reply = agy_api.Reply(0, None, "TimeoutError")
        live.server.ring_status = 503
        live.mail()
        live.cycle()
        for delay in (15, 60, 240):
            live.advance_s(delay)
            live.cycle(seconds=0)
        assert live.record.wake == "off" and "HTTP 503" in (live.record.note or "")

    def test_a_hook_commit_resets_the_blind_backoff(self, live: Rig) -> None:
        live.server.run_state = "RUN_STATE_SOMETHING_NEW"
        m = live.mail()
        live.cycle()
        live.advance_s(15)
        live.cycle(seconds=0)  # ring 2: the next delay would be 60 s
        assert len(live.server.rings()) == 2
        live.commit(m)
        live.mail()  # new mail already waiting when the cycle sees the commit
        live.cycle(seconds=0)
        assert len(live.server.rings()) == 3  # at once, not 60 s later

    def test_the_first_blind_ring_waits_15_s_after_a_live_ring(self, live: Rig) -> None:
        live.mail()
        live.cycle()  # a live ring
        live.server.run_state = "RUN_STATE_SOMETHING_NEW"
        live.cycle()
        assert live.record.wake == "blind" and len(live.server.rings()) == 1
        live.advance_s(13)
        live.cycle(seconds=0)
        assert len(live.server.rings()) == 2

    def test_a_failed_blind_ring_takes_no_second_record_lock(
        self, live: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live.server.run_state = "RUN_STATE_SOMETHING_NEW"
        live.server.ring_status = 503
        live.mail()
        calls: list[int] = []
        real = live.waker._rmw  # pyright: ignore[reportPrivateUsage]

        def counting(change: Callable[[AgyRecord], None]) -> AgyRecord | None:
            calls.append(1)
            return real(change)

        monkeypatch.setattr(live.waker, "_rmw", counting)
        live.cycle()
        assert len(live.server.rings()) == 1 and calls == [1]
        assert live.record.rings_undelivered == 0
        live.cycle()  # counted at the next cycle's one write
        assert calls == [1, 1] and live.record.rings_undelivered == 1

    def test_a_failed_blind_ring_is_not_counted_after_a_commit(self, live: Rig) -> None:
        live.server.run_state = "RUN_STATE_SOMETHING_NEW"
        live.server.ring_status = 503
        m = live.mail()
        live.cycle()
        live.commit(m)
        live.cycle()
        assert live.record.rings_undelivered == 0

    def test_status_is_not_written_while_blind(self, live: Rig) -> None:
        live.cycle()
        assert live.row()[2] == "idle"
        live.server.run_state = "RUN_STATE_RUNNING"
        live.held = None
        live.cycle()
        assert live.row()[2] == "idle"

    def test_stalled_after_ten_minutes_running_with_mail(self, live: Rig) -> None:
        live.server.run_state = "RUN_STATE_RUNNING"
        live.cycle()
        live.mail()  # the clock counts from the later of the two
        live.advance_s(599)
        live.cycle(seconds=0)
        assert live.record.wake == "on"
        live.advance_s(1)
        live.cycle(seconds=0)
        assert live.record.wake == "stalled"
        assert live.record.note == "turn running for 10 min with mail waiting"
        live.server.run_state = "RUN_STATE_IDLE"
        live.cycle()
        assert live.record.wake == "on"

    def test_record_lock_held_three_cycles_is_blind_on_the_row(
        self, live: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def missed(_change: object) -> None:
            return None  # the record lock was not taken within 1 s

        monkeypatch.setattr(live.waker, "_rmw", missed)
        live.mail()
        live.cycle()
        live.cycle()
        assert live.row()[0] == "on"  # two misses are tolerated
        live.cycle()
        assert live.row()[:2] == ("blind", "record lock held")
        assert live.server.rings() == []

    def test_unexpected_error_sets_off_and_exits(
        self, live: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom() -> bool:
            raise RuntimeError("surprise")

        monkeypatch.setattr(live.waker, "launch", lambda: None)
        monkeypatch.setattr(live.waker, "cycle", boom)
        monkeypatch.setattr(live.waker, "watchdog", lambda: None)
        assert live.waker.run() == 1
        assert live.record.wake == "off" and live.row()[0] == "off"
