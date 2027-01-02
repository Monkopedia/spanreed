"""Pure data types for the Spanreed bus protocol.

These types are the canonical wire format for messages and agent records on disk.
See docs/protocol.md for the spec these types implement.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

Status = Literal["idle", "working", "needs_input", "blocked"]
"""Self-reported agent status, ordered by escalating need for a human:

- ``idle`` — registered but not actively working.
- ``working`` — actively making progress; no human needed.
- ``needs_input`` — wants a human decision/answer; may still be proceeding.
- ``blocked`` — stopped; cannot continue without a human.

The "needs a human" set is ``{needs_input, blocked}`` — a peer or dashboard
partitions on that. ``idle`` is best-effort: an agent stops running exactly when
it goes idle, so it can't always report the transition (there's no Stop hook).
"""

SleeperState = Literal["asleep", "awake", "sleeping"]
"""A sleeper's state (``docs/architecture.md``, "Sleepers"). ``sleeping`` means
committed to sleep, with Claude being ended."""


_ID_PART_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ID_MAX_LEN = 200


def validate_agent_id(agent_id: str, *, qualified_ok: bool = True) -> str:
    """Return ``agent_id`` unchanged if it is a legal id, else raise ``ValueError``.

    An id becomes a filename (``inboxes/<id>.jsonl``), so a ``/`` in it escapes
    the state root, and ``@`` is how a bridge-qualified id (``<id>@<host>``)
    says "remote". Neither was checked anywhere, and both were reachable: a
    ``SPANREED_AGENT_NAME`` containing ``@`` made a *local* agent look remote,
    so a peer's routine sync deleted it; a peer's ``msg`` frame addressed to
    ``../../x`` wrote outside the state root (#12).

    A local id is one part: a leading letter or digit, then letters, digits,
    ``.``, ``_``, ``-``. A qualified id is ``<local>@<host>`` with the host in
    the same charset — the shape the bridge already requires of a peer's label.
    Pass ``qualified_ok=False`` where only a local id is legitimate (registering
    a session, minting an id from a name), so ``@`` cannot be self-assigned.
    """
    if len(agent_id) > _ID_MAX_LEN:
        raise ValueError(f"agent_id is longer than {_ID_MAX_LEN} characters: {agent_id[:40]!r}...")
    local, sep, host = agent_id.partition("@")
    if sep and not qualified_ok:
        raise ValueError(
            f"agent_id {agent_id!r} contains '@', which is reserved for bridge-qualified "
            f"ids (<id>@<host>); a local agent cannot use it"
        )
    parts = [local, host] if sep else [local]
    if not all(_ID_PART_RE.fullmatch(part) for part in parts):
        raise ValueError(
            f"agent_id {agent_id!r} is not legal: use letters, digits, '.', '_' or '-', "
            f"starting with a letter or digit"
            + (", with at most one '@' separating it from a host" if qualified_ok else "")
        )
    return agent_id


AGY_LIVE_WAKES = frozenset({"on", "on_untested"})
"""The only ``agy.wake`` values a reader treats as live. Any other value, including
one this binary does not know, is not live, so a state added later fails safe."""


class AgyRow(BaseModel):
    """An Antigravity session's wake state on its registry row (#140).

    ``wake`` is a plain string, not a closed set: a newer peer may send a state
    this binary does not know, and that must parse and read as not live
    (``docs/protocol.md``, ``registry.json``).
    """

    wake: str
    note: str | None = None

    @property
    def live(self) -> bool:
        return self.wake in AGY_LIVE_WAKES


class Agent(BaseModel):
    """An agent currently registered on the bus."""

    agent_id: str
    """Stable identifier (used for routing). Survives across messages."""

    name: str
    """Human-readable display name. Not unique on its own."""

    working_dir: str
    """Filesystem path where the agent's session is running."""

    pid: int
    """OS process id of the owning Claude Code session, for liveness checks."""

    pid_start: int | None = None
    """Start-time of ``pid`` captured at registration (Linux: clock ticks since
    boot, from ``/proc/<pid>/stat``; macOS: microseconds since the epoch, from
    ``sysctl``). Used to detect PID reuse — if the agent
    dies and the OS recycles its PID onto an unrelated process, the start-time
    won't match, so liveness checks can tell the agent is actually gone.

    ``None`` when the start-time couldn't be read, and on macOS rows written
    before spanreed read it there; liveness then falls back to a bare PID-alive check.
    """

    last_seen: datetime
    """Last time the agent renewed its presence in the registry (set on
    register/upsert). Informational only — liveness is PID-based, not
    last_seen-based, so a quiet-but-alive agent is never flagged stale."""

    focus: str | None = None
    """Optional self-set description of what the agent is currently working on.

    Free-form text, set by the agent itself via ``set_focus`` (MCP) or
    ``spanreed focus`` (CLI). Surfaces in ``list_agents`` so peers can see at a
    glance what each agent is up to. Preserved across re-registration (session
    restarts don't wipe the focus you set last time).
    """

    status: Status | None = None
    """Optional self-reported status (see :data:`Status`). Set via ``set_status``
    (MCP) or ``spanreed status`` (CLI); surfaces in ``list_agents`` so peers can
    see who needs a human, without any notification (pull, not push).

    Unlike ``focus``, this is **reset to ``None`` on re-registration** — a fresh
    session isn't ``blocked`` just because the last one was, and a stale status
    would mislead the very fleet view this exists to provide. ``None`` means
    "not reported" (status tracking off, or not yet set this session).
    """

    sleeper: SleeperState | None = None
    """Set only on a sleeper's row: its state, taken from the sleeper record.

    ``None`` on every other row. For a local sleeper the record, not this field
    or ``pid``, decides presence: an asleep sleeper has no process. The field
    exists so a ``conjoin`` peer, which cannot read the record, can show the
    state. An older binary ignores it.
    """

    agy: AgyRow | None = None
    """Set only on an Antigravity session's row (``spanreed agy``): its wake state
    and a note. Written by the session's waker; :meth:`StateStore.list_agents`
    overlays ``waker_dead`` on read when the waker is gone or the session record
    is missing. Only ``on`` and ``on_untested`` are live (:data:`AGY_LIVE_WAKES`).
    """


class ActivityRecord(BaseModel):
    """One entry in the activity log — a focus or status transition.

    An append-only timeline of agent presence changes, written only when
    activity logging is enabled (off by default). Intended to be dumped (e.g.
    piped into an LLM) for a digest of what the fleet has been doing; spanreed
    emits the log, the summarization is the caller's to run.
    """

    ts: datetime
    """When the transition happened (UTC)."""

    agent_id: str
    """Agent that changed — its stable routing id."""

    name: str
    """Display name at the time of the change, so a digest can read
    "kodemirror did X" rather than a hex id."""

    kind: Literal["focus", "status"]
    """Which field changed."""

    value: str | None
    """The new value: focus text, or a :data:`Status`. ``None`` when focus was
    cleared."""


class Message(BaseModel):
    """A message on the bus."""

    msg_id: str
    """Unique id for this message. Used as the in-reply-to target."""

    from_agent: str
    """Agent id of the sender. JSON key: ``from_agent`` (no aliasing)."""

    to_agent: str
    """Agent id of the recipient. JSON key: ``to_agent`` (no aliasing)."""

    body: str
    """Free-form message body. Treated as untrusted data by the recipient."""

    ts: datetime
    """When the message was posted."""

    in_reply_to: str | None = None
    """If set, the msg_id this message is responding to."""


class PeerLink(BaseModel):
    """One cross-host bridge, as seen from *this* host.

    Written by the bridge process to ``peers/<host>.json`` so that the state of
    a `spanreed conjoin` is visible to every other process on the bus — the
    CLI, the MCP server, and the recipient resolver. Without this record the
    only observable effect of a bridge is the mirrored ``@host`` registry
    entries it creates, which makes "the peer has no agents", "the peer never
    sent a registry", and "there is no bridge at all" indistinguishable. Those
    are three different faults with three different remedies (issue #55).

    The record is **kept after teardown**, with ``detached_at`` set, because "a
    bridge was here and died" is a diagnosis and deleting the file erases it.
    """

    host: str
    """The peer's self-declared host label — the ``@host`` suffix of every id it owns."""

    role: Literal["connect", "serve"]
    """Which end of the pipe this process is: ``connect`` dialled out
    (``spanreed conjoin <host>``), ``serve`` was dialled (``conjoin --serve``)."""

    bridge_pid: int
    """PID of the bridge process that owns this link. Its liveness *is* the
    link's liveness, exactly as for the mirrored registry entries."""

    bridge_pid_start: int | None = None
    """Start-time of ``bridge_pid``, same PID-reuse guard as ``Agent.pid_start``."""

    attached_at: datetime
    """When the peer's ``hello`` was accepted and routing began."""

    last_frame_at: datetime | None = None
    """When any frame (including the peer's keepalive pings) last arrived.
    Proves the pipe is carrying traffic even when no registry ever syncs."""

    last_registry_at: datetime | None = None
    """When a ``registry`` frame from the peer was last applied. ``None`` means
    **never** — the single most important field on this record, because that is
    the state in which the peer's agents are unaddressable while everything
    else looks healthy."""

    last_registry_agents: int | None = None
    """How many agents the peer advertised in its last ``registry`` frame.
    ``0`` is a real and distinct diagnosis from ``None``: the peer answered and
    said it has nothing live."""

    peer_registry_rows: int | None = None
    """How many bare local rows the peer's own registry held when it built that
    frame. ``None`` from a peer too old to report it."""

    peer_stale_rows: int | None = None
    """How many of ``peer_registry_rows`` the peer judged stale (and so withheld).
    ``peer_registry_rows > 0`` with ``last_registry_agents == 0`` says the peer's
    agents exist but are failing *its* liveness check — a fault on the peer, not
    in the bridge."""

    registry_syncs: int = 0
    """Count of ``registry`` frames applied over this link's lifetime."""

    registry_requests_sent: int = 0
    """Count of ``registry-request`` frames we have sent asking the peer to
    advertise. A large number with ``last_registry_at is None`` means the peer
    is hearing us and not answering (or is too old to know the frame)."""

    detached_at: datetime | None = None
    """When the bridge tore this link down cleanly. ``None`` on a link that is
    still up — *or* on one whose bridge was killed without running teardown, so
    do not read ``None`` as "attached": check ``bridge_pid`` liveness."""

    stopping_at: datetime | None = None
    """When this record's ``conjoin`` began a clean exit (issue #34). Written
    *before* the process clears its mirrored rows, so the bridge reads as
    stopped for the whole exit, not as reconnecting during the last tens of
    milliseconds its pid is still alive. Never cleared by the process that set
    it: the next ``conjoin`` writes a fresh record under its own pid. ``None``
    on every record from a ``spanreed`` older than this field, which then
    falls back to pid liveness alone."""

    note: str | None = None
    """Free-form diagnosis attached by the bridge: a frame that could not be
    parsed, a registry frame that arrived before the handshake, the reason for
    a teardown. Verbose on purpose — this is the line a human pastes."""

    bridge_features: list[str] | None = None
    """What **this** host's bridge process can carry (#86), e.g.
    ``["sleeper-ops"]``. ``None`` on a record written by a ``spanreed`` older
    than the field: a ``conjoin`` that will never read the request spool."""

    peer_features: list[str] | None = None
    """What the peer listed in its ``hello`` (#86). ``None`` when its ``hello``
    had no ``features`` field: a peer too old to say, which is not the same
    claim as an empty list."""
