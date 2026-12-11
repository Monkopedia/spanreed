"""``spanreed agy``: run an interactive Antigravity CLI session on the bus (#140).

The steps, in order, are ``docs/architecture.md``, "The launcher: ``spanreed
agy``". The launcher registers the row itself, because ``agy``'s SessionStart
hook fires only at the first prompt and never for a resumed conversation. It
then ``exec``s ``agy``, so the pid it registered is ``agy``'s.
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn, TextIO

from spanreed import agy_platform
from spanreed.agy_record import AgyRecord, last_msg_id
from spanreed.protocol import AgyRow, validate_agent_id
from spanreed.store import AgentIdHeld, StateStore

AGY_TESTED_VERSIONS = frozenset({"1.5.28"})
"""``agy`` versions this spanreed was tested against (architecture.md, "Version
policy"). Another version is warned about on every launch, never refused."""

VERSION_TIMEOUT_S = 10.0

TOKEN_ENV = "ANTIGRAVITY_SERVER_CSRF_TOKEN"
SESSION_ENV = "SPANREED_AGY_SESSION"
STAT_ENV = "SPANREED_AGY_STAT"


class LaunchRefused(RuntimeError):
    """The launcher refused, with the sentence a person should read. Exit 1."""


@dataclass(frozen=True)
class VersionCheck:
    version: str | None
    tested: bool
    warning: str | None


def check_version(
    agy_path: str, *, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
) -> VersionCheck:
    """Run ``agy --version`` and compare it with :data:`AGY_TESTED_VERSIONS`."""
    tested_list = ", ".join(sorted(AGY_TESTED_VERSIONS))
    risk = (
        "spanreed drives agy through undocumented internals (the CSRF token variable, "
        "the wake call and the conversation status read), and an untested version may "
        "have changed any of them. The launch goes on; the waker's probe checks them and "
        "the bus shows the result as the session's wake state."
    )
    try:
        done = run(
            [agy_path, "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT_S,
            check=False,
        )
        version = done.stdout.strip().splitlines()[0].strip() if done.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        version = None
    if version is None:
        return VersionCheck(
            None,
            False,
            f"spanreed agy: WARNING: `{agy_path} --version` gave no version, so it cannot "
            f"be checked against the tested list ({tested_list}). {risk}",
        )
    if version in AGY_TESTED_VERSIONS:
        return VersionCheck(version, True, None)
    return VersionCheck(
        version,
        False,
        f"spanreed agy: WARNING: agy {version} is not a version spanreed was tested "
        f"against (tested: {tested_list}). {risk}",
    )


def default_name(cwd: Path) -> str:
    """``agy-<basename of cwd>``: never the cwd hash a Claude session there would take (G8)."""
    return f"agy-{cwd.name or 'root'}"


def _live_holder_refusal(store: StateStore, agent_id: str, own_pid: int) -> str | None:
    """Why ``agent_id`` cannot be taken now, or ``None``. Stale holders do not block."""
    sleeper = store.sleeper_for(agent_id)
    if sleeper is not None:
        return (
            f"{agent_id} belongs to sleeper {sleeper.name!r}. Pick another --name; a "
            f"sleeper holds its id even while asleep."
        )
    for row in store.list_agents(include_stale=True):
        if row.agent_id == agent_id and row.pid != own_pid and store.is_present(row):
            return (
                f"{agent_id} is held by a live session, pid {row.pid} ({row.name}). Two "
                f"agents sharing one inbox would each see half the mail. Stop that session "
                f"or pass another --name."
            )
    return None


@dataclass
class Prepared:
    """What :func:`prepare` set up: the ``exec`` arguments and the session's record."""

    argv: list[str]
    env: dict[str, str]
    record: AgyRecord
    warning: str | None


def prepare(
    store: StateStore,
    *,
    name: str | None,
    agy_args: Sequence[str],
    cwd: Path,
    environ: Mapping[str, str],
    pid: int | None = None,
    which: Callable[[str], str | None] | None = None,
    version_check: Callable[[str], VersionCheck] | None = None,
) -> Prepared:
    """Steps 1 to 6 of the launcher: everything before the waker and the ``exec``.

    Raises :class:`LaunchRefused` with the reason. On a refusal after the record
    was written, the record and token are deleted again.
    """
    pid = os.getpid() if pid is None else pid
    agy_path = (which or shutil.which)("agy")
    if agy_path is None:
        raise LaunchRefused(
            "agy is not on PATH. Install the Antigravity CLI first (it puts `agy` in "
            "~/.local/bin), then run `spanreed agy` again."
        )
    version = (version_check or check_version)(agy_path)

    display = name if name is not None else default_name(cwd)
    try:
        agent_id = validate_agent_id(f"agent-{display}", qualified_ok=False)
    except ValueError as exc:
        hint = "" if name is not None else " (from the current directory's name)"
        raise LaunchRefused(
            f"--name {display!r}{hint} is not usable: {exc}. Pass --name."
        ) from None

    store.agy.prune_stale()
    refusal = _live_holder_refusal(store, agent_id, pid)
    if refusal is not None:
        raise LaunchRefused(refusal)

    token = secrets.token_hex(16)
    started = datetime.now(UTC)
    record = AgyRecord(
        pid=pid,
        pid_start=agy_platform.start_time(pid),
        agent_id=agent_id,
        cwd=str(cwd),
        started_at=started,
        agy_path=agy_path,
        agy_version=version.version,
        version_tested=version.tested,
        wake="starting",
        # Read before the row is written: mail from before the launch is not
        # replayed, and mail landing between the row write and the waker's first
        # read is past the marker (architecture.md, step 5).
        announced_through=last_msg_id(store.inbox_path(agent_id)),
    )
    try:
        store.agy.write_token(pid, token)
        with store.agy.lock(pid, timeout=5.0):
            store.agy.write(record)
    except Exception:
        # Never leave a token behind without the record that would let it be pruned.
        store.agy.delete_session(pid)
        raise
    try:
        store.register_agent(
            name=display,
            working_dir=str(cwd),
            pid=pid,
            agent_id=agent_id,
            refuse_live_holder=True,
            agy=AgyRow(
                wake="starting",
                note=f"launched {started.isoformat()}; the waker has not yet found agy's server",
            ),
        )
    except AgentIdHeld as exc:
        store.agy.delete_session(pid)
        raise LaunchRefused(
            f"{exc}, taken while this launch was starting. Stop that session or pass "
            f"another --name."
        ) from None

    env = dict(environ)
    env[TOKEN_ENV] = token
    env[SESSION_ENV] = str(pid)
    stat = agy_platform.stat_form()
    if stat is not None:
        env[STAT_ENV] = stat
    else:
        env.pop(STAT_ENV, None)
    return Prepared([agy_path, *agy_args], env, record, version.warning)


def run(
    *,
    name: str | None,
    agy_args: Sequence[str],
    store: StateStore | None = None,
    stderr: TextIO | None = None,
    execve: Callable[[str, list[str], dict[str, str]], NoReturn] = os.execve,
) -> int:
    """``spanreed agy``. Returns an exit code on refusal; otherwise ``exec``s ``agy``."""
    err = stderr or sys.stderr
    store = store or StateStore()
    try:
        prepared = prepare(store, name=name, agy_args=agy_args, cwd=Path.cwd(), environ=os.environ)
    except LaunchRefused as exc:
        print(f"spanreed agy: {exc}", file=err)
        return 1
    if prepared.warning:
        print(prepared.warning, file=err)
    print(
        f"spanreed agy: {prepared.record.agent_id} registered (pid {prepared.record.pid}). "
        f"Mail is announced at the session's next model call; the live wake (ringing an "
        f"idle session) is not built yet in this spanreed.",
        file=err,
    )
    err.flush()
    execve(prepared.argv[0], prepared.argv, prepared.env)
