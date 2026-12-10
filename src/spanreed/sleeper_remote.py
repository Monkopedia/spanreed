"""The target's side of managing sleepers over ``conjoin`` (#86).

A conjoined peer asks this host to run a sleeper operation with a
``sleeper-op`` frame and gets a ``sleeper-op-result`` back. This module decides
what each frame gets, and runs the operation: the switch, the expiry, the
idempotency record that keeps a resent request from running twice, the
validation of every argument, and the audit log. The design is in
``docs/architecture.md`` ("Managing a peer's sleepers over ``conjoin``") and the
frames in ``docs/protocol.md``.

The bridge owns the threads and the pipe. Its reader calls :meth:`Target.receive`
for each ``sleeper-op`` frame and does what the :class:`Receipt` says; its worker
calls :meth:`Target.run` for each queued request, one at a time. Nothing here
writes to the pipe.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import queue
import re
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from spanreed import sleeper_ops
from spanreed._fsmode import open_private, private_dir, touch_private, write_private_text
from spanreed.sleeper_runner import RETIRE_WAIT_S
from spanreed.sleepers import SleeperError
from spanreed.store import StateStore, pid_start_time, process_is_alive

MAX_LIFETIME_S = 600
"""The longest a request may live, and the cap on ``--timeout`` (R9, decision 8)."""

CLOCK_ALLOWANCE_S = 30
"""Skew allowed between the two hosts' clocks when judging ``expires_at`` (R9)."""

STOP_WAIT_S = RETIRE_WAIT_S + 30
"""How long a stopping bridge waits for its in-flight operation: the longest an
operation blocks (a ``retire`` waiting for an awake sleeper), plus a margin."""

RECORD_RETENTION = timedelta(days=7)
"""How long an idempotency record is kept (R5, decision 6). Far longer than any
request lives, so no request the target accepts outlives the record that would
recognise it as a resend."""

OPS = ("create", "list", "wake", "sleep", "retire")

_REQUEST_ID_RE = re.compile(r"[0-9a-f]{32}")

_ARGS: dict[str, type[BaseModel]] = {
    "create": sleeper_ops.CreateArgs,
    "list": sleeper_ops.ListArgs,
    "wake": sleeper_ops.NameArgs,
    "sleep": sleeper_ops.NameArgs,
    "retire": sleeper_ops.NameArgs,
}

Outcome = Literal["ok", "failed", "interrupted", "invalid", "expired", "refused"]

_EXIT: dict[Outcome, int] = {"interrupted": 1, "invalid": 2, "expired": 2, "refused": 4}
"""The requester's exit code for an outcome the operation itself did not produce."""


class RequestRecord(BaseModel):
    """``sleeper-ops/in/<peer>/<request_id>.json``: one per request a peer sent here."""

    request: dict[str, Any]
    """The ``sleeper-op`` frame as received, ``expires_at`` included."""
    received_at: datetime
    bridge_pid: int
    """The bridge process that holds it: queued in it, running in it, or that finished it."""
    bridge_pid_start: int | None
    state: Literal["queued", "running", "done"]
    result: dict[str, Any] | None = None
    """The ``sleeper-op-result`` frame, once ``done``."""


@dataclass(frozen=True)
class Receipt:
    """What the bridge does with a ``sleeper-op`` frame.

    - ``reply``: send ``result`` now.
    - ``run``: queue the request for the worker, which calls :meth:`Target.run`.
    - ``wait``: a live bridge process already holds it; send its result when
      :meth:`Target.result_if_done` returns one.
    - ``drop``: send nothing (there is no safe id to answer under); put
      ``note`` on the peer record.
    """

    action: Literal["reply", "run", "wait", "drop"]
    request_id: str | None = None
    result: dict[str, Any] | None = None
    note: str | None = None


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _summary(result: dict[str, Any]) -> str:
    """The first line of the operation's output."""
    text = str(result.get("stdout") or result.get("stderr") or "")
    return text.splitlines()[0] if text else ""


class _Invalid(ValueError):
    """A ``sleeper-op`` this host cannot model; the reason goes back as ``invalid``."""


def _parse(frame: dict[str, Any], now: datetime) -> tuple[str, datetime]:
    """Check every field but the id, trusting nothing the requester checked.

    Returns the op and its deadline."""
    raw_expiry = frame.get("expires_at")
    if not isinstance(raw_expiry, str):
        raise _Invalid("expires_at is missing or not a string")
    try:
        expires_at = datetime.fromisoformat(raw_expiry)
    except ValueError:
        raise _Invalid(f"expires_at {raw_expiry!r} is not an ISO 8601 timestamp") from None
    if expires_at.utcoffset() != timedelta(0):
        raise _Invalid(f"expires_at {raw_expiry!r} is not in UTC")
    if expires_at > now + timedelta(seconds=MAX_LIFETIME_S + CLOCK_ALLOWANCE_S):
        raise _Invalid(
            f"expires_at {raw_expiry!r} is more than {MAX_LIFETIME_S}s (plus a "
            f"{CLOCK_ALLOWANCE_S}s clock allowance) ahead of this host's clock; no request "
            f"may live longer"
        )
    op = frame.get("op")
    if op not in OPS:
        raise _Invalid(
            f"op {op!r} is not one this host's spanreed knows ({', '.join(OPS)}); the "
            f"requester may be newer. Upgrade spanreed here to use it"
        )
    if not isinstance(frame.get("requested_by"), str):
        raise _Invalid("requested_by is missing or not a string")
    try:
        _ARGS[op].model_validate(frame.get("args"))
    except ValidationError as exc:
        raise _Invalid(f"args for {op!r} are malformed: {exc}") from None
    return op, expires_at


_unrecorded: dict[tuple[Path, str, int, int | None, str], dict[str, Any]] = {}
"""``failed`` answers to faults whose record could not be updated, by root, peer,
bridge process (pid and start time) and request id. In memory, so it lasts as long as the
bridge process: every resend it receives gets the same answer, and after a restart the
record's own rules apply (owner, 2026-12-10, #132)."""
_unrecorded_lock = threading.Lock()


class Target:
    """This host, answering one peer's sleeper requests, for one bridge process.

    ``peer`` is the label the peer gave in ``hello``, already validated by the
    bridge (it becomes a directory name). It is self-asserted: it keys the
    idempotency records, because a request id is only unique on the requester,
    and it is logged so a person can tell links apart. It grants nothing; the
    switch is one per machine.

    ``note`` puts a line on the peer record; :meth:`fault` uses it so a fault
    here is never silent (#55).
    """

    def __init__(
        self,
        store: StateStore,
        *,
        self_host: str,
        peer: str,
        role: Literal["connect", "serve"],
        bridge_pid: int | None = None,
        bridge_pid_start: int | None = None,
        clock: Callable[[], datetime] | None = None,
        note: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.self_host = self_host
        self.peer = peer
        self.role = role
        self.bridge_pid = bridge_pid if bridge_pid is not None else os.getpid()
        self.bridge_pid_start = (
            bridge_pid_start if bridge_pid is not None else pid_start_time(self.bridge_pid)
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self._note: Callable[[str], None] = note or (lambda _text: None)
        self._dir = store.root / "sleeper-ops" / "in" / peer

    # --- the reader's half ---

    def receive(self, frame: dict[str, Any]) -> Receipt:
        """Decide what a ``sleeper-op`` frame gets. Never runs the operation.

        The order: the frame's own fields; then any record of this id, which
        decides whatever ``expires_at`` or the switch now say, and runs nothing
        new; then the switch; then the expiry; then a new record. Wherever a
        request could start running, the switch is checked first
        (open-questions.md, #86).

        A fault on the way (the record or the audit log failing to read or
        write) is answered through :meth:`fault`, like one in :meth:`run`, so
        this never raises for one (owner, 2026-12-10, #132).
        """
        now = self._clock()
        request_id = frame.get("request_id")
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
            note = (
                f"a sleeper-op frame from the peer had an invalid request_id "
                f"{str(request_id)[:80]!r} (it must be 32 lowercase hex characters) and "
                f"was dropped unanswered, since there is no safe name to answer under. "
                f"The requester's CLI will time out with 'not answered'."
            )
            try:
                self._log(
                    "invalid",
                    request_id=request_id,
                    op=frame.get("op"),
                    reason="request_id is not 32 lowercase hex characters",
                )
            except Exception as exc:
                note += f" Its audit line could not be written ({type(exc).__name__}: {exc})."
            return Receipt("drop", note=note)
        remembered = self._unrecorded(request_id)
        if remembered is not None:
            # Ahead of the record, which says ``queued`` or ``running`` here or
            # cannot be read: like the record, it decides whatever the frame says.
            with contextlib.suppress(Exception):  # the answer is in memory; the line is extra
                self._log(
                    "duplicate",
                    request_id=request_id,
                    op=frame.get("op"),
                    outcome=remembered.get("outcome"),
                )
            return Receipt("reply", request_id, remembered)
        created: list[bool] = []
        try:
            try:
                op, expires_at = _parse(frame, now)
            except _Invalid as exc:
                result = self._result(request_id, "invalid", stderr=f"invalid: {exc}")
                try:
                    self._log_once("invalid", frame, result)
                except Exception as log_exc:  # answered from memory alone: see fault()
                    failed = self.fault(request_id, log_exc, frame=frame, in_memory_only=True)
                    assert failed is not None
                    return Receipt("reply", request_id, failed)
                return Receipt("reply", request_id, result)
            with self._lock():
                return self._receive_locked(request_id, frame, op, expires_at, now, created)
        except Exception as exc:  # a fault here answers `failed` too (owner, 2026-12-10)
            result = self.fault(request_id, exc, frame=frame, ours=bool(created))
            if result is None:
                return Receipt("wait", request_id)
            return Receipt("reply", request_id, result)

    def _receive_locked(
        self,
        request_id: str,
        frame: dict[str, Any],
        op: str,
        expires_at: datetime,
        now: datetime,
        created: list[bool],
    ) -> Receipt:
        """:meth:`receive` from the record lookup on, under :meth:`_lock`.

        Reading the record and acting on it is one step, so two bridge processes
        for this peer can't both find a dead holder and both take the request.
        """
        record = self._read(request_id)
        if record is not None:
            return self._decide(request_id, record)
        if self.store.get_sleeper_remote_access() is None:
            result = self._refused(request_id)
            self._log_once("refused", frame, result)
            return Receipt("reply", request_id, result)
        if now > expires_at:
            result = self._expired(request_id, expires_at)
            self._write_new(request_id, frame, now, "done", result)
            self._log_once("expired", frame, result)
            return Receipt("reply", request_id, result)
        if not self._write_new(request_id, frame, now, "queued"):
            # A record appeared between our read and our write. The lock rules
            # that out between processes that take it; the create-only write
            # is the backstop if one didn't. Its record decides, as for any resend.
            record = self._read(request_id)
            assert record is not None
            return self._decide(request_id, record)
        created.append(True)  # a fault from here on leaves this call's own record queued
        self._log(
            "received",
            request_id=request_id,
            expires_at=frame["expires_at"],
            op=op,
            args=frame["args"],
            requested_by=frame["requested_by"],
        )
        return Receipt("run", request_id)

    def _decide(self, request_id: str, record: RequestRecord) -> Receipt:
        """A request id seen before: the record decides. It never runs twice.

        Called under :meth:`_lock`, with the record read under the same hold."""
        if record.state == "done":
            assert record.result is not None
            self._log(
                "duplicate",
                request_id=request_id,
                op=record.request.get("op"),
                outcome=record.result.get("outcome"),
            )
            return Receipt("reply", request_id, record.result)
        if process_is_alive(record.bridge_pid, record.bridge_pid_start):
            return Receipt("wait", request_id)
        if record.state == "running":
            result = self._result(
                request_id,
                "interrupted",
                stderr=(
                    f"interrupted: the bridge on {self.self_host} ended while running this; "
                    f"its effect may be partial. Check `spanreed sleeper list --host "
                    f"{self.self_host}`."
                ),
            )
            self._finish(request_id, record, result, "interrupted")
            return Receipt("reply", request_id, result)
        # Queued in a process that died before starting it.
        expires_at = datetime.fromisoformat(str(record.request["expires_at"]))
        if self._clock() > expires_at:
            result = self._expired(request_id, expires_at)
            self._finish(request_id, record, result, "expired")
            return Receipt("reply", request_id, result)
        if self.store.get_sleeper_remote_access() is None:
            result = self._refused(request_id)
            self._finish(request_id, record, result, "refused")
            return Receipt("reply", request_id, result)
        self._write(
            request_id,
            record.model_copy(
                update={"bridge_pid": self.bridge_pid, "bridge_pid_start": self.bridge_pid_start}
            ),
        )
        return Receipt("run", request_id)

    def result_if_done(self, request_id: str) -> dict[str, Any] | None:
        """The stored result, once the record is ``done``; for a ``wait`` receipt.

        A fault's ``failed`` answer that could not be stored counts as stored. A
        fault reading the record is answered through :meth:`fault`, which leaves
        a request a live process holds to that process."""
        remembered = self._unrecorded(request_id)
        if remembered is not None:
            return remembered
        try:
            record = self._read(request_id)
        except Exception as exc:
            return self.fault(request_id, exc, ours=False)
        return record.result if record is not None and record.state == "done" else None

    # --- the worker's half ---

    def run(self, request_id: str) -> dict[str, Any] | None:
        """Run a queued request and return its result frame, stored in its record.

        The expiry is checked again here, since a request may wait behind
        another (R9, decision 8). So is the switch: one turned off while a
        request waited stops it before it starts (open-questions.md, #86).

        Only a record ``queued`` in this bridge process is run. Checking that and
        marking it ``running`` is one step under :meth:`_lock`, so a second
        worker, here or in another bridge process, can't start it too. A ``done``
        record returns its stored result; anything else (``running``, or queued
        in another process) returns ``None``, runs nothing and sends nothing: the
        process that holds it answers.

        A fault here (the record or the audit log failing to read or write)
        raises; the worker hands it to :meth:`fault`, which answers it.
        """
        with self._lock():
            record = self._read(request_id)
            assert record is not None, f"run() of {request_id}, which has no record"
            if record.state == "done":
                assert record.result is not None
                return record.result
            if record.state != "queued" or (record.bridge_pid, record.bridge_pid_start) != (
                self.bridge_pid,
                self.bridge_pid_start,
            ):
                return None
            expires_at = datetime.fromisoformat(str(record.request["expires_at"]))
            if self._clock() > expires_at:
                result = self._expired(request_id, expires_at)
                self._finish(request_id, record, result, "expired")
                return result
            access = self.store.get_sleeper_remote_access()
            if access is None:
                result = self._refused(request_id)
                self._finish(request_id, record, result, "refused")
                return result
            self._write(request_id, record.model_copy(update={"state": "running"}))
        # Not under the lock: a retire can take 60 s, and the reader must still
        # answer resends meanwhile. The record says ``running`` in this process,
        # which nothing else will run.
        op = str(record.request["op"])
        result = self._execute(request_id, op, record.request["args"], access.path_env or "")
        with self._lock():
            self._finish(request_id, record, result, "done")
        return result

    def fault(
        self,
        request_id: str,
        exc: Exception,
        *,
        frame: dict[str, Any] | None = None,
        ours: bool | None = None,
        in_memory_only: bool = False,
    ) -> dict[str, Any] | None:
        """Answer a request a fault hit here: ``failed``, with the exception text.

        The owner's decisions of 2026-12-10 (#132): any fault on the target,
        receiving a request or running it, answers ``failed``; it goes on the
        peer record; and resends get the same answer, from memory when the
        record cannot be written.

        The record says how far it got: none or ``queued`` was not run,
        ``running`` was started. It is then finished as ``failed`` (created, if
        there is none and ``frame`` is given), if it can be written. Two records
        keep their own answer, as the idempotency rules say for any resend:

        - one already ``done``, which stored its result before the fault (the
          fault was in its audit line): that result is the answer;
        - one ``queued`` or ``running`` in a live bridge process that is not
          this call's (``ours``): that process answers, and this returns
          ``None``. ``ours`` is whether this call holds the record: ``None``
          (from :meth:`run`) means "if it is under this process", ``True``
          (from :meth:`receive`) that the record was just created by it.

        The fault goes on the peer record either way, and in a ``fault`` audit
        line if the log can be written. A record that cannot be updated leaves
        the answer in memory for this bridge process, and every resend it
        receives gets it. Never raises.

        ``in_memory_only`` is for a fault on the ``invalid`` line: an invalid
        request keeps no record, and a resend is judged invalid before any
        record is looked up, so only the memory can give it the same answer.
        After a restart a resend is judged ``invalid`` again (no record, the
        existing rule).
        """
        error = f"{type(exc).__name__}: {exc}"
        check = f"Check `spanreed sleeper list --host {self.self_host}`."
        op: object = frame.get("op") if frame is not None else None
        stored: str | None = None  # what became of the record, for the note
        store_error: str | None = None
        result = self._result(
            request_id,
            "failed",
            exit_code=1,
            stderr=(
                f"failed: a fault on {self.self_host} while handling this request: {error}. "
                f"Whether it ran is not known. {check}"
            ),
        )
        not_run = (
            f"failed: a fault on {self.self_host} while handling this request: {error}. "
            f"It was not run."
        )
        deferred_to: int | None = None
        if in_memory_only:
            result["stderr"] = not_run
            self._remember(request_id, result)
        else:
            try:
                with self._lock():
                    record = self._read(request_id)
                    if record is None:
                        if frame is None:
                            raise FileNotFoundError(
                                f"its record {self._path(request_id)} is missing"
                            )
                        op = frame.get("op")
                        result["stderr"] = not_run
                        if not self._write_new(request_id, frame, self._clock(), "done", result):
                            raise FileExistsError("a record for it appeared meanwhile")
                        stored = "a record was written for it, stored as failed"
                    else:
                        op = record.request.get("op")
                        mine = (
                            ours
                            if ours is not None
                            else (record.bridge_pid, record.bridge_pid_start)
                            == (self.bridge_pid, self.bridge_pid_start)
                        )
                        if record.state == "done":
                            assert record.result is not None
                            result = record.result
                            stored = "its result was already stored, and that is the answer"
                        elif not mine and process_is_alive(
                            record.bridge_pid, record.bridge_pid_start
                        ):
                            deferred_to = record.bridge_pid
                        else:
                            result["stderr"] = (
                                f"failed: a fault on {self.self_host} while handling this request: "
                                f"{error}. It was started, so its effect may be partial. {check}"
                                if record.state == "running"
                                else not_run
                            )
                            self._write(
                                request_id,
                                record.model_copy(
                                    update={
                                        "state": "done",
                                        "result": result,
                                        "bridge_pid": self.bridge_pid,
                                        "bridge_pid_start": self.bridge_pid_start,
                                    }
                                ),
                            )
                            stored = "its record was stored as failed"
            except Exception as write_exc:
                store_error = f"{type(write_exc).__name__}: {write_exc}"
                self._remember(request_id, result)
        if deferred_to is not None:
            record_state = f"held by live bridge pid {deferred_to}"
        elif in_memory_only:
            record_state = "none: an invalid request keeps no record; answer kept in memory"
        elif store_error is None:
            record_state = "done"
        else:
            record_state = f"not updated: {store_error}"
        log_error: str | None = None
        try:
            self._log(
                "fault",
                request_id=request_id,
                op=op,
                outcome=None if deferred_to is not None else result["outcome"],
                exit=None if deferred_to is not None else result["exit"],
                summary=None if deferred_to is not None else _summary(result),
                error=error,
                record=record_state,
            )
        except Exception as log_exc:
            log_error = f"{type(log_exc).__name__}: {log_exc}"
        text = (
            f"a sleeper request from this peer ({op or 'op unknown'}, request_id "
            f"{request_id}) hit a fault on this host: {error}. "
        )
        if deferred_to is not None:
            text += (
                f"Its record is held by another live bridge process (pid {deferred_to}), "
                f"which answers it; it is sent from here when the record turns done."
            )
        elif in_memory_only:
            text += (
                f"It was answered '{result['outcome']}'. An invalid request keeps no record, "
                f"so this bridge process keeps the answer in memory and gives it to any resend "
                f"while it lives; after a restart a resend is judged invalid again."
            )
        elif store_error is None:
            text += f"It was answered '{result['outcome']}'; {stored}."
        else:
            text += (
                f"It was answered '{result['outcome']}', but its record "
                f"sleeper-ops/in/{self.peer}/{request_id}.json could NOT be updated "
                f"({store_error}), so it does not hold that answer. This bridge process keeps "
                f"the answer in memory and gives it to any resend while it lives; after a "
                f"restart the record's own rules apply."
            )
        if log_error is not None:
            text += f" The audit line could not be written either ({log_error})."
        with contextlib.suppress(Exception):
            self._note(text)
        return None if deferred_to is not None else result

    def _execute(self, request_id: str, op: str, raw_args: object, path_env: str) -> dict[str, Any]:
        """Run ``op`` through the same function the local command calls."""
        args = _ARGS[op].model_validate(raw_args)
        lines: list[str] = []
        records: list[dict[str, Any]] | None = None
        try:
            if isinstance(args, sleeper_ops.CreateArgs):
                code = sleeper_ops.create(
                    self.store, args, lines.append, path_env=path_env, remote=True
                )
            elif isinstance(args, sleeper_ops.NameArgs):
                fn = {
                    "wake": sleeper_ops.wake,
                    "sleep": sleeper_ops.sleep,
                    "retire": sleeper_ops.retire,
                }[op]
                code = fn(self.store, args.name, lines.append)
            else:
                code = sleeper_ops.list_sleepers(self.store, lines.append)
                records = sleeper_ops.list_records(self.store)
            stderr = ""
        except SleeperError as exc:
            code, stderr = 1, f"spanreed sleeper {op}: {exc}"
        except Exception as exc:  # a failed operation must not take the worker down
            code, stderr = 1, f"spanreed sleeper {op}: {type(exc).__name__}: {exc}"
        return self._result(
            request_id,
            "ok" if code == 0 else "failed",
            exit_code=code,
            stdout="\n".join(lines),
            stderr=stderr,
            records=records if code == 0 else None,
        )

    # --- results ---

    def _result(
        self,
        request_id: str,
        outcome: Outcome,
        *,
        exit_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
        records: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "kind": "sleeper-op-result",
            "request_id": request_id,
            "outcome": outcome,
            "exit": exit_code if exit_code is not None else _EXIT[outcome],
            "stdout": stdout,
            "stderr": stderr,
            "records": records,
        }

    def _refused(self, request_id: str) -> dict[str, Any]:
        return self._result(
            request_id,
            "refused",
            stderr=(
                f"refused: remote sleeper management is turned off on {self.self_host}.\n"
                f"  To turn it on, run this ON {self.self_host}, in a terminal:  "
                f"spanreed sleeper remote-access on"
            ),
        )

    def _expired(self, request_id: str, expires_at: datetime) -> dict[str, Any]:
        return self._result(
            request_id,
            "expired",
            stderr=(
                f"expired: its deadline ({_stamp(expires_at)}) passed before it started on "
                f"{self.self_host}, so it was not run."
            ),
        )

    # --- the idempotency record ---

    @contextlib.contextmanager
    def _lock(self) -> Generator[None, None, None]:
        """Exclusive ``fcntl.flock`` on ``sleeper-ops/in/<peer>/.lock``.

        Held around every read-then-write of this peer's records, so each state
        change (new, re-queued, ``running``, ``done``) is decided on the record as
        it is, not as another bridge process or worker last saw it. Never held
        while an operation runs. Like a sleeper's lock file it is never deleted.
        """
        with _records_lock(self._dir):
            yield

    def _memo_key(self, request_id: str) -> tuple[Path, str, int, int | None, str]:
        return (self.store.root, self.peer, self.bridge_pid, self.bridge_pid_start, request_id)

    def _remember(self, request_id: str, result: dict[str, Any]) -> None:
        """Keep a fault's answer for this bridge process's resends (see :meth:`fault`)."""
        with _unrecorded_lock:
            _unrecorded[self._memo_key(request_id)] = result

    def _unrecorded(self, request_id: str) -> dict[str, Any] | None:
        """This bridge process's ``failed`` answer to a fault it could not record, if any."""
        with _unrecorded_lock:
            return _unrecorded.get(self._memo_key(request_id))

    def _path(self, request_id: str) -> Path:
        return self._dir / f"{request_id}.json"

    def _read(self, request_id: str) -> RequestRecord | None:
        try:
            return RequestRecord.model_validate_json(self._path(request_id).read_text())
        except FileNotFoundError:
            return None

    def _write(self, request_id: str, record: RequestRecord) -> None:
        """Replace the record atomically."""
        tmp = self._dir / f"{request_id}.{os.getpid()}.{threading.get_ident()}.tmp"
        write_private_text(tmp, record.model_dump_json(indent=2))
        tmp.replace(self._path(request_id))

    def _write_new(
        self,
        request_id: str,
        frame: dict[str, Any],
        now: datetime,
        state: Literal["queued", "done"],
        result: dict[str, Any] | None = None,
    ) -> bool:
        """Create the record, only if none exists. ``False`` if one already did."""
        private_dir(self._dir, parents=True)
        record = RequestRecord(
            request=frame,
            received_at=now,
            bridge_pid=self.bridge_pid,
            bridge_pid_start=self.bridge_pid_start,
            state=state,
            result=result,
        )
        tmp = self._dir / f"{request_id}.{os.getpid()}.{threading.get_ident()}.tmp"
        write_private_text(tmp, record.model_dump_json(indent=2))
        try:
            os.link(tmp, self._path(request_id))  # fails if it exists: create-only, atomic
        except FileExistsError:
            return False
        finally:
            tmp.unlink()
        return True

    def _finish(
        self,
        request_id: str,
        record: RequestRecord,
        result: dict[str, Any],
        event: str,
    ) -> None:
        """Store the result (the record turns ``done``) and log its outcome."""
        self._write(
            request_id,
            record.model_copy(
                update={
                    "state": "done",
                    "result": result,
                    "bridge_pid": self.bridge_pid,
                    "bridge_pid_start": self.bridge_pid_start,
                }
            ),
        )
        self._log(
            event,
            request_id=request_id,
            op=record.request.get("op"),
            outcome=result["outcome"],
            exit=result["exit"],
            summary=_summary(result),
        )

    # --- the audit log ---

    def _log_once(self, event: str, frame: dict[str, Any], result: dict[str, Any]) -> None:
        """The one line a refused, invalid or expired-on-arrival request writes."""
        self._log(
            event,
            request_id=frame.get("request_id"),
            expires_at=frame.get("expires_at"),
            op=frame.get("op"),
            args=frame.get("args"),
            requested_by=frame.get("requested_by"),
            outcome=result["outcome"],
            exit=result["exit"],
            summary=_summary(result),
        )

    def _log(self, event: str, **fields: object) -> None:
        """Append one line to ``logs/sleeper-ops.jsonl``. Owner-only, append-only."""
        line = {
            "ts": _stamp(self._clock()),
            "event": event,
            "peer": self.peer,
            "role": self.role,
            "bridge_pid": self.bridge_pid,
            **fields,
        }
        log_dir = self.store.root / "logs"
        private_dir(log_dir, parents=True)
        with open_private(log_dir / "sleeper-ops.jsonl") as f:
            f.write(json.dumps(line, default=str) + "\n")


@contextlib.contextmanager
def _records_lock(peer_dir: Path) -> Generator[None, None, None]:
    """The flock on ``<peer_dir>/.lock``, which every change to that peer's records is made under."""
    private_dir(peer_dir, parents=True)
    lock_path = peer_dir / ".lock"
    touch_private(lock_path)
    fd = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def prune_records(store: StateStore, now: datetime | None = None) -> int:
    """Delete idempotency records older than :data:`RECORD_RETENTION`. Returns how many.

    Run by a bridge at start. Age is the record's ``received_at``, or the file's
    mtime when the record can't be read. Each peer's records are pruned under
    that peer's lock, like every other change to them.
    """
    cutoff = (now or datetime.now(UTC)) - RECORD_RETENTION
    pruned = 0
    for peer_dir in sorted((store.root / "sleeper-ops" / "in").glob("*/")):
        with _records_lock(peer_dir):
            for path in peer_dir.glob("*.json"):
                try:
                    received = RequestRecord.model_validate_json(path.read_text()).received_at
                except (OSError, ValueError):
                    try:
                        received = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                    except OSError:
                        continue
                if received < cutoff:
                    with contextlib.suppress(OSError):
                        path.unlink()
                        pruned += 1
    return pruned


Deliver = Callable[[dict[str, Any] | None], None]
"""Where :class:`Worker` hands a result: the bridge's main thread sends it.
``None`` means the request was not run here because another live process holds
it. A fault is never ``None`` for that reason alone: :meth:`Target.fault` answers
it ``failed``, unless the record shows another live process holds the request."""


class Worker:
    """The thread that runs a bridge process's queued requests, one at a time.

    Owned by the bridge **process**, not by one link: under ``conjoin`` it
    outlives a dropped link, so a request queued in this process still runs,
    its record turns ``done``, and the resend after the reconnect is answered
    from that record. The reader thread never runs an operation; a ``retire``
    can block for 60 s, and a blocked reader stops reading pings, so the
    watchdog would end the link under its own operation ("On the target").
    """

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[Target, str, Deliver] | None] = queue.Queue()
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="sleeper-ops")
        self._thread.start()

    def submit(self, target: Target, request_id: str, deliver: Deliver) -> None:
        """Queue a request :meth:`Target.receive` said to run, behind any already queued."""
        self._queue.put((target, request_id, deliver))

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None or self._closing.is_set():
                # Closing: what is still queued stays ``queued`` in its record,
                # under a process about to exit. A resend then finds it queued
                # in a dead process and re-queues it there or answers expired.
                return
            target, request_id, deliver = item
            try:
                result = target.run(request_id)
            except Exception as exc:  # a fault answers `failed`; it must not end the worker
                result = target.fault(request_id, exc)  # Never raises.
            deliver(result)

    def close(self, timeout: float = STOP_WAIT_S) -> bool:
        """Start nothing more; wait up to ``timeout`` for the operation in flight.

        Called when the bridge process is about to exit, so that an operation
        it started finishes and stores its result before the process ends
        ("When things break"). Returns ``False`` if it was still running when
        the wait ran out: its record stays ``running``, which a resend turns
        into ``interrupted``.
        """
        self._closing.set()
        self._queue.put(None)
        self._thread.join(timeout)
        return not self._thread.is_alive()
