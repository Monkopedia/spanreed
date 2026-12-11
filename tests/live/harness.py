"""Helpers for the live suite: real CLIs, real models, a real tmux.

Nothing here runs under ``make check``: ``tests/conftest.py`` ignores this
directory unless ``SPANREED_LIVE=1`` (``make live`` sets it). See
``docs/development.md``, "Live tests".

Keys are read from the environment and written only to 0600 files under
``$HOME/.config/spanreed-live/`` (HOME is a scratch directory or a disposable
runner). They are never printed, never put on a command line, and every child
process is started from :func:`scrubbed_env`, which drops them.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn, cast

import pytest

from spanreed.protocol import Message
from spanreed.store import StateStore

KEY_VARS = ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY")
REPO = Path(__file__).resolve().parents[2]

# The cheapest model of each service that still does the work; overridable so a
# retired model does not need a code change.
CLAUDE_MODEL = os.environ.get("SPANREED_LIVE_CLAUDE_MODEL", "haiku")
AGY_MODEL = os.environ.get("SPANREED_LIVE_AGY_MODEL", "gemini-3.6-flash-low")
CODEX_MODEL = os.environ.get("SPANREED_LIVE_CODEX_MODEL", "gpt-6-luna")
CODEX_EFFORT = os.environ.get("SPANREED_LIVE_CODEX_EFFORT", "low")


def missing(reason: str) -> NoReturn:
    """A prerequisite is missing: skip, or fail when ``SPANREED_LIVE_REQUIRE=1``.

    The live workflow sets it. There a skip would let the release go ahead
    untested: an empty or renamed secret, or a CLI that did not install, must
    fail the job, not turn the test into a skip that pytest counts as success.
    """
    if os.environ.get("SPANREED_LIVE_REQUIRE") == "1":
        pytest.fail(f"{reason} (SPANREED_LIVE_REQUIRE=1: a missing prerequisite fails)")
    pytest.skip(reason)


def require_key(name: str) -> None:
    if not os.environ.get(name):
        missing(f"{name} is not set: this live test calls the real service and needs it")


def require_cli(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        missing(f"`{name}` is not on PATH: this live test drives the real CLI")
    return path


def scrubbed_env(**extra: str) -> dict[str, str]:
    """This process's environment without any model key, plus ``extra``."""
    env = {k: v for k, v in os.environ.items() if k not in KEY_VARS}
    env.update(extra)
    return env


def key_file(name: str) -> Path:
    """Write the key in env var ``name`` to a 0600 file under HOME; return its path."""
    directory = Path.home() / ".config" / "spanreed-live"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{name.lower()}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(os.environ[name])
    return path


def output_file(path: Path) -> int:
    """A file descriptor for a child's output. The child keeps its own copy; the
    test's copy is closed when the process exits, which ends a test run anyway."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)


def wait_for(what: str, cond: Callable[[], Any], timeout: float, interval: float = 1.0) -> Any:
    """Poll ``cond`` until it returns something truthy; fail naming ``what``."""
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:g}s waiting for {what}")
        time.sleep(interval)


def token() -> str:
    """A word a model must echo back, unique per use."""
    return f"live-{uuid.uuid4().hex[:8]}"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Tmux:
    """The default tmux server, the one a sleeper's wake uses too.

    HOME and the tmux socket directory are the sandbox's own (``run.sh``) or the
    runner's, so this is never a developer's server. Every call runs from a
    scrubbed env, so a server it starts holds no key.
    """

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["tmux", *args],
            env=scrubbed_env(),
            capture_output=True,
            text=True,
            check=check,
            timeout=30,
        )

    def new(self, name: str, command: str, cwd: Path, env: dict[str, str]) -> None:
        flags = [f"-e{k}={v}" for k, v in env.items()]
        self.run(
            "new-session",
            "-d",
            "-s",
            name,
            "-x",
            "200",
            "-y",
            "50",
            "-c",
            str(cwd),
            *flags,
            command,
        )

    def keys(self, name: str, text: str) -> None:
        self.run("send-keys", "-t", name, "-l", text)
        time.sleep(0.5)
        self.run("send-keys", "-t", name, "Enter")

    def capture(self, name: str) -> str:
        done = self.run("capture-pane", "-p", "-t", name, "-S", "-200", check=False)
        return done.stdout

    def kill_server(self) -> None:
        self.run("kill-server", check=False)


@dataclass
class Bus:
    """One state root, and a tester agent on it that sends and collects replies."""

    root: Path
    tester: str = "agent-live-tester"
    env: dict[str, str] = field(default_factory=dict[str, str])

    def __post_init__(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.env = scrubbed_env(SPANREED_STATE_ROOT=str(self.root))
        self.store = StateStore(root=self.root)

    def spanreed(
        self, *args: str, check: bool = True, timeout: float = 120
    ) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            ["spanreed", *args], env=self.env, capture_output=True, text=True, timeout=timeout
        )
        if check and done.returncode != 0:
            raise AssertionError(
                f"spanreed {shlex.join(args)} exited {done.returncode}\n"
                f"stdout: {done.stdout}\nstderr: {done.stderr}"
            )
        return done

    def register_tester(self) -> None:
        # The test process's own pid: the row is live exactly as long as the test.
        self.spanreed(
            "register",
            "--agent-id",
            self.tester,
            "--name",
            "live-tester",
            "--pid",
            str(os.getpid()),
        )

    def send(self, to: str, body: str) -> str:
        out = self.spanreed("send", "--from", self.tester, "--to", to, "--body", body, check=False)
        try:
            return json.loads(out.stdout)["msg_id"]
        except (ValueError, KeyError):
            raise AssertionError(
                f"send to {to} printed no msg_id (exit {out.returncode})\n"
                f"stdout: {out.stdout}\nstderr: {out.stderr}"
            ) from None

    def inbox(self, agent_id: str | None = None) -> list[Message]:
        path = self.store.inbox_path(agent_id or self.tester)
        if not path.exists():
            return []
        return [
            Message.model_validate_json(line)
            for line in path.read_text().splitlines()
            if line.strip()
        ]

    def reply_to(self, msg_id: str, timeout: float, *, containing: str) -> Message:
        """The reply threaded to ``msg_id`` whose body has ``containing``."""

        def found() -> Message | None:
            for m in self.inbox():
                if m.in_reply_to == msg_id and containing in m.body:
                    return m
            return None

        def describe() -> str:
            return "; ".join(f"{m.from_agent}: {m.body[:120]!r}" for m in self.inbox()) or "none"

        try:
            return wait_for(f"a reply to {msg_id} containing {containing!r}", found, timeout)
        except AssertionError as exc:
            raise AssertionError(f"{exc}. Tester's inbox: {describe()}") from None

    def agent_live(self, agent_id: str) -> bool:
        return any(a.agent_id == agent_id for a in self.store.list_agents())

    def status(self, agent_id: str) -> str | None:
        return next((a.status for a in self.store.list_agents() if a.agent_id == agent_id), None)


# --------------------------------------------------------------------- artifacts


def artifacts_dir() -> Path | None:
    """``$SPANREED_LIVE_ARTIFACTS``: where logs worth keeping are copied (CI uploads it)."""
    value = os.environ.get("SPANREED_LIVE_ARTIFACTS")
    if not value:
        return None
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


def keep(name: str, text: str) -> None:
    directory = artifacts_dir()
    if directory is not None:
        (directory / name).write_text(text)


def keep_file(name: str, path: Path) -> None:
    if path.exists():
        keep(name, path.read_text(errors="replace"))


# ------------------------------------------------------------------------- usage


@dataclass
class Usage:
    """Tokens one service used. ``calls`` is model requests; ``turns`` is turns."""

    input: int = 0
    cached_input: int = 0
    cache_write: int = 0
    output: int = 0
    calls: int = 0
    turns: int = 0
    models: set[str] = field(default_factory=set[str])
    note: str = ""

    def add(self, other: Usage) -> None:
        self.input += other.input
        self.cached_input += other.cached_input
        self.cache_write += other.cache_write
        self.output += other.output
        self.calls += other.calls
        self.turns += other.turns
        self.models |= other.models


def claude_usage(transcript: Path) -> Usage:
    """Sum a Claude Code transcript's API usage, one entry per assistant message id.

    ``input`` is uncached input only; ``cache_write`` and ``cached_input`` are
    the cache creation and cache read counts. A turn is a user entry that is
    not a tool result.
    """
    usage = Usage()
    seen: dict[str, dict[str, Any]] = {}
    for line in transcript.read_text().splitlines():
        try:
            entry: dict[str, Any] = json.loads(line)
        except ValueError:
            continue
        message: dict[str, Any] = entry.get("message") or {}
        if entry.get("type") == "assistant" and isinstance(message.get("usage"), dict):
            seen[message.get("id") or str(len(seen))] = message
        elif entry.get("type") == "user" and not _is_tool_result(message):
            usage.turns += 1
    for message in seen.values():
        u = message["usage"]
        usage.input += int(u.get("input_tokens") or 0)
        usage.cache_write += int(u.get("cache_creation_input_tokens") or 0)
        usage.cached_input += int(u.get("cache_read_input_tokens") or 0)
        usage.output += int(u.get("output_tokens") or 0)
        usage.calls += 1
        if message.get("model"):
            usage.models.add(str(message["model"]))
    return usage


def _is_tool_result(message: dict[str, Any]) -> bool:
    content: object = message.get("content")
    if not isinstance(content, list):
        return False
    blocks = cast(list[object], content)
    return any(
        isinstance(c, dict) and cast(dict[str, Any], c).get("type") == "tool_result" for c in blocks
    )


_CODEX_TOTAL = re.compile(
    r'"total": \{"totalTokens": (\d+), "inputTokens": (\d+), "cachedInputTokens": (\d+), '
    r'(?:"cacheWriteInputTokens": (\d+), )?"outputTokens": (\d+)'
)
_CODEX_TURN = re.compile(r"\[codex-worker\] turn for \S+ ended")


def codex_usage(worker_log: str) -> Usage:
    """A Codex worker's usage: the last cumulative ``tokenUsage.total`` in its log.

    ``inputTokens`` includes the cached part, so ``input`` is the difference.
    """
    usage = Usage(turns=len(_CODEX_TURN.findall(worker_log)))
    totals = _CODEX_TOTAL.findall(worker_log)
    usage.calls = len(totals)
    if totals:
        _, inp, cached, write, out = totals[-1]
        usage.input = int(inp) - int(cached)
        usage.cached_input = int(cached)
        usage.cache_write = int(write or 0)
        usage.output = int(out)
    return usage


def _varint(data: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        b = data[i]
        i += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if b < 0x80:
            return result, i


def _proto_fields(data: bytes) -> Iterator[tuple[int, int | bytes]]:
    i = 0
    while i < len(data):
        key, i = _varint(data, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(data, i)
            yield number, value
        elif wire == 2:
            length, i = _varint(data, i)
            yield number, data[i : i + length]
            i += length
        elif wire == 1:
            i += 8
        elif wire == 5:
            i += 4
        else:
            raise ValueError(f"wire type {wire}")


def agy_call_usage(blob: bytes) -> Usage | None:
    """One model call's usage from a ``gen_metadata`` row of agy's conversation db.

    INFERRED, not documented: agy's store is an undocumented protobuf. In
    agy 1.5.28, field 1 holds the call; within it field 4 holds counts where 2
    reads as uncached input, 5 as cached input and 3 as output (they track the
    prompt's growth across calls), and field 19 is the model id. Used only for
    the cost report, never for an assertion.
    """
    try:
        call = next(v for n, v in _proto_fields(blob) if n == 1 and isinstance(v, bytes))
        fields = list(_proto_fields(call))
        counts = next(v for n, v in fields if n == 4 and isinstance(v, bytes))
        numbers = {n: v for n, v in _proto_fields(counts) if isinstance(v, int)}
        model = next((v for n, v in fields if n == 19 and isinstance(v, bytes)), b"")
    except (StopIteration, ValueError, IndexError):
        return None
    usage = Usage(
        input=numbers.get(2, 0), cached_input=numbers.get(5, 0), output=numbers.get(3, 0), calls=1
    )
    if model:
        usage.models.add(model.decode(errors="replace"))
    return usage


USAGE: dict[str, Usage] = {}


def record_usage(service: str, usage: Usage) -> None:
    USAGE.setdefault(service, Usage()).add(usage)
    if usage.note:
        USAGE[service].note = usage.note
