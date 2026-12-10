"""Antigravity session records: ``<state>/agy/<pid>.json`` and the files beside it.

One record per ``spanreed agy`` launch, keyed by the launcher's pid, which is
``agy``'s after the ``exec`` (``docs/protocol.md``, "``agy/<pid>.json``"). The
token is in its own file, never in the record, so the record can be printed.
Every write is a read-modify-write of the whole record under ``<pid>.lock``,
then an atomic rename.

Like :mod:`spanreed.sleepers`, this module imports nothing from
:mod:`spanreed.store`, which consults these records on every read.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from collections.abc import Generator
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ValidationError

from spanreed import agy_platform
from spanreed._fsmode import private_dir, write_private_text
from spanreed.protocol import Agent, AgyRow

WAKER_DEAD = "waker_dead"


class LockTimeout(TimeoutError):
    """The record lock could not be taken within the wait allowed."""


class NoticePending(BaseModel):
    """The notice a PreInvocation hook last injected and has not yet seen run."""

    through: str
    invocation_num: int
    conversation_id: str


class InboxSeen(BaseModel):
    """The byte offset just past the last complete line a hook read, and the inode."""

    offset: int
    inode: int


class AgyRecord(BaseModel):
    """``agy/<pid>.json``. Field meanings are in ``docs/protocol.md``."""

    pid: int
    pid_start: int | None
    agent_id: str
    cwd: str
    started_at: datetime
    agy_path: str
    agy_version: str | None
    version_tested: bool
    waker_pid: int | None = None
    waker_pid_start: int | None = None
    port: int | None = None
    probe: dict[str, str] | None = None
    wake: str = "starting"
    lock_table: str | None = None
    running_since: datetime | None = None
    note: str | None = None
    conversation_id: str | None = None
    conversation_seen_at: datetime | None = None
    conversation_seen_by: str | None = None
    announced_through: str | None = None
    notice_pending: NoticePending | None = None
    inbox_size_seen: InboxSeen | None = None
    rings_undelivered: int = 0
    last_ring_at: datetime | None = None


class AgyDir:
    """The ``agy/`` directory: per session a record, token, lock, ``.fast`` and log."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def record_path(self, pid: int) -> Path:
        return self.path / f"{pid}.json"

    def token_path(self, pid: int) -> Path:
        return self.path / f"{pid}.token"

    def lock_path(self, pid: int) -> Path:
        return self.path / f"{pid}.lock"

    def fast_path(self, pid: int) -> Path:
        return self.path / f"{pid}.fast"

    def log_path(self, pid: int) -> Path:
        return self.path / f"{pid}.log"

    def ensure(self) -> None:
        private_dir(self.path, parents=True)

    @contextlib.contextmanager
    def lock(self, pid: int, timeout: float) -> Generator[None, None, None]:
        """Exclusive ``flock`` on ``<pid>.lock``, waiting at most ``timeout`` seconds.

        Raises :class:`LockTimeout` if it cannot be taken in time. The lock file
        is created ``0600`` if missing.
        """
        self.ensure()
        fd = os.open(self.lock_path(pid), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + max(timeout, 0.0)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockTimeout(f"agy/{pid}.lock held for {timeout:g} s") from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def read(self, pid: int) -> AgyRecord | None:
        """The record, or ``None`` if it is missing or cannot be parsed."""
        try:
            return AgyRecord.model_validate_json(self.record_path(pid).read_text())
        except (OSError, ValidationError, ValueError):
            return None

    def write(self, record: AgyRecord) -> None:
        """Replace the record atomically. Callers hold :meth:`lock`.

        The temporary file is named for the writing process, so two writers never
        share one, and a write cut short is never renamed into place.
        """
        self.ensure()
        target = self.record_path(record.pid)
        tmp = self.path / f"{record.pid}.json.{os.getpid()}.tmp"
        write_private_text(tmp, record.model_dump_json(indent=2))
        tmp.replace(target)

    def write_token(self, pid: int, token: str) -> None:
        self.ensure()
        fd = os.open(self.token_path(pid), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, token.encode())
        finally:
            os.close(fd)

    def read_token(self, pid: int) -> str | None:
        try:
            return self.token_path(pid).read_text().strip() or None
        except OSError:
            return None

    def delete_session(self, pid: int) -> None:
        """Delete the record, the token, the lock and ``.fast``. The log is kept."""
        for path in (
            self.record_path(pid),
            self.token_path(pid),
            self.fast_path(pid),
            self.lock_path(pid),
        ):
            path.unlink(missing_ok=True)

    def pids(self) -> list[int]:
        """Every pid with a record file, sorted."""
        if not self.path.is_dir():
            return []
        return sorted(int(p.stem) for p in self.path.glob("*.json") if p.stem.isdecimal())

    def prune_stale(self) -> list[int]:
        """Delete every session set whose ``agy`` has definitely exited. Returns their pids.

        Only a definite answer deletes (architecture.md, "Liveness that cannot
        answer"): no such process, or a start time read and different. A record
        that cannot be parsed is left alone too, since its pid's liveness cannot
        be checked against a start time.
        """
        removed: list[int] = []
        for pid in self.pids():
            record = self.read(pid)
            if record is None or not record_is_stale(record):
                continue
            self.delete_session(pid)
            removed.append(pid)
        # A token with no record (a launch that failed between the two writes):
        # with no start time to compare, only "no such process" is definite.
        if self.path.is_dir():
            for token in self.path.glob("*.token"):
                if not token.stem.isdecimal():
                    continue
                pid = int(token.stem)
                if self.record_path(pid).exists():
                    continue
                if agy_platform.liveness(pid, None) == "dead":
                    self.delete_session(pid)
                    removed.append(pid)
        return sorted(removed)


def record_is_stale(record: AgyRecord) -> bool:
    """True only when the record's ``agy`` has definitely exited."""
    return agy_platform.liveness(record.pid, record.pid_start) == "dead"


def overlay_wake(row: Agent, agy_dir: AgyDir) -> Agent:
    """``row`` with ``waker_dead`` overlaid when no waker can be serving it.

    Applies only to a local row (no ``@``) whose ``agy`` field is set. The
    overlay is ``waker_dead`` when the session record is missing or cannot be
    parsed, or when ``agy`` is alive and the recorded waker is dead, recycled, a
    zombie, or its liveness cannot be read (architecture.md, "When things break:
    what the bus shows"). A row whose ``agy`` has exited is left as it is: the
    pid check already reads it as stale.
    """
    if row.agy is None or "@" in row.agent_id:
        return row
    record = agy_dir.read(row.pid)
    if record is None:
        return _dead(row, "session record missing")
    if agy_platform.liveness(row.pid, record.pid_start) == "dead":
        return row
    if record.waker_pid is None:
        return _dead(row, "no waker recorded for this session; restart with `spanreed agy`")
    state = agy_platform.liveness(record.waker_pid, record.waker_pid_start)
    if state == "alive":
        return row
    if state == "unknown":
        return _dead(row, "waker liveness unreadable")
    what = "a zombie" if state == "zombie" else "not running"
    return _dead(row, f"waker pid {record.waker_pid} is {what}; restart with `spanreed agy`")


def _dead(row: Agent, note: str) -> Agent:
    return row.model_copy(update={"agy": AgyRow(wake=WAKER_DEAD, note=note)})


def last_msg_id(inbox: Path) -> str | None:
    """The ``msg_id`` of the inbox's last complete line that parses, or ``None``."""
    try:
        data = inbox.read_bytes()
    except FileNotFoundError:
        return None
    end = data.rfind(b"\n")
    if end < 0:
        return None
    for raw in reversed(data[:end].split(b"\n")):
        try:
            msg_id = json.loads(raw).get("msg_id")
        except (ValueError, AttributeError):
            continue
        if isinstance(msg_id, str):
            return msg_id
    return None
