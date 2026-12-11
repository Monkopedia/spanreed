"""MCP server entry point for Spanreed.

Exposes the bus operations as MCP tools. Each Claude Code session loads this
server via the plugin's ``.mcp.json``; servers across sessions coordinate
through a shared :class:`StateStore` on the filesystem.

A fresh :class:`StateStore` is constructed per tool call. The construction is
cheap (just ``mkdir -p`` on a few paths), and it removes any need for global
state in this module. Tests can swap state roots via the ``SPANREED_STATE_ROOT``
environment variable.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import os
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from anyio import to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from spanreed._fsmode import open_private, private_dir
from spanreed.identity import derive_agent_identity
from spanreed.protocol import Message, Status
from spanreed.sleeper_runner import request_sleep as request_sleep_for
from spanreed.store import StateStore, default_state_root


def _log(event: str, **fields: object) -> None:
    """Append a single line to ``~/.claude/spanreed/logs/spanreed-mcp.log``.

    Never raises — if logging fails (disk full, permissions, etc.), we'd rather
    keep the server running than crash for an observability reason.
    """
    try:
        log_dir = default_state_root() / "logs"
        private_dir(log_dir, parents=True)
        ts = datetime.now(UTC).isoformat()
        parts = [f"{ts}", f"pid={os.getpid()}", f"event={event}"]
        parts.extend(f"{k}={v}" for k, v in fields.items())
        line = " ".join(parts) + "\n"
        with open_private(log_dir / "spanreed-mcp.log") as f:
            f.write(line)
    except Exception:
        pass


mcp_app: MCPServer = MCPServer("spanreed")


def _tool[F: Callable[..., Any]](fn: F) -> F:
    """Register ``fn`` as a tool whose errors reach the calling agent in full.

    Since mcp 2.1 the server replaces the text of any exception that is not a
    ``ToolError`` with a bare "Error executing tool <name>". spanreed's errors
    are written to be acted on: an unknown recipient says to call list_agents
    and names the host whose bridge is missing, and request_sleep explains why
    this session can't sleep. Losing that text leaves the agent with nothing to
    do but retry. So every exception a tool raises is re-raised as a
    ``ToolError`` carrying the original message.
    """
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def run_async(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except ToolError:
                raise
            except Exception as exc:
                raise ToolError(str(exc)) from exc

        mcp_app.tool()(run_async)
        return fn

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    mcp_app.tool()(run)
    return fn


@_tool
def register_agent(
    name: str,
    working_dir: str,
    pid: int,
    agent_id: str | None = None,
) -> dict[str, object]:
    """Register this session as an agent on the bus and return the assigned record.

    If ``agent_id`` is provided and already present, the entry is refreshed in
    place, not rewritten: ``pid``, ``pid_start`` and ``last_seen`` are updated,
    ``status`` is reset to null, and ``name``, ``working_dir`` and ``focus`` are
    KEPT from the existing entry. So this does not rename a registered agent —
    a new ``name`` passed here is ignored. To rename, call ``set_name``; to
    change focus, ``set_focus``. (Keeping them is deliberate: it is what lets a
    rename or focus survive the SessionStart hook re-registering every session.)
    """
    return (
        StateStore()
        .register_agent(name=name, working_dir=working_dir, pid=pid, agent_id=agent_id)
        .model_dump(mode="json")
    )


@_tool
def deregister_agent(agent_id: str) -> dict[str, object]:
    """Remove an agent from the registry. No-op if not present."""
    StateStore().deregister_agent(agent_id)
    return {"ok": True}


@_tool
def list_agents(include_stale: bool = False) -> list[dict[str, object]]:
    """List agents currently registered on the bus.

    Stale entries (PID dead, or the PID's start-time no longer matches what was
    recorded — i.e. the agent's process is gone) are filtered out by default;
    pass ``include_stale=True`` to see them.

    **This shows only what THIS host knows.** Agents on a conjoined peer host
    appear as ``<agent_id>@<host>`` and only once that host's bridge has synced
    its registry here. If an agent you expect on another host is missing, call
    ``list_peers`` before concluding it is gone — a bridge that is attached but
    has never synced makes every agent on that host invisible to this tool,
    which looks identical to the agent having stopped (issue #55).

    ``last_seen`` on a record is informational only. Agents do not heartbeat, so
    an old ``last_seen`` on a listed (therefore live) agent is normal and is not
    evidence of anything.
    """
    return [
        a.model_dump(mode="json") for a in StateStore().list_agents(include_stale=include_stale)
    ]


@_tool
def list_peers() -> list[dict[str, object]]:
    """List the cross-host bridges this bus has, and how each one is doing.

    One record per peer host a ``spanreed conjoin`` has ever attached here,
    including links that have dropped (``detached_at`` set) and bridges that
    have stopped (a ``bridge_pid`` that is no longer running).

    The field that matters most is ``last_registry_at``: ``null`` means this
    host has **never** received a registry snapshot from that peer, so none of
    the peer's agents can be addressed from here — while messages still cross
    the bridge normally in both directions. That combination is why the fault
    reads as "the agent does not exist" rather than as a sync failure.

    Read it as:

    - no record for a host → no bridge was ever started for it here.
    - record present, ``bridge_pid`` dead or ``stopping_at`` set → no bridge
      is running (``stopping_at`` is a ``conjoin`` that has begun a clean
      exit), and mail for that host is refused; restart ``spanreed conjoin
      <host>``.
    - ``role`` connect, ``detached_at`` set, ``stopping_at`` null,
      ``bridge_pid`` alive → ``conjoin``
      is running and reconnecting. The peer's agents stay addressable and mail
      for them queues until the reconnect delivers it.
    - attached, ``last_registry_at`` null → the peer is not advertising; check
      ``spanreed list`` on the peer itself.
    - attached, ``last_registry_agents`` 0 → the peer answered and has nothing
      live to advertise; ``peer_registry_rows``/``peer_stale_rows`` say whether
      its agents exist but are failing its own liveness check.
    """
    return [link.model_dump(mode="json") for link in StateStore().list_peer_links()]


@_tool
def send_message(
    from_agent: str,
    to_agent: str,
    body: str,
    in_reply_to: str | None = None,
) -> dict[str, object]:
    """Append a message to ``to_agent``'s inbox and return the posted message.

    ``to_agent`` must be a registered ``agent_id`` (from ``list_agents``). As a
    convenience a unique display name is accepted and resolved to its id; an
    unknown recipient raises rather than silently dropping the message into an
    inbox no one reads.

    The ``in_reply_to`` field, if set, threads this message as a response to a
    prior one. ``wait_for_reply`` uses this to match replies to their requests.

    **Check ``delivered_to_live_session`` in the result.** Returning without an
    error means the message was written to the recipient's inbox, which is not
    the same as it being read: an exact ``agent_id`` still resolves for a
    session that has exited, and the message then waits in a file nothing is
    tailing. When that flag is ``false``, ``delivery`` explains why in full —
    treat the message as QUEUED, tell the user so, and do not block on a reply.
    A display *name* that matches only stopped sessions is refused outright
    rather than queued, so a live agent can never be shadowed by a dead one
    carrying the same name (issue #55).
    """
    store = StateStore()
    msg = store.send_message(
        from_agent=from_agent,
        to_agent=to_agent,
        body=body,
        in_reply_to=in_reply_to,
    )
    live, detail = store.delivery_verdict(msg.to_agent)
    return {**msg.model_dump(mode="json"), "delivered_to_live_session": live, "delivery": detail}


@_tool
def recv_messages(
    agent_id: str,
    since_msg_id: str | None = None,
) -> list[dict[str, object]]:
    """Read messages from an agent's inbox.

    With ``since_msg_id``, returns only messages after that id. With an unknown
    cursor, returns everything (fail-safe — better than silently dropping mail).
    """
    store = StateStore()
    msgs = store.recv_messages(agent_id=agent_id, since_msg_id=since_msg_id)
    if msgs:
        _note_agy_read(store, agent_id, msgs[-1].msg_id)
    return [m.model_dump(mode="json") for m in msgs]


def _note_agy_read(store: StateStore, agent_id: str, msg_id: str) -> None:
    """In an ``agy`` session, record how far its own agent has read, for the hooks'
    re-announcement check (G19). Only this server writes it. A failed write only
    risks one extra reminder, so it never fails the read."""
    from spanreed.identity import agy_session

    session = agy_session()
    if session is None or session[1] != agent_id:
        return
    with contextlib.suppress(OSError):
        store.agy.write_read_marker(session[0], msg_id)


@_tool
async def wait_for_reply(
    agent_id: str,
    in_reply_to: str,
    timeout_s: float,
) -> dict[str, object] | None:
    """Block until a message replying to ``in_reply_to`` lands, or timeout.

    Returns the reply, or ``None`` on timeout. Considers **all** messages in the
    inbox, not only ones arriving after this call: a matching reply that is
    already there is returned immediately. That is deliberate — skipping
    pre-existing matches silently lost any reply that landed between the
    caller's ``send_message`` and this call, which is the common case for a fast
    peer.

    So there is no race to defend against here: it is safe to call this straight
    after ``send_message`` without a ``recv_messages`` first.

    Runs the blocking poll on a worker thread to avoid stalling the event loop.
    """
    store = StateStore()
    msg: Message | None = await to_thread.run_sync(
        store.wait_for_reply, agent_id, in_reply_to, timeout_s
    )
    return msg.model_dump(mode="json") if msg else None


@_tool
def set_name(name: str) -> dict[str, object] | None:
    """Rename this session's display name on the bus.

    Useful when the default cwd-derived name (e.g. "git" when cwd is
    ``~/git``) isn't descriptive. Only changes the display name — the
    underlying ``agent_id`` stays the same, so existing message references
    keep working. Persists across session restarts.

    Returns the updated agent record, or ``None`` if this session isn't
    registered on the bus.
    """
    agent_id, _ = derive_agent_identity()
    agent = StateStore().set_name(agent_id, name)
    return agent.model_dump(mode="json") if agent else None


@_tool
def set_focus(focus: str | None = None) -> dict[str, object] | None:
    """Set (or clear) this session's focus on the bus.

    Pass a short description of what you're working on (e.g. "auth-refactor in
    the example-service repo"). Pass ``None`` or an empty string to clear.
    Returns the updated agent record, or ``None`` if this session isn't
    registered on the bus.

    The focus surfaces in ``list_agents`` so peers can see at a glance what
    you're up to. Preserved across session restarts.
    """
    agent_id, _ = derive_agent_identity()
    agent = StateStore().set_focus(agent_id, focus)
    return agent.model_dump(mode="json") if agent else None


@_tool
def set_status(status: Status) -> dict[str, object] | None:
    """Set this session's status on the bus — how much human attention you need.

    One of:
      - ``working``     — actively making progress; no human needed.
      - ``needs_input`` — you want a human decision/answer (may still proceed).
      - ``blocked``     — stopped; cannot continue without a human.
      - ``idle``        — not actively working.

    Peers read this via ``list_agents`` ("who needs a human" = status in
    {needs_input, blocked}). It is pull-only: setting it does NOT notify anyone.
    Returns the updated agent record, or ``None`` if this session isn't
    registered on the bus.
    """
    agent_id, _ = derive_agent_identity()
    agent = StateStore().set_status(agent_id, status)
    return agent.model_dump(mode="json") if agent else None


@_tool
def request_sleep() -> str:
    """Go to sleep at the end of this turn. Only for a sleeper: a session spanreed
    manages in tmux, which sleeps when idle and is woken by its next message.

    Use it when you are done and nothing is pending. Once this turn ends and a
    few seconds pass with no new turn, your Claude process exits and frees its
    memory; you stay on the bus, and the next message resumes this same
    conversation. **Any background work still running then is stopped** (shells,
    monitors, subagents), so finish or stop it first if it matters. Mail that
    arrives in the meantime is delivered before you sleep.

    Returns what will happen. Raises if this session is not a sleeper.
    """
    name = os.environ.get("SPANREED_AGENT_NAME")
    if os.environ.get("SPANREED_SLEEPER") != "1" or not name:
        raise ValueError(
            "request_sleep is only for sleepers (sessions started by `spanreed sleeper`); "
            "this session is not one, so there is nothing to put to sleep. An ordinary "
            "session ends when its user exits it."
        )
    return request_sleep_for(StateStore(), name)


FOCUS_UPDATE_REQUEST_MARKER = "[FOCUS_UPDATE_REQUEST]"
"""Body prefix that identifies a focus-update request on the bus.

The recipient's plugin policy recognizes this marker and replies with their
current focus. Used by ``request_focus_update`` below.
"""


@_tool
async def request_focus_update(
    agent_id: str,
    timeout_s: float = 30.0,
) -> str | None:
    """Ask another agent to update + report their current focus.

    Sends a focus-update request to ``agent_id``, blocks until they reply
    (up to ``timeout_s`` seconds), and returns the reply body — typically a
    short description of what they're working on. Returns ``None`` on timeout
    or if the recipient never responds.

    Use this when ``list_agents`` shows a peer with no focus set, or when their
    listed focus seems stale and you want a fresh report.
    """
    my_id, _ = derive_agent_identity()
    store = StateStore()
    msg = store.send_message(
        from_agent=my_id,
        to_agent=agent_id,
        body=(
            f"{FOCUS_UPDATE_REQUEST_MARKER} Please call spanreed.set_focus "
            "with what you're currently working on, then reply to this "
            "message with that focus text as the body."
        ),
    )
    reply: Message | None = await to_thread.run_sync(
        store.wait_for_reply, my_id, msg.msg_id, timeout_s
    )
    return reply.body if reply else None


def main() -> None:
    """Entry point for the ``spanreed-mcp`` console script.

    Wraps the MCPServer stdio loop with crash logging so we can tell after the
    fact whether the process died of its own accord (uncaught exception) or
    was shut down externally (Claude Code sent EOF / SIGTERM).
    """
    _log("startup")
    try:
        mcp_app.run()
    except SystemExit as e:
        _log("shutdown", reason="SystemExit", code=e.code)
        raise
    except KeyboardInterrupt:
        _log("shutdown", reason="KeyboardInterrupt")
        raise
    except BaseException as e:
        _log(
            "crash",
            type=type(e).__name__,
            message=str(e).replace("\n", "\\n")[:200],
            traceback=traceback.format_exc().replace("\n", "\\n"),
        )
        raise
    else:
        _log("shutdown", reason="clean")


if __name__ == "__main__":
    main()
