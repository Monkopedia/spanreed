"""Filesystem-backed state for the Spanreed bus.

State lives under ``~/.claude/spanreed/`` by default:

- ``registry.json``      — current agents (rewritten atomically on every change).
- ``inboxes/<id>.jsonl`` — per-agent append-only message log.
- ``cursors/<id>``       — per-session "last-seen msg_id" markers.
- ``peers/<host>.json``  — one record per cross-host bridge (see :class:`PeerLink`).
- ``sleepers/<name>.json`` — one record per sleeper (see :mod:`spanreed.sleepers`).
- ``agy/<pid>.json``     — one record per ``spanreed agy`` session (see :mod:`spanreed.agy_record`).

Concurrency model: all registry mutations take an exclusive ``fcntl`` lock on
``registry.lock``. Inbox (and activity-log) appends take no lock. They are safe
because the file is opened ``O_APPEND`` (:func:`~spanreed._fsmode.open_private`)
and each line reaches the kernel as one ``write()``: on a local Linux
filesystem the seek-to-end and the write happen as one step, and concurrent
writes to the same file do not interleave, whatever the line length. ``PIPE_BUF``
is not the guarantee here -- it covers pipes and FIFOs, not regular files, and
real bus lines run well past it (22 KB lines were measured on the live bus,
against a ``PIPE_BUF`` of 4096). The property was measured rather than assumed:
8 concurrent writers appending lines of 30 KB to 1 MB, with no torn or interleaved
lines. It carries three constraints:

- a writer that emits one line in more than one ``write()`` call, or flushes
  partway through it, loses the guarantee;
- a line cut short does the same. The realistic causes are the disk filling (the
  kernel takes part of the line, then the rest fails with ``ENOSPC``) and the
  writer being killed mid-line. Both leave a line with no trailing newline, and
  the next append is glued onto it, so a reader sees a merged line that does not
  parse; nothing detects or repairs it. (A non-fatal signal does not cut a write
  to a local regular file short, and Python retries ``EINTR``. Halves of one line
  with another writer's line between them would need a short write whose retry
  then succeeded, which is uncommon.);
- it does not hold on network filesystems.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel

from spanreed._fsmode import open_private, private_dir, touch_private, write_private_text
from spanreed.agy_record import AgyDir, overlay_wake
from spanreed.protocol import (
    ActivityRecord,
    Agent,
    AgyRow,
    Message,
    PeerLink,
    Status,
    validate_agent_id,
)
from spanreed.sleepers import (
    InboxPosition,
    SleeperDir,
    SleeperError,
    SleeperRecord,
    sleeper_agent_id,
)


class _RegistryDoc(BaseModel):
    """On-disk shape of ``registry.json``. Internal — callers use the StateStore API."""

    agents: list[Agent]


_DEFAULT_POLL_INTERVAL_S = 0.1

# Serializes peer-record writes within one process, so the read-then-write that
# keeps ``stopping_at`` sticky in ``write_peer_link`` cannot interleave with a
# bridge's reader thread persisting the same record. The stickiness applies only
# to a record this process owns, so a process-local lock is enough. Reentrant
# because ``mark_peer_links_stopping`` holds it around its own read and the
# ``write_peer_link`` calls it makes.
_PEER_WRITE_LOCK = threading.RLock()


def default_state_root() -> Path:
    """Where state lives by default. Override via ``SPANREED_STATE_ROOT`` env var."""
    override = os.environ.get("SPANREED_STATE_ROOT")
    if override:
        return Path(override)
    return Path.home() / ".claude" / "spanreed"


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


def _is_pid_alive(pid: int) -> bool:
    """True iff a process with the given PID currently exists.

    Pid 1 is treated as unknown, so never alive. It is init (Linux) or launchd
    (macOS): it never exits and its start time never changes, so a row that
    recorded it would read live forever, ``pid_start`` or not. Such rows come
    from a ``getppid()`` fallback whose parent had already exited, so the
    process was reparented to pid 1. The cost is that a Claude running as pid 1
    (in a container) reads as stale; ``docs/protocol.md`` records that.
    """
    if pid <= 1:
        # kill(0, 0) signals our own process group and kill(-n, 0) a group, so
        # both "succeed". A sleeper's row carries pid 0 while it has no process.
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but owned by another user.
        return True
    except OverflowError:
        # Beyond the C pid_t, so no process has it; raising here would break
        # list_agents for every agent, not just the one bad row.
        return False
    return True


def pid_start_time(pid: int) -> int | None:
    """Start-time of ``pid`` (Linux: clock ticks since boot), or ``None``.

    Read from field 22 of ``/proc/<pid>/stat``. Used to distinguish a live
    agent from an unrelated process that recycled its PID after the agent
    died. Returns ``None`` when unavailable — the process is already gone, or
    there's no ``/proc`` (e.g. macOS) — and callers then fall back to a bare
    PID-alive check.
    """
    try:
        data = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # comm (field 2) is parenthesized and may itself contain spaces or
    # parens, so split after the FINAL ')'. The remainder begins at field 3
    # (state), making starttime (field 22) index 19 of the split.
    try:
        after = data[data.rindex(")") + 2 :].split()
        return int(after[19])
    except (ValueError, IndexError):
        return None


def is_stale(agent: Agent) -> bool:
    """True if the agent should be treated as no longer present on the bus.

    Liveness is PID-based: an agent is present iff its recorded PID is alive
    AND that PID's start-time still matches what was captured at registration.
    The start-time check guards against PID reuse — without it, an unrelated
    process that recycled a dead agent's PID would read as alive forever.

    There is deliberately NO activity/last_seen TTL: agents don't heartbeat on
    a timer (wasteful wakeups), so a live-but-quiet agent must not be flagged
    stale merely for not having sent anything recently.

    When the recorded start-time is ``None`` (couldn't be read at register, as
    on macOS), we trust the bare PID-alive check and accept the small reuse
    risk.
    """
    if not _is_pid_alive(agent.pid):
        return True
    if agent.pid_start is None:
        return False
    return pid_start_time(agent.pid) != agent.pid_start


SLEEPER_ROW_PID_START = -1
"""``pid_start`` of a sleeper row that has no process: no process has it."""


def process_is_alive(pid: int, pid_start: int | None) -> bool:
    """The test :func:`is_stale` applies: ``pid`` alive, and its start time
    unchanged when one was recorded (so a recycled pid reads as dead)."""
    if not _is_pid_alive(pid):
        return False
    if pid_start is None:
        return True
    return pid_start_time(pid) == pid_start


def runner_is_alive(record: SleeperRecord) -> bool:
    """Whether the runner ``record`` names is still running."""
    return record.runner_pid is not None and process_is_alive(
        record.runner_pid, record.runner_pid_start
    )


def format_age(ts: datetime | None, *, now: datetime | None = None) -> str:
    """Render ``ts`` as a human age, e.g. ``"4s ago"`` / ``"1h 3m ago"``.

    ``None`` renders as the word ``never`` rather than an empty string, because
    every caller of this is writing a diagnosis a human will read once, and
    "never" is the answer that matters most in all of them.
    """
    if ts is None:
        return "never"
    reference = now or datetime.now(UTC)
    seconds = int((reference - ts).total_seconds())
    if seconds < 0:
        return f"{ts.isoformat()} (in the future — check the clocks on both hosts)"
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s ago"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m ago"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h ago"


_HOST_FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
"""Host labels that are safe to use as a ``peers/<host>.json`` filename.

Deliberately the same shape the bridge validates a peer's self-declared label
against (``bridge.is_valid_host``), minus the length cap, and enforced a second
time here because this module turns the label into a **path**. A label with a
``/`` or a leading ``.`` would escape the peers directory; this module must not
depend on another module having checked first.
"""


PeerLinkState = Literal["attached", "reconnecting", "stopped"]


def peer_link_state(link: PeerLink) -> PeerLinkState:
    """Which of the three states a bridge to ``link.host`` is in (issue #34).

    - ``attached``: the bridge process is running and its link is up, so mail
      for the peer is forwarded continuously.
    - ``reconnecting``: a ``conjoin`` (the connect end) is running but its link
      is down and its reconnect loop is retrying. The peer's mirrored agents
      stay addressable and mail queues in the outbound inbox until the
      reconnect drains it.
    - ``stopped``: no bridge process for that host is running -- it exited,
      crashed or was killed -- or its ``conjoin`` has begun a clean exit
      (``stopping_at`` set). Mail for the peer is refused.

    Liveness is the same PID + start-time test :func:`is_stale` applies to
    agents, because a mirrored ``@host`` row is owned by the bridge's pid: the
    link and its rows must be judged alive identically or ``list`` and
    ``list_agents`` would disagree. ``detached_at`` marks a link that dropped,
    never a process that ended -- a bridge killed with SIGKILL writes nothing --
    so it separates attached from reconnecting and nothing more. A ``serve``
    end has no reconnect loop: its process ends with its link, so a detached
    serve link is stopped even in the moment before that process exits.

    ``stopping_at`` is checked first because pid liveness lags a clean exit:
    ``conjoin`` clears its mirrored rows and exits tens of milliseconds later.
    It marks the record stopping before that clear, so there is no moment at
    which its rows are gone and its link still reads as reconnecting.
    """
    if link.stopping_at is not None:
        return "stopped"
    if not process_is_alive(link.bridge_pid, link.bridge_pid_start):
        return "stopped"
    if link.detached_at is None:
        return "attached"
    return "reconnecting" if link.role == "connect" else "stopped"


class AgentIdHeld(RuntimeError):
    """``register_agent(refuse_live_holder=True)`` found a live row it would take over."""

    def __init__(self, holder: Agent) -> None:
        held_by = (
            f"sleeper {holder.name} ({holder.sleeper})"
            if holder.sleeper is not None
            else f"live pid {holder.pid}"
        )
        super().__init__(f"{holder.agent_id} is held by {held_by}")
        self.holder = holder


REMOTE_ACCESS_KEY = "sleeper_remote_access"
"""The ``config.json`` key of the remote sleeper management switch (#86)."""


class RemoteAccess(BaseModel):
    """The switch while it is on: when it was turned on, and the ``PATH`` recorded then.

    Either may be ``None`` if the key was written by hand without it; a remote
    create then fails, naming ``remote-access on`` as the way to record a ``PATH``.
    """

    enabled_at: datetime | None
    path_env: str | None


class StateStore:
    """Filesystem-backed state store for the Spanreed bus."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or default_state_root()
        private_dir(self.root, parents=True)
        self._inboxes_dir = self.root / "inboxes"
        self._cursors_dir = self.root / "cursors"
        self._peers_dir = self.root / "peers"
        private_dir(self._inboxes_dir)
        private_dir(self._cursors_dir)
        private_dir(self._peers_dir)
        self.sleepers = SleeperDir(self.root / "sleepers")
        self.agy = AgyDir(self.root / "agy")
        self._registry_path = self.root / "registry.json"
        self._registry_lock_path = self.root / "registry.lock"
        self._config_path = self.root / "config.json"
        self._activity_log_path = self.root / "activity-log.jsonl"

    # ------------------------------------------------------------------ registry

    @contextlib.contextmanager
    def _registry_lock(self) -> Generator[None, None, None]:
        """Exclusive advisory lock on the registry (fcntl-based, single-host)."""
        touch_private(self._registry_lock_path)
        fd = os.open(self._registry_lock_path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _read_registry_unlocked(self) -> list[Agent]:
        if not self._registry_path.exists():
            return []
        return _RegistryDoc.model_validate_json(self._registry_path.read_text()).agents

    def _write_registry_unlocked(self, agents: list[Agent]) -> None:
        tmp = self._registry_path.with_suffix(".json.tmp")
        write_private_text(tmp, _RegistryDoc(agents=agents).model_dump_json(indent=2))
        tmp.replace(self._registry_path)

    def register_agent(
        self,
        name: str,
        working_dir: str,
        pid: int,
        agent_id: str | None = None,
        *,
        refuse_live_holder: bool = False,
        agy: AgyRow | None = None,
    ) -> Agent:
        """Insert or update an agent in the registry. Returns the (refreshed) Agent.

        ``refuse_live_holder`` makes the upsert conditional: if the id is held
        by a LIVE row with a different pid, raise :class:`AgentIdHeld` instead
        of taking it over. The check runs inside the registry lock, so it is
        atomic with the write -- a caller checking first and registering second
        leaves a window two starters can both pass through (#65). Off by
        default, because the SessionStart hook's upsert-over-the-previous-
        session is deliberate (#16).

        If ``agent_id`` is supplied and already present, the existing entry is
        refreshed (upsert): ``pid``/``pid_start``/``last_seen`` are updated and
        ``status`` is **reset to ``None``**. Name, working_dir, and focus are
        preserved across re-registration — the SessionStart hook fires on every
        restart and would otherwise wipe any manual rename / focus the agent set
        last session. ``status`` is the exception: a fresh session isn't
        ``blocked`` just because the last one was, so a stale status is reset
        rather than carried. If ``agent_id`` is omitted, a fresh random one is
        generated and a new entry is added.

        ``agy`` is the row's Antigravity wake state, set only by ``spanreed agy``.
        An upsert that passes it replaces it. One that does not keeps it while
        the pid and its start time are unchanged (the session's own MCP
        ``register_agent`` call must not turn a not-live agy row into an ordinary
        live one), and clears it when either changes, which is another process
        taking the row over, a recycled pid included.
        """
        if agent_id is not None:
            validate_agent_id(agent_id, qualified_ok=False)
        new_entry = Agent(
            agent_id=agent_id if agent_id is not None else _new_id("agent"),
            name=name,
            working_dir=working_dir,
            pid=pid,
            pid_start=pid_start_time(pid),
            last_seen=datetime.now(UTC),
            agy=agy,
        )
        if refuse_live_holder and (record := self.sleeper_for(new_entry.agent_id)):
            # A sleeper holds its id while asleep, with no process to be live.
            raise AgentIdHeld(self._sleeper_row(record, None))
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            for i, existing in enumerate(agents):
                if existing.agent_id == new_entry.agent_id:
                    if (
                        refuse_live_holder
                        and existing.pid != new_entry.pid
                        and not is_stale(existing)
                    ):
                        raise AgentIdHeld(existing)
                    # Refresh session-state fields; preserve name/working_dir/
                    # focus (agent customizations). Reset status — a stale
                    # status from a prior session would mislead the fleet view.
                    if agy is not None:
                        existing.agy = agy
                    elif (existing.pid, existing.pid_start) != (
                        new_entry.pid,
                        new_entry.pid_start,
                    ):
                        existing.agy = None
                    existing.pid = new_entry.pid
                    existing.pid_start = new_entry.pid_start
                    existing.last_seen = new_entry.last_seen
                    existing.status = None
                    agents[i] = existing
                    self._write_registry_unlocked(agents)
                    return existing
            agents.append(new_entry)
            self._write_registry_unlocked(agents)
        return new_entry

    def set_name(self, agent_id: str, name: str) -> Agent | None:
        """Update an agent's display name. Returns updated Agent, or ``None`` if not registered.

        Persists across re-registration (the SessionStart hook won't overwrite it).
        """
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            for agent in agents:
                if agent.agent_id == agent_id:
                    agent.name = name
                    self._write_registry_unlocked(agents)
                    return agent
            return None

    def set_focus(self, agent_id: str, focus: str | None) -> Agent | None:
        """Update an agent's focus. Returns the updated Agent, or ``None`` if not registered.

        Empty string ``focus`` is normalized to ``None`` (cleared).
        """
        normalized = focus if focus else None
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            for agent in agents:
                if agent.agent_id == agent_id:
                    changed = agent.focus != normalized
                    agent.focus = normalized
                    self._write_registry_unlocked(agents)
                    if changed:
                        self._append_activity(agent, "focus", normalized)
                    return agent
            return None

    def set_status(self, agent_id: str, status: Status | None) -> Agent | None:
        """Update an agent's status. Returns the updated Agent, or ``None`` if not registered.

        Pure registry write — does NOT notify any peer (status is pull-queried
        via ``list_agents``, not pushed). Reset to ``None`` on re-registration.
        """
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            for agent in agents:
                if agent.agent_id == agent_id:
                    changed = agent.status != status
                    agent.status = status
                    self._write_registry_unlocked(agents)
                    if changed:
                        self._append_activity(agent, "status", status)
                    return agent
            return None

    def set_agy_wake(self, agent_id: str, pid: int, pid_start: int | None, agy: AgyRow) -> bool:
        """Write an Antigravity session's wake state onto its row (the waker's write).

        Only while the row is still that session's: the same pid, the same start
        time where the row has one, and an ``agy`` field. Returns whether it
        wrote. A row taken over by another process is left alone.
        """
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            for agent in agents:
                same = agent.pid == pid and agent.pid_start in (None, pid_start)
                if agent.agent_id == agent_id and same and agent.agy is not None:
                    if agent.agy != agy:
                        agent.agy = agy
                        self._write_registry_unlocked(agents)
                    return True
            return False

    def deregister_agent(self, agent_id: str) -> None:
        """Remove an agent from the registry. No-op if not present."""
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            kept = [a for a in agents if a.agent_id != agent_id]
            if len(kept) != len(agents):
                self._write_registry_unlocked(kept)

    def list_agents(self, *, include_stale: bool = False) -> list[Agent]:
        """Return registered agents. By default filters out ones not present.

        Every local sleeper is in the result, its ``sleeper`` field taken from
        its record. A sleeper whose row is missing (an older binary pruned it)
        gets a row built from the record, so it stays addressable. That row is
        not written back; the registry on disk is left as it was.

        An Antigravity session's row gets ``waker_dead`` overlaid when its waker
        is gone or its session record is missing (:func:`overlay_wake`), so
        nothing that reads the registry, a ``conjoin`` peer included, sees a
        wake nobody can deliver.
        """
        with self._registry_lock():
            agents = self._read_registry_unlocked()
        agents = [overlay_wake(a, self.agy) if a.agy is not None else a for a in agents]
        records = {r.agent_id: r for r in self.sleepers.records()}
        agents = [
            self._sleeper_row(records[a.agent_id], a) if a.agent_id in records else a
            for a in agents
        ]
        seen = {a.agent_id for a in agents}
        agents += [self._sleeper_row(r, None) for r in records.values() if r.agent_id not in seen]
        if include_stale:
            return agents
        return [a for a in agents if self.is_present(a, set(records))]

    def is_present(self, agent: Agent, sleeper_ids: set[str] | None = None) -> bool:
        """Whether ``agent`` is on the bus. The one liveness test; :func:`is_stale`
        alone is wrong for a sleeper.

        A local sleeper is present for as long as its record exists, asleep or
        not: its record decides, not its pid. Every other row, including a
        mirrored sleeper from a peer, is present while its pid is live.
        ``sleeper_ids`` saves a directory listing when checking many rows.
        """
        if sleeper_ids is None:
            sleeper_ids = self.sleeper_ids()
        return agent.agent_id in sleeper_ids or not is_stale(agent)

    def sleeper_ids(self) -> set[str]:
        return {sleeper_agent_id(n) for n in self.sleepers.names()}

    def sleeper_for(self, agent_id: str) -> SleeperRecord | None:
        """The local sleeper record behind ``agent_id``, if it is one."""
        if not agent_id.startswith("agent-") or "@" in agent_id:
            return None
        return self.sleepers.read(agent_id.removeprefix("agent-"))

    @staticmethod
    def _sleeper_row(record: SleeperRecord, row: Agent | None) -> Agent:
        """``row`` with its ``sleeper`` state from ``record``, or a row built from it."""
        if row is not None:
            return row.model_copy(update={"sleeper": record.state})
        return Agent(
            agent_id=record.agent_id,
            name=record.name,
            working_dir=record.cwd,
            pid=0,
            # Never a real start time. An older spanreed reads pid 0 as alive
            # (kill(0, 0) signals its own process group) and, with pid_start
            # null, would trust that: it would list an asleep sleeper as LIVE
            # and tell senders "Delivered". A start time that cannot match
            # makes it read the row as stale instead, which is the truth to
            # a binary that cannot wake it.
            pid_start=SLEEPER_ROW_PID_START,
            last_seen=record.created_at,
            sleeper=record.state,
        )

    def prune_stale(self) -> int:
        """Permanently remove stale agents from the registry. Returns count removed.

        Never removes a local sleeper's row: it is present while its record is.
        """
        sleeper_ids = self.sleeper_ids()
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            live = [a for a in agents if self.is_present(a, sleeper_ids)]
            removed = len(agents) - len(live)
            if removed:
                self._write_registry_unlocked(live)
        return removed

    def sync_remote_agents(
        self,
        home_host: str,
        remote_agents: list[Agent],
        owner_pid: int,
        owner_pid_start: int | None,
    ) -> None:
        """Mirror a peer's agents into this registry, qualified by ``@home_host``.

        Used by the cross-host bridge. ``remote_agents`` are the peer's *bare*
        local agents; each is stored locally as ``<id>@<home_host>`` owned by
        the bridge's own pid/pid_start, so :func:`is_stale` treats them as live
        exactly while the bridge process is. For ``conjoin`` that process is the
        long-lived reconnect loop, so the rows outlive a dropped link and stay
        addressable while it reconnects (issue #34). Replaces any prior
        ``@home_host`` entries (so departed remote agents drop out).
        """
        suffix = f"@{home_host}"
        now = datetime.now(UTC)
        # A peer's ids arrive off the wire. Each must be a bare local id: one
        # already carrying `@` would be double-qualified, and one with `/` would
        # later become an inbox path outside the state root.
        for a in remote_agents:
            validate_agent_id(a.agent_id, qualified_ok=False)
        mirrored = [
            Agent(
                agent_id=f"{a.agent_id}{suffix}",
                name=a.name,
                working_dir=a.working_dir,
                pid=owner_pid,
                pid_start=owner_pid_start,
                last_seen=now,
                focus=a.focus,
                status=a.status,
                sleeper=a.sleeper,
                agy=a.agy,
            )
            for a in remote_agents
        ]
        with self._registry_lock():
            kept = [a for a in self._read_registry_unlocked() if not a.agent_id.endswith(suffix)]
            self._write_registry_unlocked(kept + mirrored)

    def clear_remote_agents(self, home_host: str) -> None:
        """Remove all mirrored ``@home_host`` entries (bridge teardown)."""
        suffix = f"@{home_host}"
        self._drop_rows(lambda a: a.agent_id.endswith(suffix))

    def clear_agents_owned_by(self, owner_pid: int, owner_pid_start: int | None) -> None:
        """Remove every mirrored row one bridge process owns (``conjoin`` exiting).

        Keyed on the owner rather than a host because the reconnect loop does not
        know the label a peer declares in its hello, and a peer may come back
        under another one: every row this process mirrored must go when it ends.
        """
        self._drop_rows(
            lambda a: "@" in a.agent_id and (a.pid, a.pid_start) == (owner_pid, owner_pid_start)
        )

    def _drop_rows(self, doomed: Callable[[Agent], bool]) -> None:
        with self._registry_lock():
            agents = self._read_registry_unlocked()
            kept = [a for a in agents if not doomed(a)]
            if len(kept) != len(agents):
                self._write_registry_unlocked(kept)

    # ------------------------------------------------------------------ peers

    def _peer_path(self, host: str) -> Path:
        """Path of ``host``'s peer record. Raises on a label that isn't a filename."""
        if not _HOST_FILENAME_RE.fullmatch(host):
            raise ValueError(
                f"{host!r} is not a usable peer host label: it must start with a letter "
                "or digit and contain only letters, digits, '.', '-' or '_'. The label is "
                "used as a filename under peers/, so anything else could escape that "
                "directory."
            )
        return self._peers_dir / f"{host}.json"

    def write_peer_link(self, link: PeerLink) -> None:
        """Persist a bridge's view of one peer (atomically). Overwrites by host.

        ``stopping_at`` is sticky for the process that owns the record: once
        :meth:`mark_peer_links_stopping` has set it, a later write from that same
        bridge process (its reader thread can still persist a note after the
        exit began) carries it forward rather than erasing it. A record owned by
        another process is overwritten as before.
        """
        path = self._peer_path(link.host)
        with _PEER_WRITE_LOCK:
            if link.stopping_at is None:
                on_disk = self.read_peer_link(link.host)
                if (
                    on_disk is not None
                    and on_disk.stopping_at is not None
                    and (on_disk.bridge_pid, on_disk.bridge_pid_start)
                    == (link.bridge_pid, link.bridge_pid_start)
                ):
                    link = link.model_copy(update={"stopping_at": on_disk.stopping_at})
            tmp = path.with_suffix(".json.tmp")
            write_private_text(tmp, link.model_dump_json(indent=2))
            tmp.replace(path)

    def mark_peer_links_stopping(self, owner_pid: int, owner_pid_start: int | None) -> None:
        """Mark every peer record one bridge process owns as stopping (``conjoin`` exiting).

        Called before :meth:`clear_agents_owned_by`, so no reader ever sees the
        rows gone while the record still reads as reconnecting (issue #34).
        Keyed on the owner for the same reason that method is.
        """
        now = datetime.now(UTC)
        # Held across the read as well as the write: a note the reader thread
        # persists between the two would otherwise be overwritten by the copy
        # read before it (issue #122).
        with _PEER_WRITE_LOCK:
            for link in self.list_peer_links():
                if (link.bridge_pid, link.bridge_pid_start) != (owner_pid, owner_pid_start):
                    continue
                if link.stopping_at is None:
                    self.write_peer_link(link.model_copy(update={"stopping_at": now}))

    def list_peer_links(self) -> list[PeerLink]:
        """Every peer record on this bus, attached or not, sorted by host.

        Records are read by globbing the directory rather than by building a
        path from a caller-supplied host, so an untrusted ``@host`` suffix from
        a message address can never be turned into a path here. Unreadable or
        malformed files are skipped: a corrupt peer record must not take down
        ``list`` or message resolution, which is the surface that has to keep
        working while a bridge is misbehaving.
        """
        links: list[PeerLink] = []
        for path in sorted(self._peers_dir.glob("*.json")):
            try:
                links.append(PeerLink.model_validate_json(path.read_text()))
            except (OSError, ValueError):
                continue
        return sorted(links, key=lambda peer_link: peer_link.host)

    def read_peer_link(self, host: str) -> PeerLink | None:
        """The peer record for ``host``, or ``None`` if this bus has never bridged it."""
        return next((link for link in self.list_peer_links() if link.host == host), None)

    # ------------------------------------------------------------------ inboxes

    def inbox_path(self, agent_id: str) -> Path:
        # Every inbox read and write goes through here, including the bridge
        # delivering a peer's frame verbatim, so this is the one place a
        # traversal in `to_agent` can be stopped (#12).
        return self._inboxes_dir / f"{validate_agent_id(agent_id)}.jsonl"

    def _resolve_recipient(self, to_agent: str) -> str:
        """Resolve ``to_agent`` to a registered ``agent_id``, or raise.

        A bare ``inbox.open("a")`` will happily create an inbox for any string,
        so addressing a message by display *name* (or a typo) silently lands it
        in a file no monitor tails — the message is lost with no error to the
        sender. This guards that: the recipient must be in the registry.

        Resolution, in order:

        - ``to_agent`` is a known ``agent_id`` → use it as-is, **stale included**.
          An id is canonical and unambiguous, and a session that is merely
          restarting must keep accepting mail that waits for it. (The caller is
          still told it was not delivered to a running session — see
          :meth:`delivery_verdict`.) The exception is a mirrored ``<id>@<host>``
          row whose owning bridge process is gone: no ``conjoin`` for that host
          is running, so nothing would ever forward the mail, and it is refused
          (issue #34). So is one whose host's peer record already reads
          ``stopped`` while the row's owner still lives, when that record
          describes the row's owner: a ``conjoin`` marks its record stopping a
          few milliseconds before it clears its rows, and the resolver must not
          accept what :meth:`delivery_verdict` then reports as having no bridge
          (issue #122). The exception to that guarantee: a row owned by a live
          bridge other than the one the record names resolves as before, even
          when the record reads ``stopped``. Both ends of a bridge write the
          record, so the record names whichever wrote it last; in a
          bidirectional pair, for example, the other bridge may be either the
          ``connect`` end or the ``serve`` end, and a second ``conjoin`` to the
          same host can be the other one too. For such a send
          :meth:`delivery_verdict`, which judges by the record, may still say
          ``NO BRIDGE IS RUNNING`` although that other bridge forwards the mail.
          See "Two bridges sharing one host's peer record" in
          ``docs/open-questions.md``. A bridge that is only reconnecting keeps
          its process, and so its rows, alive.
        - ``to_agent`` matches exactly one **live** agent's display name →
          resolve to that agent's id (``send_message("ksrpc", ...)`` works).
        - several live agents share the name → ambiguous, raise.
        - the name matches only agents whose session has **exited** → raise.
          This is the silent-loss case from issue #55: two dead rows shared a
          display name with a live agent, a send to that name resolved to a dead
          local inbox, and the sender was told it succeeded. A stopped session is
          never a name-resolution target; addressing one requires its exact id.
        - otherwise → unknown recipient, raise with a message that distinguishes
          *no such agent* from *this host has no synced registry for that host*.
          Those are different faults and the second one reads exactly like the
          first unless the error says so (issue #55).
        """
        agents = self.list_agents(include_stale=True)
        exact = next((a for a in agents if a.agent_id == to_agent), None)
        if exact is not None:
            if "@" in to_agent and (is_stale(exact) or self._owning_link_stopped(exact)):
                raise ValueError(self._no_bridge_running_error(to_agent))
            return to_agent
        by_name = [a for a in agents if a.name == to_agent]
        sleeper_ids = self.sleeper_ids()
        live_by_name = [a for a in by_name if self.is_present(a, sleeper_ids)]
        if len(live_by_name) == 1:
            return live_by_name[0].agent_id
        if len(live_by_name) > 1:
            ids = ", ".join(f"{a.agent_id} (pid {a.pid})" for a in live_by_name)
            raise ValueError(
                f"{to_agent!r} is a display name shared by multiple live agents "
                f"({ids}); address by agent_id. Agents whose session has exited are "
                f"not counted here, so this is a genuine ambiguity between running "
                f"sessions."
            )
        if by_name:
            raise ValueError(self._stale_name_error(to_agent, by_name))
        raise ValueError(self._unknown_recipient_error(to_agent, agents).strip())

    def _owning_link_stopped(self, row: Agent) -> bool:
        """True iff ``row``'s host's peer record reads ``stopped`` and describes
        the bridge that owns ``row``.

        The record is keyed only by host, and both ends of a bridge write it,
        so a bidirectional pair of ``conjoin``s gives one host two bridges
        sharing it: this host's ``connect`` and the ``serve`` the peer's
        ``conjoin`` started here. A row mirrored by the other, live bridge says
        nothing about the record's bridge stopping (#127 review).
        """
        host = row.agent_id.rpartition("@")[2]
        link = self.read_peer_link(host) if _HOST_FILENAME_RE.fullmatch(host) else None
        return (
            link is not None
            and (row.pid, row.pid_start) == (link.bridge_pid, link.bridge_pid_start)
            and peer_link_state(link) == "stopped"
        )

    @staticmethod
    def _stale_name_error(to_agent: str, dead_rows: list[Agent]) -> str:
        """Why a display name matching only exited sessions is refused, not resolved."""
        rows = ", ".join(
            f"{a.agent_id} (pid {a.pid}, no longer running, last registered "
            f"{a.last_seen.isoformat()})"
            for a in dead_rows
        )
        return (
            f"{to_agent!r} is a display name, and every agent carrying it on this bus "
            f"has STOPPED: {rows}. Refusing to resolve it. Delivering here would append "
            f"to an inbox file that no monitor is tailing and report success to you, "
            f"which is how a message is lost with nobody noticing. If you meant one of "
            f"those inboxes anyway — a session that is restarting does pick its mail up "
            f"— address it by its exact agent_id, which still resolves. Otherwise call "
            f"list_agents for the agents that are actually running; a live agent may "
            f"carry a longer display name that these stale rows were shadowing."
        )

    def _unknown_recipient_error(self, to_agent: str, agents: list[Agent]) -> str:
        """Why ``to_agent`` matched nothing — host-aware.

        The pre-#55 message said only "Call list_agents to find the recipient's
        agent_id". For a ``<id>@<host>`` address whose host has never synced its
        registry, ``list_agents`` returns nothing for that host and so *confirms*
        the wrong conclusion — the agent looks gone when in fact this host has
        never been told about it. Three days were lost to that. So an address
        that names a host is diagnosed against that host's bridge record.
        """
        if "@" not in to_agent:
            return (
                f"{to_agent!r} is not a registered agent_id or display name on this "
                f"host. Call list_agents to find the recipient's agent_id (pass "
                f"include_stale=true to also see agents whose session has exited). If "
                f"you meant an agent on ANOTHER host, address it as "
                f"<agent_id>@<host>: `spanreed list` shows which hosts are bridged to "
                f"this one and when each last synced its registry."
            )
        local_part, _, host = to_agent.rpartition("@")
        link = self.read_peer_link(host) if _HOST_FILENAME_RE.fullmatch(host) else None
        prefix = (
            f"{to_agent!r} is not a registered agent_id on this host. It addresses "
            f"{local_part!r} on host {host!r}, which is reachable only through a "
            f"`spanreed conjoin` bridge. "
        )
        not_evidence = (
            f"This is NOT evidence that {local_part!r} has stopped: list_agents on this "
            f"host cannot see it either, for exactly the same reason, so an empty "
            f"list_agents here confirms nothing about {host!r}. "
        )
        if link is None:
            return (
                prefix + f"This bus has NO BRIDGE to {host!r} — no `spanreed conjoin` "
                f"has ever attached that host here, so none of its agents have ever "
                f"been addressable from this host. " + not_evidence + f"Start the "
                f"bridge with `spanreed conjoin {host}` and wait for the first registry "
                f"sync; `spanreed list` shows every peer this bus has bridged and when "
                f"each last synced."
            )
        state = peer_link_state(link)
        if state == "stopped":
            return (
                prefix + self._bridge_stopped(host, link) + f"Mirrored agents are dropped "
                f"when their bridge process ends, so nothing on {host!r} is addressable "
                f"from this host until the bridge is restarted (`spanreed conjoin "
                f"{host}`). " + not_evidence
            )
        if state == "reconnecting":
            known = sorted(a.agent_id for a in agents if a.agent_id.endswith(f"@{host}"))
            return (
                prefix + self._bridge_reconnecting(host, link) + f"The agents its last "
                f"registry snapshot named stay addressable while it reconnects, and "
                f"{local_part!r} is not among them: "
                f"{', '.join(known) if known else '(none)'}. If it registered on "
                f"{host!r} after that snapshot, it becomes addressable at the first "
                f"sync after the reconnect. " + not_evidence
            )
        attached_for = format_age(link.attached_at)
        if link.last_registry_at is None:
            return (
                prefix + f"The bridge to {host!r} is ATTACHED (conjoin pid "
                f"{link.bridge_pid}, role {link.role}, attached {attached_for}) but has "
                f"NEVER RECEIVED A REGISTRY SNAPSHOT from {host!r}, so this host knows "
                f"none of its agents and can address none of them. Registry sync and "
                f"message transport are independent paths: messages would still cross "
                f"this bridge in both directions, which is why everything else looks "
                f"healthy. " + not_evidence + f"We have asked {host!r} to advertise "
                f"{link.registry_requests_sent} time(s); the last frame of any kind "
                f"arrived {format_age(link.last_frame_at)}. Run `spanreed list` here "
                f"for the full peer state, and `spanreed list` ON {host!r} to check it "
                f"has live local agents to advertise."
            )
        synced = format_age(link.last_registry_at)
        if not link.last_registry_agents:
            peer_rows = (
                f" At that moment the registry on {host} held {link.peer_registry_rows} "
                f"local row(s), {link.peer_stale_rows} of which {host!r} judged stale and "
                f"therefore withheld."
                if link.peer_registry_rows is not None
                else ""
            )
            return (
                prefix + f"The bridge to {host!r} is ATTACHED and last synced {synced}, "
                f"but that snapshot advertised ZERO AGENTS.{peer_rows} The bridge is "
                f"working; {host!r} has nothing live to advertise, so the fix belongs on "
                f"{host!r}: run `spanreed list` there and check its own agents are "
                f"registered and their pids alive. " + not_evidence
            )
        known = sorted(a.agent_id for a in agents if a.agent_id.endswith(f"@{host}"))
        advertising = ", ".join(known) if known else "(none currently in the registry)"
        return (
            prefix + f"The bridge to {host!r} is ATTACHED and healthy — it synced "
            f"{link.last_registry_agents} agent(s) {synced}, over "
            f"{link.registry_syncs} sync(s) — so this is a genuinely unknown agent "
            f"rather than a sync failure. {host!r} is currently advertising: "
            f"{advertising}. Call list_agents for the full set."
        )

    @staticmethod
    def _bridge_stopped(host: str, link: PeerLink) -> str:
        """The bridge process for ``host`` is gone, and when it last ran."""
        dropped = (
            f"its link dropped {format_age(link.detached_at)}"
            if link.detached_at is not None
            else "it was killed without tearing its link down"
        )
        ended = (
            f"shut down cleanly {format_age(link.stopping_at)}"
            if link.stopping_at is not None
            else "is no longer running"
        )
        return (
            f"NO BRIDGE IS RUNNING to {host!r}: the `spanreed conjoin` process that "
            f"owned it (pid {link.bridge_pid}, role {link.role}) {ended}. "
            f"It last connected {format_age(link.attached_at)}, and {dropped}. "
        )

    @staticmethod
    def _bridge_reconnecting(host: str, link: PeerLink) -> str:
        """``conjoin`` for ``host`` is running; its link is down and retrying."""
        return (
            f"The bridge to {host!r} is RECONNECTING: its `spanreed conjoin` process "
            f"(pid {link.bridge_pid}) is running, but the link dropped "
            f"{format_age(link.detached_at)} and it is retrying. It last connected "
            f"{format_age(link.attached_at)}. "
        )

    def _no_bridge_running_error(self, to_agent: str) -> str:
        """Why an exact mirrored id whose bridge process has ended is refused."""
        host = to_agent.rpartition("@")[2]
        link = self.read_peer_link(host) if _HOST_FILENAME_RE.fullmatch(host) else None
        why = (
            self._bridge_stopped(host, link)
            if link is not None and peer_link_state(link) == "stopped"
            else "The `spanreed conjoin` process that mirrored it is no longer running. "
        )
        return (
            f"{to_agent!r} is a mirrored entry for host {host!r}, and there is no bridge "
            f"running to deliver it. " + why + f"Refusing rather than queuing: mail for "
            f"another host is accepted only while a `spanreed conjoin` for that host is "
            f"running, connected or reconnecting, because nothing forwards it until one is "
            f"started again. This row is left over from that process and says nothing about whether "
            f"the agent on {host!r} is running. Restart the bridge with `spanreed conjoin "
            f"{host}` and send again once it has synced; `spanreed list` shows every peer "
            f"and its state."
        )

    def delivery_verdict(self, agent_id: str) -> tuple[bool, str]:
        """Whether a live process is watching ``agent_id``'s inbox, and why.

        Resolution succeeding does not mean anyone will read the message: an
        exact ``agent_id`` resolves even when that session has exited, because
        queuing mail for a restarting session is deliberate. The two facts must
        not be conflated in what the sender is told — reporting a queued message
        as delivered is the silent failure issue #55 calls worse than the bug it
        was reported for. Callers surface the second element verbatim.

        Returns ``(True, ...)`` only when something is actually tailing that
        inbox: a live local session, or — for a mirrored ``<id>@<host>`` inbox —
        an attached bridge that will forward it. A mirrored inbox has two other
        answers, and they read differently: *queued, bridge reconnecting* while
        a ``conjoin`` for the host runs with its link down, and *no bridge
        running* when none does (issue #34; see :func:`peer_link_state`).
        """
        entry = next(
            (a for a in self.list_agents(include_stale=True) if a.agent_id == agent_id), None
        )
        if entry is None and "@" not in agent_id:
            return False, (
                f"NOT DELIVERED TO A LIVE SESSION: nothing is registered as {agent_id!r} "
                f"on this bus, so the message sits in inboxes/{agent_id}.jsonl with no "
                f"agent and no bridge attached to it. Nothing will ever read it unless an "
                f"agent registers under exactly that id."
            )
        record = self.sleeper_for(agent_id)
        if record is not None:
            return self._sleeper_verdict(record)
        _, _, host = agent_id.rpartition("@")
        # A host-qualified id is judged by its bridge even with no row: a
        # `conjoin` that exits cleanly between the append and this verdict has
        # already cleared its rows, yet the next `conjoin` to that host
        # forwards every `*@<host>` inbox regardless of the registry.
        if "@" in agent_id:
            link = self.read_peer_link(host) if _HOST_FILENAME_RE.fullmatch(host) else None
            state = peer_link_state(link) if link is not None else "stopped"
            if link is None or state == "stopped":
                return False, (
                    f"NOT DELIVERED: NO BRIDGE IS RUNNING to {host!r}. {agent_id!r} is "
                    f"addressed to that host, but no `spanreed conjoin` process for it is "
                    f"running now. The message waits in the outbound inbox "
                    f"inboxes/{agent_id}.jsonl and goes out when the next `spanreed "
                    f"conjoin {host}` attaches; until a bridge to {host!r} is started "
                    f"again, nothing forwards it. Do not wait on a reply."
                )
            if state == "reconnecting":
                return False, (
                    f"QUEUED, BRIDGE RECONNECTING: {agent_id!r} is a mirrored entry for "
                    f"host {host!r}. " + self._bridge_reconnecting(host, link) + f"The "
                    f"message was appended to inboxes/{agent_id}.jsonl and is forwarded "
                    f"when the reconnect succeeds. Treat it as QUEUED, not delivered, and "
                    f"do not wait on a reply."
                )
            if entry is not None and entry.agy is not None and not entry.agy.live:
                return False, (
                    f"QUEUED, NOT WOKEN: {agent_id!r} is an Antigravity session on host "
                    f"{host!r} whose wake was {entry.agy.wake.upper()} in the registry "
                    f"snapshot {host} sent {format_age(link.last_registry_at)}"
                    + (f" ({entry.agy.note})" if entry.agy.note else "")
                    + f". The message is queued for the bridge to {host!r} (conjoin pid "
                    f"{link.bridge_pid}) and will be shown at that session's next turn; "
                    f"nothing will wake it for this message. Do not wait on a reply."
                )
            # "Was live in the snapshot" is only true when a row says so: with
            # no row, a fresh snapshot dropped the agent, or this bridge has not
            # synced yet (#120 review).
            evidence = (
                f"The recipient was live in the registry snapshot {host} sent "
                f"{format_age(link.last_registry_at)}; that snapshot is the only "
                f"evidence this host has of it"
                if entry is not None and link.last_registry_at is not None
                else f"No registry snapshot from {host} currently lists the recipient"
            )
            return True, (
                f"Queued for the bridge to {host!r} (conjoin pid {link.bridge_pid}, "
                f"attached {format_age(link.attached_at)}), which forwards "
                f"inboxes/{agent_id}.jsonl to {host!r} continuously. {evidence}, so "
                f"delivery beyond the bridge is not confirmed here."
            )
        assert entry is not None  # a bare id with no row returned above
        if is_stale(entry):
            return False, (
                f"NOT DELIVERED TO A LIVE SESSION: {agent_id} ({entry.name}) is in the "
                f"registry but its session is no longer running (pid {entry.pid} is gone, "
                f"or was recycled onto an unrelated process; it last registered "
                f"{entry.last_seen.isoformat()}). The message was appended to "
                f"inboxes/{agent_id}.jsonl, where it waits for that agent to restart — "
                f"nothing is tailing that file right now, so treat this as QUEUED, not "
                f"delivered, and do not block waiting for a reply. Call list_agents for "
                f"the agents that are actually running."
            )
        if entry.agy is not None:
            return self._agy_verdict(entry, entry.agy)
        return True, (
            f"Delivered to {agent_id} ({entry.name}), whose session is running "
            f"(pid {entry.pid}) and whose inbox monitor is tailing "
            f"inboxes/{agent_id}.jsonl."
        )

    @staticmethod
    def _agy_verdict(entry: Agent, agy: AgyRow) -> tuple[bool, str]:
        """:meth:`delivery_verdict` for a running local Antigravity session (#140).

        Live only while its wake is ``on`` or ``on_untested``; any other value,
        known or not, is not live (``docs/protocol.md``, ``registry.json``).
        """
        who = f"{entry.agent_id} ({entry.name}), an Antigravity session (agy pid {entry.pid}),"
        inbox = f"inboxes/{entry.agent_id}.jsonl"
        note = f" ({agy.note})" if agy.note else ""
        if agy.live:
            untested = (
                " on an agy version spanreed has not tested" if agy.wake == "on_untested" else ""
            )
            return True, (
                f"Delivered to {who} whose waker rings it{untested} when mail arrives while "
                f"it is idle, and whose hook announces the message at its next model call"
                f"{note}."
            )
        return False, (
            f"QUEUED, NOT WOKEN: {who} is running but its wake is {agy.wake.upper()}{note}. "
            f"The message was appended to {inbox} and will be shown at the session's next "
            f"turn; nothing will wake it for this message. Do not wait on a reply."
        )

    @staticmethod
    def _sleeper_verdict(record: SleeperRecord) -> tuple[bool, str]:
        """:meth:`delivery_verdict` for a local sleeper, from its record.

        Called after the append, and so after the wake the append triggered:
        ``asleep`` here means that wake did not happen or did not launch.
        """
        who = f"{record.agent_id} ({record.name}), a sleeper,"
        inbox = f"inboxes/{record.agent_id}.jsonl"
        if record.state == "asleep":
            failure = record.last_wake_failure
            why = (
                f"The wake failed {format_age(failure.at)}: {failure.reason}"
                if failure is not None
                else "No wake was launched."
            )
            return False, (
                f"QUEUED, NOT DELIVERED: {who} is ASLEEP and did not wake. {why} The "
                f"message waits in {inbox} and is delivered at the next wake (the next "
                f"message, or `spanreed sleeper wake {record.name}`). Treat it as queued "
                f"and do not wait for a reply."
            )
        if not runner_is_alive(record):
            return False, (
                f"QUEUED, NOT DELIVERED: {who} has a record saying "
                f"{record.state.upper()}, but its runner (pid {record.runner_pid}) is "
                f"gone: a crash, a reboot, or its tmux server ending. The message waits "
                f"in {inbox} until the sleeper is woken again. Treat it as queued and do "
                f"not wait for a reply."
            )
        if record.state == "sleeping":
            return False, (
                f"QUEUED, NOT DELIVERED YET: {who} is GOING TO SLEEP (runner pid "
                f"{record.runner_pid}, tmux session {record.tmux_session}). Once Claude "
                f"has exited, the runner checks the inbox against the transcript and "
                f"relaunches it if anything is unread, this message included."
            )
        return True, (
            f"Delivered to {who} which is AWAKE (runner pid {record.runner_pid}, tmux "
            f"session {record.tmux_session}). If this message woke it, its inbox monitor "
            f"hands the message over once Claude is up, usually within seconds."
        )

    # ------------------------------------------------------------------ sleepers

    def create_sleeper(
        self, record: SleeperRecord, before_write: Callable[[], None] | None = None
    ) -> SleeperRecord:
        """Record a new, asleep sleeper and give it a registry row.

        Refuses (:class:`SleeperError`) a name that already has a record, or
        whose id or display name a present agent holds: the same rule as #80,
        since two holders of a name split its mail. ``read_through`` is set to
        the end of the inbox, so a sleeper re-created under a retired one's name
        (``retire`` keeps the inbox) does not replay that history.

        ``before_write`` runs after every refusal and before anything is
        written, so whatever it does happens only for a create that goes ahead,
        and an exception from it leaves nothing created (``create --trust``,
        #148). It runs under the registry lock, which it must not take.

        The record is written before the row. A crash between the two leaves a
        record without a row, which :meth:`list_agents` covers.
        """
        with self.sleepers.lock(record.name):
            if self.sleepers.read(record.name) is not None:
                raise SleeperError(
                    f"a sleeper named {record.name!r} already exists; `spanreed sleeper "
                    f"list` shows it, and `spanreed sleeper retire {record.name}` removes it"
                )
            for agent in self.list_agents():
                if agent.agent_id == record.agent_id or agent.name == record.name:
                    raise SleeperError(
                        f"{record.name!r} is held by a running agent: {agent.agent_id} "
                        f"({agent.name}, pid {agent.pid}). A sleeper sharing its id or "
                        f"display name would split its mail. Pick another name, or stop "
                        f"that agent first."
                    )
            record = record.model_copy(update={"read_through": self._inbox_end(record.agent_id)})
            row = self._sleeper_row(record, None)
            with self._registry_lock():
                rows = self._read_registry_unlocked()
                # Again under the registry lock: a holder that registered since
                # the check above (a Codex worker on the same name) must not be
                # silently replaced. Its row is live, so this one is refused.
                taken = next(
                    (a for a in rows if a.agent_id == record.agent_id and not is_stale(a)), None
                )
                if taken is not None:
                    raise SleeperError(
                        f"{record.name!r} was taken by {taken.agent_id} (pid {taken.pid}) "
                        f"while the sleeper was being created; nothing was created"
                    )
                if before_write is not None:
                    before_write()
                self.sleepers.write(record)
                agents = [a for a in rows if a.agent_id != record.agent_id]
                self._write_registry_unlocked([*agents, row])
        return record

    def retire_sleeper(self, name: str) -> SleeperRecord:
        """Delete sleeper ``name``'s record and registry row. Its inbox is kept.

        Refused while its runner or its Claude is running: ``spanreed sleeper
        retire`` puts an awake sleeper to sleep first. A record that says awake
        with both gone (a crash) can be retired. The record goes first, so a
        crash between the two leaves only a pid-0 row, which is stale and pruned.
        """
        with self.sleepers.lock(name):
            record = self.sleepers.read(name)
            if record is None:
                raise SleeperError(f"there is no sleeper named {name!r}")
            claude_alive = record.claude_pid is not None and process_is_alive(
                record.claude_pid, record.claude_pid_start
            )
            if record.state != "asleep" and (runner_is_alive(record) or claude_alive):
                raise SleeperError(
                    f"sleeper {name!r} is {record.state} (runner pid {record.runner_pid}, "
                    f"tmux session {record.tmux_session}); it must be asleep to be retired"
                )
            self.sleepers.delete(name)
            self.deregister_agent(record.agent_id)
        return record

    def _inbox_end(self, agent_id: str) -> InboxPosition:
        """The position after the last line of ``agent_id``'s inbox."""
        position = InboxPosition()
        inbox = self.inbox_path(agent_id)
        if not inbox.exists():
            return position
        with inbox.open() as f:
            for number, line in enumerate(f, start=1):
                try:
                    msg_id = json.loads(line).get("msg_id")
                except (json.JSONDecodeError, AttributeError):
                    msg_id = None
                position = InboxPosition(line=number, msg_id=msg_id)
        return position

    def send_message(
        self,
        from_agent: str,
        to_agent: str,
        body: str,
        in_reply_to: str | None = None,
    ) -> Message:
        """Append a message to the recipient's inbox and return it.

        ``to_agent`` is resolved against the registry (see
        :meth:`_resolve_recipient`): an unknown recipient raises rather than
        silently creating a dead inbox, and a display name resolves to the one
        **live** agent carrying it.

        Returning normally means *appended*, which is not the same as
        *delivered*: an exact ``agent_id`` still resolves for a session that has
        exited, so the mail waits for its restart. Callers that report an
        outcome to a human or an agent must pair this with
        :meth:`delivery_verdict` and surface its explanation — the CLI and the
        MCP tool both do.
        """
        to_agent = self._resolve_recipient(to_agent)
        msg = Message(
            msg_id=_new_id("msg"),
            from_agent=from_agent,
            to_agent=to_agent,
            body=body,
            ts=datetime.now(UTC),
            in_reply_to=in_reply_to,
        )
        inbox = self.inbox_path(to_agent)
        with open_private(inbox) as f:
            f.write(msg.model_dump_json() + "\n")
        self._wake_after_append(to_agent)
        return msg

    def append_message(self, msg: Message) -> None:
        """Append a pre-built message to its recipient's inbox verbatim.

        Unlike :meth:`send_message`, this preserves the message's existing
        ``msg_id``/``ts``/``in_reply_to`` instead of minting new ones. Used by
        the cross-host bridge to deliver a message forwarded from a peer
        without breaking reply threading.

        Idempotent by ``msg_id``: a message already present in the inbox is not
        appended again, so the bridge's at-least-once resend after a reconnect
        doesn't double-deliver.

        The dedup scan reads only each line's ``msg_id`` and treats a line that
        does not parse as having none, as :meth:`_inbox_end` does. A torn line
        (module docstring) must not stop delivery: the bridge would drop every
        cross-host message to this agent while local sends still land (#134).
        """
        if msg.msg_id in self._inbox_msg_ids(msg.to_agent):
            return
        inbox = self.inbox_path(msg.to_agent)
        with open_private(inbox) as f:
            f.write(msg.model_dump_json() + "\n")
        self._wake_after_append(msg.to_agent)

    def _inbox_msg_ids(self, agent_id: str) -> set[str]:
        """The ``msg_id`` of every line of ``agent_id``'s inbox that has one.

        A line that does not parse, such as a torn one, contributes nothing. A
        line cut inside a multi-byte character is not valid UTF-8, so bytes that
        do not decode are replaced rather than raised; only that line is affected.
        """
        inbox = self.inbox_path(agent_id)
        if not inbox.exists():
            return set()
        ids: set[str] = set()
        with inbox.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    msg_id = json.loads(line).get("msg_id")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if isinstance(msg_id, str):
                    ids.add(msg_id)
        return ids

    def _wake_after_append(self, agent_id: str) -> None:
        """Wake ``agent_id`` if it is an asleep sleeper. **Every inbox writer calls this
        after appending** (``docs/architecture.md``, "Who does what"): a writer that
        skips it delivers mail that never wakes anyone. Never raises.
        """
        if "@" in agent_id or not self.sleepers.names():
            return
        # Imported here: the runner module imports this one.
        from spanreed.sleeper_runner import wake_if_needed

        wake_if_needed(self, agent_id)

    def recv_messages(
        self,
        agent_id: str,
        since_msg_id: str | None = None,
    ) -> list[Message]:
        """Read messages from an agent's inbox.

        If ``since_msg_id`` is given, return only messages after that id. If the
        cursor isn't found in the inbox (e.g. truncated), fail safe by returning
        everything — better to deliver too much than to silently drop messages.
        """
        inbox = self.inbox_path(agent_id)
        if not inbox.exists():
            return []
        messages: list[Message] = []
        with inbox.open() as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                messages.append(Message.model_validate_json(line))
        if since_msg_id is None:
            return messages
        for i, msg in enumerate(messages):
            if msg.msg_id == since_msg_id:
                return messages[i + 1 :]
        return messages

    # ------------------------------------------------------------------ cursors

    def _cursor_path(self, session_id: str) -> Path:
        return self._cursors_dir / session_id

    def get_cursor(self, session_id: str) -> str | None:
        path = self._cursor_path(session_id)
        if not path.exists():
            return None
        content = path.read_text().strip()
        return content or None

    def set_cursor(self, session_id: str, msg_id: str) -> None:
        path = self._cursor_path(session_id)
        # Appended, not `with_suffix`: that replaces everything after the LAST
        # dot, so every bridge key (`.bridge.<inbox>`) mapped to one shared
        # `.bridge.tmp`, and two conjoin processes raced on it (#47).
        tmp = path.with_name(path.name + ".tmp")
        write_private_text(tmp, msg_id)
        tmp.replace(path)

    # ------------------------------------------------------------------ config

    def _read_config(self) -> dict[str, object]:
        if not self._config_path.exists():
            return {}
        try:
            parsed = json.loads(self._config_path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else {}

    def get_status_tracking(self) -> bool:
        """Whether status tracking is enabled bus-wide (default off).

        Gates only whether ``session-start`` injects the status-maintenance
        instruction into agent context — ``set_status`` itself always works.
        """
        return bool(self._read_config().get("status_tracking", False))

    def set_status_tracking(self, enabled: bool) -> None:
        """Enable/disable status tracking bus-wide (persisted in config.json)."""
        self._set_config_flag("status_tracking", enabled)

    def get_activity_log(self) -> bool:
        """Whether activity logging is enabled bus-wide (default off).

        When on, ``set_focus``/``set_status`` append each transition to
        ``activity-log.jsonl``. When off, nothing is written — zero cost.
        """
        return bool(self._read_config().get("activity_log", False))

    def set_activity_log(self, enabled: bool) -> None:
        """Enable/disable activity logging bus-wide (persisted in config.json)."""
        self._set_config_flag("activity_log", enabled)

    def get_sleeper_remote_access(self) -> RemoteAccess | None:
        """The remote sleeper management switch, or ``None`` when it is off (#86).

        Off unless ``config.json`` holds ``sleeper_remote_access`` with
        ``"enabled": true``. An absent key, any other value, and an unreadable
        or malformed ``config.json`` all read as off: the check fails closed.
        Read from disk on every call, so ``on`` and ``off`` take effect on the
        next request without restarting a bridge.
        """
        value = self._read_config().get(REMOTE_ACCESS_KEY)
        if not isinstance(value, dict):
            return None
        fields = cast("dict[str, object]", value)
        if fields.get("enabled") is not True:
            return None
        enabled_at = fields.get("enabled_at")
        path_env = fields.get("path_env")
        try:
            at = datetime.fromisoformat(enabled_at) if isinstance(enabled_at, str) else None
        except ValueError:
            at = None
        return RemoteAccess(enabled_at=at, path_env=path_env if isinstance(path_env, str) else None)

    def set_sleeper_remote_access(self, path_env: str | None) -> None:
        """Turn the switch on, recording ``path_env`` for remote creates, or off (``None``).

        Off removes the key, which reads as off like anything else that is not
        ``"enabled": true``. The terminal check is the CLI's, not this method's.
        """
        config = self._read_config()
        if path_env is None:
            config.pop(REMOTE_ACCESS_KEY, None)
        else:
            config[REMOTE_ACCESS_KEY] = {
                "enabled": True,
                "enabled_at": datetime.now(UTC).isoformat(),
                "path_env": path_env,
            }
        self._write_config(config)

    def _set_config_flag(self, key: str, value: bool) -> None:
        config = self._read_config()
        config[key] = value
        self._write_config(config)

    def _write_config(self, config: dict[str, object]) -> None:
        tmp = self._config_path.with_suffix(".json.tmp")
        write_private_text(tmp, json.dumps(config, indent=2))
        tmp.replace(self._config_path)

    # ------------------------------------------------------------------ activity log

    def _append_activity(
        self, agent: Agent, kind: Literal["focus", "status"], value: str | None
    ) -> None:
        """Append a focus/status transition to the activity log, if enabled.

        No-op when activity logging is off. Called from ``set_focus``/
        ``set_status`` on a genuine change (callers skip no-op re-sets).
        """
        if not self.get_activity_log():
            return
        record = ActivityRecord(
            ts=datetime.now(UTC),
            agent_id=agent.agent_id,
            name=agent.name,
            kind=kind,
            value=value,
        )
        with open_private(self._activity_log_path) as f:
            f.write(record.model_dump_json() + "\n")

    def read_activity(
        self,
        *,
        since: datetime | None = None,
        agent: str | None = None,
    ) -> list[ActivityRecord]:
        """Read the activity log in chronological order, optionally filtered.

        ``since`` keeps records at or after that time; ``agent`` keeps records
        whose ``agent_id`` OR ``name`` matches (callers may know either).
        """
        if not self._activity_log_path.exists():
            return []
        records: list[ActivityRecord] = []
        with self._activity_log_path.open() as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                record = ActivityRecord.model_validate_json(line)
                if since is not None and record.ts < since:
                    continue
                if agent is not None and agent not in (record.agent_id, record.name):
                    continue
                records.append(record)
        return records

    # ------------------------------------------------------------------ blocking wait

    def wait_for_reply(
        self,
        agent_id: str,
        in_reply_to: str,
        timeout_s: float,
        *,
        poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    ) -> Message | None:
        """Block until a message replying to ``in_reply_to`` is in the agent's inbox.

        Returns the matching reply, or ``None`` on timeout. Considers *all*
        messages in the inbox — pre-existing matches are returned immediately,
        not skipped. (Skipping pre-existing was a footgun: any reply landing
        between the caller's ``send_message`` and ``wait_for_reply`` was
        silently missed.) Collision risk is essentially zero — msg_ids are
        random and in_reply_to matches exactly.

        Polls at ``poll_interval_s`` (default 100ms) until a match arrives or
        the deadline expires.
        """
        deadline = time.monotonic() + timeout_s
        while True:
            for msg in self.recv_messages(agent_id):
                if msg.in_reply_to == in_reply_to:
                    return msg
            if time.monotonic() >= deadline:
                return None
            time.sleep(poll_interval_s)
