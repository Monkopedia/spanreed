"""The requester's ``spanreed sleeper ... --host PEER`` commands (#86, stage 3).

The CLI never touches the pipe. It checks that a bridge to ``PEER`` can carry
the request (spool step 1), writes ``sleeper-ops/out/<peer>/<request_id>.json``,
and waits for ``<request_id>.reply.json``, which the bridge writes when the
target answers (:mod:`spanreed.sleeper_spool`). At the request's deadline it
abandons the file itself, and the rename that wins says whether anything was
sent (step 6). The design is ``docs/architecture.md``, "Managing a peer's
sleepers over `conjoin`"; the file and frame fields are in ``docs/protocol.md``.

Every argument is sent as typed: nothing here expands ``~``, resolves ``--cwd``,
parses ``--idle-timeout`` or checks ``claude_args``. The target checks all of
it again, so nothing checked here is relied on.
"""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import shlex
import socket
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from spanreed._fsmode import private_dir, write_private_text
from spanreed.bridge import SLEEPER_OPS, is_valid_host
from spanreed.identity import anchored_agent_id
from spanreed.sleeper_remote import MAX_LIFETIME_S
from spanreed.store import StateStore, format_age, peer_link_state

DEFAULT_TIMEOUT_S = 30.0
RETIRE_TIMEOUT_S = 90.0
"""``retire`` may wait up to ``RETIRE_WAIT_S`` (60 s) on the target for an awake
sleeper to finish its turn, so its default covers that wait."""

POLL_S = 0.05

EXIT_OK, EXIT_FAILED, EXIT_NOT_RUN, EXIT_UNKNOWN, EXIT_REFUSED = 0, 1, 2, 3, 4

OUTCOME_EXIT = {
    "ok": EXIT_OK,
    "failed": EXIT_FAILED,
    "interrupted": EXIT_FAILED,
    "invalid": EXIT_NOT_RUN,
    "expired": EXIT_NOT_RUN,
    "refused": EXIT_REFUSED,
}
"""The requester's exit code for each outcome (``docs/protocol.md``)."""

Print = Callable[[str], None]


def _out(line: str) -> None:
    print(line)


def _err(line: str) -> None:
    print(line, file=sys.stderr)


@dataclass(frozen=True)
class Request:
    """One remote operation, as the person typed it."""

    peer: str
    op: str
    args: dict[str, Any]
    timeout: float | None
    """``--timeout`` as given, or ``None`` for the op's default."""

    @property
    def label(self) -> str:
        """How the command names itself in its own messages."""
        name = self.args.get("name")
        return f"spanreed sleeper {self.op} --host {self.peer}" + (f" {name}" if name else "")


@dataclass(frozen=True)
class Answer:
    """What a request came to: the reply frame, or why there is none."""

    code: int
    reply: dict[str, Any] | None = None


class _Refuse(Exception):
    """Nothing was written: say why, exit 2."""


def requested_by() -> str:
    """``"<user> on <host>"``, plus the agent id only when it is anchored.

    Anchored means ``SPANREED_AGENT_NAME`` or a registry row matching
    ``$CLAUDE_PID`` (owner, 2026-12-10, #86): a person at a terminal would
    otherwise be named by an id derived from wherever they stood.
    """
    who = f"{getpass.getuser()} on {socket.gethostname()}"
    agent_id = anchored_agent_id()
    return f"{who} ({agent_id})" if agent_id else who


def _check(request: Request, store: StateStore) -> tuple[float, str]:
    """Spool step 1, and the arguments checked here. Returns the timeout and ``requested_by``."""
    peer = request.peer
    if not is_valid_host(peer):
        raise _Refuse(
            f"--host {peer!r} is not a host label (letters, digits and . - _ inside, "
            f"alphanumeric at both ends). It is the @host suffix of the peer's agents, as "
            f"`spanreed list` shows under peers."
        )
    if peer == socket.gethostname():
        raise _Refuse("that is this machine; drop `--host`.")
    timeout = request.timeout
    if timeout is None:
        timeout = RETIRE_TIMEOUT_S if request.op == "retire" else DEFAULT_TIMEOUT_S
    if not timeout > 0 or timeout > MAX_LIFETIME_S:  # `not >` also catches NaN
        raise _Refuse(
            f"--timeout must be more than 0 and at most {MAX_LIFETIME_S} seconds; it is also "
            f"how long the request lives."
        )
    cwd = request.args.get("cwd")
    if isinstance(cwd, str) and not (cwd.startswith("/") or cwd.startswith("~")):
        raise _Refuse(
            f"--cwd {cwd!r} must be absolute or start with ~ (the home on {peer}) in a remote "
            f"create: a relative path has nothing to be relative to there."
        )

    link = store.read_peer_link(peer)
    if link is None:
        raise _Refuse(f"no bridge to {peer} has ever attached here: run `spanreed conjoin {peer}`.")
    state = peer_link_state(link)
    if state == "reconnecting":
        dropped = format_age(link.detached_at)
        raise _Refuse(
            f"the bridge to {peer} is reconnecting (link dropped {dropped}). Remote sleeper "
            f"management needs an attached link and does not queue; try again once "
            f"`spanreed list` shows {peer} ATTACHED."
        )
    if state == "stopped":
        raise _Refuse(
            f"the bridge to {peer} is stopped: no `conjoin` for {peer} is running. Run "
            f"`spanreed conjoin {peer}` (or start it from {peer})."
        )
    if SLEEPER_OPS not in (link.bridge_features or []):
        raise _Refuse(
            f"this host's bridge to {peer} does not support remote sleeper management (it "
            f"was started by an older spanreed). Restart `conjoin` for {peer}."
        )
    if SLEEPER_OPS not in (link.peer_features or []):
        raise _Refuse(
            f"{peer}'s bridge does not support remote sleeper management (its spanreed "
            f"predates it). Upgrade spanreed on {peer} and restart its end of `conjoin`."
        )
    try:
        who = requested_by()
    except ValueError as exc:  # SPANREED_AGENT_NAME that makes no legal agent id
        raise _Refuse(f"SPANREED_AGENT_NAME does not name a legal agent: {exc}.") from None
    return timeout, who


def _stamp(at: datetime) -> str:
    return at.isoformat()


def _spool_dir(store: StateStore, peer: str) -> Path:
    return store.root / "sleeper-ops" / "out" / peer


def _write(store: StateStore, request: Request, timeout: float, who: str) -> tuple[str, datetime]:
    """Spool step 2: mint the id, stamp the deadline, write ``<id>.json``."""
    request_id = uuid.uuid4().hex
    created_at = datetime.now(UTC)
    expires_at = created_at + timedelta(seconds=timeout)
    spool = _spool_dir(store, request.peer)
    private_dir(spool, parents=True)
    body = {
        "request_id": request_id,
        "created_at": _stamp(created_at),
        "expires_at": _stamp(expires_at),
        "op": request.op,
        "args": request.args,
        "requested_by": who,
    }
    tmp = spool / f"{request_id}.{os.getpid()}.tmp"
    write_private_text(tmp, json.dumps(body))
    tmp.replace(spool / f"{request_id}.json")
    return request_id, expires_at


def _read_reply(path: Path) -> dict[str, Any] | str | None:
    """The reply, ``None`` if there is none yet, or ``"garbled"`` if it is not an object."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return "garbled"
    return value if isinstance(value, dict) else "garbled"  # pyright: ignore[reportUnknownVariableType]


def _take_reply(spool: Path, request_id: str, leftover: str) -> Answer | None:
    """Read the reply if there is one, and delete it and the request file."""
    reply_path = spool / f"{request_id}.reply.json"
    reply = _read_reply(reply_path)
    if reply is None:
        return None
    for path in (reply_path, spool / f"{request_id}{leftover}"):
        with contextlib.suppress(OSError):
            path.unlink()
    return Answer(EXIT_UNKNOWN, reply if isinstance(reply, dict) else {})


def _wait(store: StateStore, request: Request, request_id: str, expires_at: datetime) -> Answer:
    """Spool steps 5 and 6: poll for the reply until the deadline, then abandon."""
    spool = _spool_dir(store, request.peer)
    while datetime.now(UTC) < expires_at:
        answer = _take_reply(spool, request_id, ".sent")
        if answer is not None:
            return answer
        time.sleep(POLL_S)
    answer = _take_reply(spool, request_id, ".sent")
    if answer is not None:
        return answer

    def abandon(suffix: str) -> bool:
        try:
            os.rename(spool / f"{request_id}{suffix}", spool / f"{request_id}.abandoned")
        except FileNotFoundError:
            return False
        return True

    peer = request.peer
    if abandon(".json"):
        _err(
            f"{request.label}: not sent: the bridge to {peer} did not pick the request up "
            f"before its deadline, so nothing was run. `spanreed list` shows the link's state."
        )
        return Answer(EXIT_NOT_RUN)
    if abandon(".sent"):
        answer = _take_reply(spool, request_id, ".abandoned")
        if answer is not None:
            return answer
    _err(
        f"{request.label}: sent, outcome unknown: no answer from {peer} before the deadline "
        f"({_stamp(expires_at)}). It may or may not have run. Check with `spanreed sleeper "
        f"list --host {peer}`, or the audit log on {peer} (logs/sleeper-ops.jsonl under its "
        f"state root, usually ~/.claude/spanreed), request {request_id}."
    )
    return Answer(EXIT_UNKNOWN)


def send(request: Request, store: StateStore | None = None) -> Answer:
    """Check, write and wait. On anything but a reply, the message is printed here."""
    store = store or StateStore()
    try:
        timeout, who = _check(request, store)
    except _Refuse as exc:
        _err(f"{request.label}: {exc} Nothing was sent.")
        return Answer(EXIT_NOT_RUN)
    request_id, expires_at = _write(store, request, timeout, who)
    try:
        return _wait(store, request, request_id, expires_at)
    except KeyboardInterrupt:
        _err(
            f"{request.label}: request {request_id} left in the spool; it expires at "
            f"{_stamp(expires_at)}. If it was sent, its outcome is unknown: check with "
            f"`spanreed sleeper list --host {request.peer}`."
        )
        return Answer(EXIT_UNKNOWN)


# ------------------------------------------------------------------ the reply


def _prefixed(peer: str, text: object, out: Print) -> None:
    if isinstance(text, str):
        for line in text.splitlines():
            out(f"[{peer}] {line}")


def _readable(reply: dict[str, Any]) -> str | None:
    """Why ``reply`` can't be read as a result, or ``None`` if it can."""
    outcome = reply.get("outcome")
    if outcome not in OUTCOME_EXIT:
        return f"an outcome this spanreed does not know ({str(outcome)[:80]!r})"
    for field in ("stdout", "stderr"):
        if not isinstance(reply.get(field), str):
            return f"no readable {field}"
    exit_code = reply.get("exit")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return "no readable exit code"
    return None


def _unreadable(request: Request, reply: dict[str, Any], why: str, *, as_json: bool = False) -> int:
    """Print what text the reply has, and why it can't be read. Never 0 (owner, 2026-12-10).

    Under ``--json`` nothing goes to stdout, which carries only the records of
    an ``ok`` answer (owner, 2026-12-10).
    """
    _prefixed(request.peer, reply.get("stdout"), _err if as_json else _out)
    _prefixed(request.peer, reply.get("stderr"), _err)
    exit_code = reply.get("exit")
    known = isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
    _err(
        f"{request.label}: the answer from {request.peer} had {why}, so this spanreed "
        f"cannot tell how it went"
        + (
            f"; it says exit {exit_code}."
            if known
            else f". Whether it ran is not known: check with `spanreed sleeper list --host "
            f"{request.peer}`."
        )
    )
    return EXIT_FAILED if known else EXIT_UNKNOWN


def _records(reply: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The reply's ``records``, if it is a list of objects."""
    records: object = reply.get("records")
    if not isinstance(records, list):
        return None
    rows: list[dict[str, Any]] = []
    for row in records:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(row, dict):
            return None
        rows.append(row)  # pyright: ignore[reportUnknownArgumentType]
    return rows


def report(request: Request, answer: Answer, *, as_json: bool = False) -> int:
    """Print a reply the way the design says, and return the exit code."""
    reply = answer.reply
    if reply is None:
        return answer.code
    why = _readable(reply)
    if (
        why is None
        and as_json
        and reply["outcome"] == "ok"
        and not isinstance(reply.get("records"), list)
    ):
        why = "no readable records"
    if why is not None:
        return _unreadable(request, reply, why, as_json=as_json)
    code = OUTCOME_EXIT[reply["outcome"]]
    if as_json:
        if code == EXIT_OK:
            json.dump(reply["records"], sys.stdout, indent=2)
            print()
        else:
            _prefixed(request.peer, reply["stdout"], _err)
        _prefixed(request.peer, reply["stderr"], _err)  # on `ok` too: never dropped
        return code
    _prefixed(request.peer, reply["stdout"], _out)
    _prefixed(request.peer, reply["stderr"], _err)
    return code


def run(request: Request, *, as_json: bool = False) -> int:
    """``create``, ``list``, ``wake``, ``sleep`` or ``retire`` with ``--host``."""
    return report(request, send(request), as_json=as_json)


def attach(peer: str, name: str) -> int:
    """``attach --host``: ask for a ``list`` and print the command to run instead.

    ``attach`` is an interactive tmux client and the bridge carries frames, not
    a terminal (R7). Always non-zero: nothing was attached.
    """
    request = Request(peer=peer, op="list", args={}, timeout=None)
    label = f"spanreed sleeper attach --host {peer} {name}"
    answer = send(request)
    reply = answer.reply
    if reply is None:
        return answer.code
    if _readable(reply) is not None or reply["outcome"] != "ok":
        return report(request, answer)  # not `ok`: exit as `list` would, with its text
    records = _records(reply)
    if records is None:
        return _unreadable(request, reply, "no readable records")
    found = [r for r in records if r.get("name") == name]
    if not found:
        _prefixed(peer, reply["stdout"], _err)
        _err(f"{label}: there is no sleeper named {name!r} on {peer}.")
        return EXIT_FAILED
    session = found[0].get("tmux_session")
    state = found[0].get("state")
    if state == "asleep" or not isinstance(session, str) or not session:
        _out(
            f"[{peer}] sleeper {name} is asleep, so there is no session to attach to. "
            f"`spanreed sleeper wake --host {peer} {name}` wakes it."
        )
        return EXIT_NOT_RUN
    _out(
        f"[{peer}] sleeper {name} is {state} in tmux session {session}. "
        f"Attach from a shell on {peer}:"
    )
    _out(f"  ssh -t {shlex.quote(peer)} tmux attach -t {shlex.quote(session)}")
    _out(f"(that needs an ssh path to {peer}; if there is none, attach at {peer} itself)")
    return EXIT_NOT_RUN
