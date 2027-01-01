"""The waker: one per ``agy`` process, ringing an idle session when mail waits (#140).

The design is ``docs/architecture.md``: "Delivery" (the ring only wakes; the
hook delivers), "Invariants" 2 (every step bounded), "How wake is chosen",
"When the waker rings", "Retries, and when it gives up" and "Status". The
launcher double-forks it, so it is reparented away from ``agy`` and outside the
terminal's process group, and runs it as ``python -m spanreed.agy_waker <pid>``.

It owns ``wake``, ``note``, ``running_since``, ``last_ring_at`` and
``rings_undelivered`` in the record (the last shared with the hooks, which
reset it on a commit), writes the registry row's ``agy`` field and ``status``,
and never writes the delivery marker.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from spanreed import agy_api, agy_platform
from spanreed.agy_hooks import notice_text
from spanreed.agy_record import AgyDir, AgyRecord, InboxLine, LockTimeout, read_past
from spanreed.protocol import AgyRow

CYCLE_SLEEP_S = 2.0
WATCHDOG_S = 15.0
LOCK_WAIT_S = 1.0
SUBPROCESS_TIMEOUT_S = 3.0
LOCK_MISSES_TO_BLIND = 3
RING_DELAYS_S = (15.0, 60.0, 240.0)
"""After the first ring: wait 15 s, then 60 s, then 240 s. A third ring followed
by 240 s with no delivery makes wake ``off`` (G14)."""
STALLED_AFTER_S = 600.0
PORT_SEARCH_S = 15.0
RESTART = "restart with `spanreed agy`"
NO_CONVERSATION = (
    "no_conversation",
    "no conversation yet: mail waits for the session's first prompt",
)


def _liveness(pid: int, start: int | None) -> agy_platform.LivenessState:
    return agy_platform.liveness(pid, start)


def _presence(pid: int) -> set[str] | None:
    return agy_platform.presence_locks_held(pid, timeout=SUBPROCESS_TIMEOUT_S)


def _ports(pid: int) -> list[int] | None:
    return agy_platform.listen_ports(pid, timeout=SUBPROCESS_TIMEOUT_S)


def _selftest(workdir: Path) -> str | None:
    return agy_platform.lock_table_selftest(workdir)


@dataclass
class Reads:
    """What one cycle read, before taking the record lock."""

    alive: agy_platform.LivenessState
    held: set[str] | None = None
    lines: list[InboxLine] | None = None
    marker_found: bool = True
    run_state: str | None = None
    status_reason: str | None = None
    status_kind: str | None = None
    """``status_reason`` without what differs on every read (an error id)."""
    blind: list[str] = field(default_factory=lambda: list[str]())


@dataclass
class Plan:
    """What a cycle's record write decided, acted on after the lock is released."""

    wake: str = ""
    note: str | None = None
    ring: bool = False
    lines: list[InboxLine] = field(default_factory=lambda: list[InboxLine]())
    conversation: str | None = None
    since: str | None = None
    marker: str | None = None


class Waker:
    def __init__(
        self,
        pid: int,
        state_root: Path,
        *,
        log: TextIO | None = None,
        http: agy_api.PostFn = agy_api.post,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        mono: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        liveness: Callable[[int, int | None], agy_platform.LivenessState] | None = None,
        presence: Callable[[int], set[str] | None] | None = None,
        ports: Callable[[int], list[int] | None] | None = None,
        selftest: Callable[[Path], str | None] | None = None,
    ) -> None:
        from spanreed.store import StateStore

        self.pid = pid
        self.store = StateStore(state_root)
        self.dir = AgyDir(state_root / "agy")
        self._log = log
        self._http = http
        self._now = now
        self._mono = mono
        self._sleep = sleep
        self._liveness = liveness or _liveness
        self._presence = presence or _presence
        self._ports = ports or _ports
        self._selftest = selftest or _selftest
        record = self.dir.read(pid)
        if record is None:
            raise RuntimeError(f"agy/{pid}.json is missing")
        self.agent_id = record.agent_id
        self.pid_start = record.pid_start
        self.agy_version = record.agy_version
        self.inbox = self.store.inbox_path(record.agent_id)
        token = self.dir.read_token(pid)
        if token is None:
            raise RuntimeError(f"agy/{pid}.token is missing")
        self._token = token
        self.server: agy_api.Server | None = None
        self.live_value = "on" if record.version_tested else "on_untested"
        self.lock_misses = 0
        self.blind_rings = 0
        """Rings sent while ``blind`` for the status alone: they set the backoff but
        do not count toward the limit, where only failed rings count."""
        self.marker_seen: str | None = record.announced_through
        self.failed_blind_ring: tuple[str | None] | None = None
        """The marker a failed blind ring was sent at, counted at the next record write."""
        self.last_row: AgyRow | None = None
        self.last_logged: tuple[str, str | None] | None = None
        """The wake and the log key of the last ``wake`` line (:meth:`_log_key`)."""
        self.last_status: str | None = None
        self.last_ring_result = ""
        self.status_failing: str | None = None
        """The kind of failure the status read last had; ``None`` while it works."""
        self.status_failures = 0
        self.status_failing_since = 0.0
        self.cycle_started: float | None = None

    # ------------------------------------------------------------ logging

    def log(self, text: str) -> None:
        if self._log is not None:
            self._log.write(f"{self._now().isoformat()} {text}\n")
            self._log.flush()

    # ------------------------------------------------------------ writes

    def _rmw(self, change: Callable[[AgyRecord], None]) -> AgyRecord | None:
        """Read-modify-write the record under its lock (1 s). ``None`` on a lock miss."""
        try:
            with self.dir.lock(self.pid, timeout=LOCK_WAIT_S):
                record = self.dir.read(self.pid)
                if record is None:
                    return None
                change(record)
                self.dir.write(record)
        except LockTimeout:
            return None
        return record

    def _publish(self, wake: str, note: str | None, log_key: str | None = None) -> None:
        """Write the row when it changes, and log when the wake or ``log_key`` (the
        note, if not given) does."""
        row = AgyRow(wake=wake, note=note)
        was = self.last_row
        if row != was:
            self.store.set_agy_wake(self.agent_id, self.pid, self.pid_start, row)
            self.last_row = row
        logged = (wake, note if log_key is None else log_key)
        if logged != self.last_logged:
            ended = f" (was stalled: {was.note})" if was and was.wake == "stalled" else ""
            self.log(f"wake {wake}" + (f": {note}" if note else "") + ended)
            self.last_logged = logged

    @staticmethod
    def _log_key(wake: str, note: str | None, reads: Reads) -> str | None:
        """The note without the parts that change while the state does not (#180): the
        minutes of a stall, and the error id in a failed status read."""
        if wake == "stalled":
            return ""
        if wake == "blind" and reads.status_kind is not None:
            return "; ".join(
                reads.status_kind if b == reads.status_reason else b for b in reads.blind
            )
        return note

    def _log_status_read(self, reads: Reads) -> None:
        """Log a failing status read when it starts, when the kind of failure changes
        and when it recovers, not each cycle (#180): the log is kept, and a session can
        sit in ``blind`` for days."""
        reason, state = reads.status_reason, reads.run_state
        if reason is None:
            if self.status_failing is not None:
                self.log(f"status read recovered: {state}, after {self._status_failed_for()}")
            self.status_failing = None
            self.status_failures = 0
            return
        if self.status_failing is None:
            self.status_failing_since = self._mono()
            self.log(reason)
        elif reads.status_kind != self.status_failing:
            self.log(f"{reason} (changed, after {self._status_failed_for()})")
        self.status_failing = reads.status_kind
        self.status_failures += 1

    def _status_failed_for(self) -> str:
        seconds = int(self._mono() - self.status_failing_since)
        return f"{self.status_failures} failed read(s), the first {seconds} s ago"

    # ------------------------------------------------------------ launch

    def launch(self) -> None:
        """The launch checks: liveness, the lock reader, the port, the probe."""
        reasons: list[str] = []
        lock_table = "available"
        if agy_platform.start_time(self.pid) is None:
            reasons.append("liveness: agy's start time cannot be read on this platform")
        failure = self._selftest(self.dir.path)
        if failure is not None:
            lock_table = f"unavailable: {failure}"
            reasons.append(f"lock_table: {failure}")
        port, why = agy_api.wait_for_port(
            lambda: self._ports(self.pid),
            self._token,
            within_s=PORT_SEARCH_S,
            http=self._http,
            sleep=self._sleep,
            now=self._mono,
        )
        probe: dict[str, str] | None = None
        if port is None:
            reasons.append(f"ports: {why}")
        else:
            self.server = agy_api.Server(port, self._token, http=self._http)
            probe = agy_api.probe(self.server)
            for name, result in probe.items():
                self.log(f"probe {name}: {result}")
        failed = [n for n, r in (probe or {}).items() if r != "pass"]
        if reasons or [n for n in failed if n != "get_conversation"]:
            wake = "off"
            parts = reasons + [f"probe {n} failed: {(probe or {})[n]}" for n in failed]
            note = "; ".join(parts) + f". Mail is shown at the next turn, not rung; {RESTART}."
        elif failed:
            wake = "blind"
            note = f"status unreadable: probe get_conversation failed: {(probe or {})['get_conversation']}"
        else:
            wake = self.live_value
            note = self._live_note()

        def change(r: AgyRecord) -> None:
            nonlocal wake, note
            if wake == self.live_value and r.conversation_id is None:
                wake, note = NO_CONVERSATION  # never a moment of "on" with nothing to ring
            r.port = port
            r.probe = probe
            r.lock_table = lock_table
            r.wake = wake
            r.note = note

        if self._rmw(change) is None:
            raise RuntimeError("could not write the launch result to the record")
        self._publish(wake, note)

    def _live_note(self) -> str | None:
        if self.live_value == "on_untested":
            return (
                f"agy {self.agy_version} is not a version spanreed was tested against; "
                f"the probe passed"
            )
        return None

    # ------------------------------------------------------------ the cycle

    def read_cycle(self, snapshot: AgyRecord, alive: agy_platform.LivenessState) -> Reads:
        """Every read of the cycle, none under the record lock."""
        reads = Reads(alive=alive)
        if alive in ("unknown", "zombie"):
            reads.blind.append("liveness unreadable")
        conv = snapshot.conversation_id
        if conv is not None:
            reads.held = self._presence(self.pid)
            if reads.held is None:
                reads.blind.append("presence lock unreadable")
        try:
            read = read_past(self.inbox, snapshot.announced_through)
            reads.lines = read.lines
            reads.marker_found = read.marker_found
        except OSError:
            reads.blind.append("inbox unreadable")
        if conv is not None and self.server is not None:
            reply = self.server.get_conversation(conv)
            state = agy_api.run_state(reply)
            if state in agy_api.RUN_STATES:
                reads.run_state = state
            else:
                reads.status_reason = (
                    f"status unreadable: runState {state!r}"
                    if state is not None
                    else f"status unreadable: {reply.describe()}"
                )
                reads.status_kind = f"runState {state!r}" if state is not None else reply.kind()
                reads.blind.append(reads.status_reason)
            self._log_status_read(reads)
        return reads

    def cycle(self) -> bool:
        """One cycle. Returns ``False`` when the waker should exit."""
        snapshot = self.dir.read(self.pid)
        if snapshot is None:
            self.log("the session record is gone; exiting")
            return False
        alive = self._liveness(self.pid, self.pid_start)
        if alive == "dead":
            self.log("agy has exited; deleting the record, token, lock and .fast")
            self.dir.delete_session(self.pid)
            return False
        if snapshot.wake == "off":
            return True  # terminal for the process (G14); only agy's exit is watched
        reads = self.read_cycle(snapshot, alive)

        now = self._now()
        plan = Plan()

        def change(r: AgyRecord) -> None:
            if r.announced_through != self.marker_seen:
                # A hook committed: the blind backoff starts over, like the count.
                self.marker_seen = r.announced_through
                self.blind_rings = 0
            if self.failed_blind_ring is not None:
                (at_marker,) = self.failed_blind_ring
                # A failed ring while blind, counted here, in this cycle's one record
                # write, rather than in a second lock wait after the ring. Not if a
                # hook has committed since: its reset stands.
                if at_marker == r.announced_through:
                    r.rings_undelivered += 1
                self.failed_blind_ring = None
            hook_acted = (
                r.announced_through != snapshot.announced_through
                or r.notice_pending != snapshot.notice_pending
                or r.conversation_id != snapshot.conversation_id
            )
            lines = reads.lines
            if not hook_acted and lines is not None and not lines and r.notice_pending is None:
                r.rings_undelivered = 0
                self.blind_rings = 0
            if reads.run_state in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
                r.running_since = r.running_since or now
            else:
                r.running_since = None  # the RUNNING clock restarts at the next good read
            wake, note = self.choose(r, reads, now)
            if wake == self.live_value and not reads.marker_found and r.announced_through:
                note = (
                    f"the delivered marker {r.announced_through} is no longer in the inbox; "
                    f"every line is treated as new"
                )
            status_only = reads.status_reason is not None and reads.blind == [reads.status_reason]
            eligible = (
                bool(lines)
                and r.conversation_id is not None
                and not hook_acted
                and self.server is not None
                and (
                    (wake == self.live_value and reads.run_state == "RUN_STATE_IDLE")
                    or (wake == "blind" and status_only)
                )
            )
            if eligible:
                n = r.rings_undelivered
                # Rings sent while blind set its backoff (200s do not count toward the
                # limit). A live ring before it counts as one, so the first blind ring
                # still waits 15 s after it.
                sent = max(self.blind_rings, 1 if n > 0 else 0) if wake == "blind" else n
                allowed = self._backoff_allows(sent, r.last_ring_at, now)
                if n >= len(RING_DELAYS_S) and allowed:
                    wake = "off"
                    note = (
                        f"{n} rings in a row without delivery; the last got "
                        f"{self.last_ring_result or 'no answer recorded'}. Mail is shown "
                        f"at the next turn; {RESTART}."
                    )
                else:
                    plan.ring = allowed
                if plan.ring:
                    r.last_ring_at = now
                    if wake == "blind":
                        self.blind_rings += 1
                    else:
                        r.rings_undelivered += 1
            r.wake = wake
            r.note = note
            plan.wake = wake
            plan.note = note
            plan.lines = lines or []
            plan.conversation = r.conversation_id
            plan.since = r.announced_through if reads.marker_found else None
            plan.marker = r.announced_through

        if self._rmw(change) is None:
            self.lock_misses += 1
            if self.lock_misses >= LOCK_MISSES_TO_BLIND:
                self._publish("blind", "record lock held")
            return True
        self.lock_misses = 0
        self._publish(plan.wake, plan.note, self._log_key(plan.wake, plan.note, reads))
        if plan.wake != "blind" and reads.run_state is not None:
            status = agy_api.RUN_STATES[reads.run_state]
            if status != self.last_status:
                self.store.set_status(self.agent_id, status)
                self.last_status = status
        if plan.ring and plan.conversation is not None:
            self._ring(
                plan.conversation,
                plan.lines,
                plan.since,
                blind=plan.wake == "blind",
                marker=plan.marker,
            )
        return True

    @staticmethod
    def _backoff_allows(n: int, last: datetime | None, now: datetime) -> bool:
        """``n`` rings so far: the first at once, then 15 s, 60 s, 240 s after the last."""
        if n == 0 or last is None:
            return True
        delay = RING_DELAYS_S[min(n, len(RING_DELAYS_S)) - 1]
        return (now - last).total_seconds() >= delay

    def choose(self, r: AgyRecord, reads: Reads, now: datetime) -> tuple[str, str | None]:
        """How wake is chosen: the first of these that applies."""
        if r.wake == "off":
            return "off", r.note
        if r.wake == "starting":
            return "starting", r.note
        conv = r.conversation_id
        if conv is None:
            return NO_CONVERSATION
        if reads.held is not None:
            if conv not in reads.held:
                return (
                    "held",
                    f"conversation {conv} is no longer open in this agy (cleared or "
                    f"switched); mail waits for the next prompt",
                )
            if len(reads.held) != 1:
                return (
                    "held",
                    f"agy holds {len(reads.held)} presence locks, expected 1 "
                    f"({', '.join(sorted(reads.held))}); mail waits for the next prompt",
                )
        if reads.blind:
            return "blind", "; ".join(reads.blind)
        lines = reads.lines or []
        if lines and r.running_since is not None:
            oldest = lines[0].ts or now
            since = max(r.running_since, oldest)
            waited = (now - since).total_seconds()
            if waited >= STALLED_AFTER_S:
                return "stalled", f"turn running for {int(waited // 60)} min with mail waiting"
        return self.live_value, self._live_note()

    def _ring(
        self,
        conversation: str,
        lines: list[InboxLine],
        since: str | None,
        *,
        blind: bool,
        marker: str | None = None,
    ) -> None:
        assert self.server is not None
        doorbell = notice_text(self.agent_id, lines, since, self.store.root)
        reply = self.server.ring(conversation, self.agent_id, doorbell)
        ok = reply.status == 200
        self.last_ring_result = (
            "accepted (200) but no turn delivered the mail" if ok else reply.describe()
        )
        self.log(
            f"rang {conversation} for {len(lines)} message(s) through {lines[-1].msg_id}: "
            f"{reply.describe()}"
        )
        if blind and not ok:
            self.failed_blind_ring = (marker,)

    # ------------------------------------------------------------ the loop

    def watchdog(self) -> None:
        """Ends the process at once if a cycle runs past 15 s. ``os._exit``, no I/O
        first: the I/O may be what hangs. Readers then overlay ``waker_dead``."""
        while True:
            time.sleep(1.0)
            started = self.cycle_started
            if started is not None and time.monotonic() - started > WATCHDOG_S:
                os._exit(3)

    def run(self) -> int:
        threading.Thread(target=self.watchdog, daemon=True).start()
        try:
            # The launch is not under the watchdog: its port search alone may take
            # 15 s, and every step in it is bounded. A launch that hangs leaves wake
            # `starting`, which is not live.
            self.launch()
            while True:
                self.cycle_started = time.monotonic()
                keep = self.cycle()
                self.cycle_started = None
                if not keep:
                    return 0
                self._sleep(CYCLE_SLEEP_S)
        except Exception:
            self.cycle_started = None
            self.log("unexpected error; wake is off and the waker exits\n" + traceback.format_exc())
            note = (
                f"the waker hit an unexpected error and exited (see agy/{self.pid}.log); {RESTART}"
            )

            def off(r: AgyRecord) -> None:
                r.wake = "off"
                r.note = note

            try:
                self._rmw(off)
                self._publish("off", note)
            except Exception:
                pass
            return 1


def main(argv: list[str] | None = None) -> int:
    from spanreed.store import default_state_root

    args = sys.argv[1:] if argv is None else argv
    pid = int(args[0])
    root = default_state_root()
    agy_dir = AgyDir(root / "agy")
    agy_dir.ensure()
    fd = os.open(agy_dir.log_path(pid), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as log:
        try:
            waker = Waker(pid, root, log=log)
        except Exception:
            log.write(traceback.format_exc())
            return 1
        return waker.run()


if __name__ == "__main__":
    sys.exit(main())
