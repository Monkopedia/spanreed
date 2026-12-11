"""A real Antigravity CLI (agy) session on the bus (#157).

The plugin is installed from this checkout with ``agy plugin install``, and the
session is started with ``spanreed agy`` in a detached tmux pane, as
``experiments/agy-g3-acceptance/run.sh`` does by hand. One session runs both G3
acceptance cases (architecture.md, "Not verified yet (Antigravity)"), in two
model turns on the cheapest model (``harness.AGY_MODEL``):

- **mid-turn:** mail that arrives while a turn's tool call runs is announced by a
  later model call of the same turn (``invocationNum`` above 0) and committed;
- **after the last call:** mail to the idle session is rung by the waker, and the
  turn the ring starts announces and commits it.

Each case also checks the agent read the mail and replied over the bus.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.live import harness
from tests.live.conftest import agy_trust
from tests.live.harness import Bus, Tmux

pytestmark = pytest.mark.usefixtures("agy_home")

NAME = "live-agy"
AGENT = f"agent-{NAME}"


def test_doctor_passes(bus: Bus) -> None:
    """``spanreed agy --doctor``: every check, no model call."""
    env = {**bus.env, "GEMINI_API_KEY": os.environ["GEMINI_API_KEY"]}
    done = harness.subprocess.run(
        ["spanreed", "agy", "--doctor"], env=env, capture_output=True, text=True, timeout=180
    )
    harness.keep("agy-doctor.txt", done.stdout + done.stderr)
    # Each platform check by name, so a check that silently stopped running fails
    # here too. On macOS these are the first real measurements of the lsof and
    # sysctl forms, which were only unit-tested against canned output.
    passed = {
        line.split(":")[0][7:] for line in done.stdout.splitlines() if line.startswith("[pass] ")
    }
    missing = {"lock_table", "liveness", "hook_start", "stat", "ports"} - passed
    assert not missing, f"not passed: {sorted(missing)}\n{done.stdout}{done.stderr}"
    assert done.returncode == 0, done.stdout + done.stderr


class RecordWatch:
    """Reads ``agy/<pid>.json`` every 0.1 s and keeps every distinct state seen,
    so a pending notice that lasts a second is not missed between polls."""

    def __init__(self, root: Path) -> None:
        self.root = root / "agy"
        self.seen: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def current(self) -> dict[str, Any] | None:
        for path in self.root.glob("*.json"):
            try:
                return json.loads(path.read_text())
            except (OSError, ValueError):
                return None
        return None

    def _run(self) -> None:
        while not self._stop.wait(0.1):
            record = self.current()
            if record is not None and (not self.seen or self.seen[-1] != record):
                self.seen.append(record)

    def log(self) -> str:
        return "".join(p.read_text(errors="replace") for p in self.root.glob("*.log"))

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


@pytest.fixture
def session(bus: Bus, tmux: Tmux, tmp_path: Path, agy_home: Path) -> Iterator[RecordWatch]:
    work = tmp_path / "agy-work"
    work.mkdir()
    agy_trust(work)
    trace = tmp_path / "hook-trace.log"
    traced = trace_spanreed(tmp_path / "trace-bin", trace)
    # The key is read from its 0600 file inside the pane's shell: never an argument.
    # PATH is set in the command, not with `tmux new-session -e`: tmux gives a new
    # session the client's PATH, whatever -e says (measured, tmux 3.8).
    command = (
        f"export PATH='{traced}':\"$PATH\"; "
        f'GEMINI_API_KEY="$(cat {agy_home})" exec spanreed agy --name {NAME} -- '
        f"--dangerously-skip-permissions --model {harness.AGY_MODEL}"
    )
    tmux.new("live-agy", command, work, {"SPANREED_STATE_ROOT": str(bus.root)})
    watch = RecordWatch(bus.root)
    try:
        harness.wait_for(f"{AGENT} to register", lambda: bus.agent_live(AGENT), 90)
        harness.wait_for(
            "the waker to probe the session",
            lambda: (watch.current() or {}).get("wake") not in (None, "starting"),
            90,
        )
        yield watch
    finally:
        watch.stop()
        harness.keep("agy.pane.txt", tmux.capture("live-agy"))
        harness.keep("agy-waker.log", watch.log())
        harness.keep("agy-records.json", json.dumps(watch.seen, indent=1, default=str))
        harness.keep_file("agy-hook-trace.log", trace)
        harness.keep("agy-platform.txt", platform_reads(watch.seen))
        for log in sorted((Path.home() / ".gemini" / "antigravity-cli" / "log").glob("*.log")):
            harness.keep_file(f"agy-cli-{log.name}", log)


# A candidate macOS lock reader, measured but not used: fcntl(F_GETLK) asks the
# kernel whether a write lock would conflict, without taking one. On Darwin an
# flock lock should conflict and report pid -1 (flock locks have no owning pid),
# so it could say "held" but not by whom. Darwin's struct flock is
# {off_t l_start, off_t l_len, pid_t l_pid, short l_type, short l_whence}.
GETLK = """
import fcntl, os, struct, sys
for path in sys.argv[1:]:
    fd = os.open(path, os.O_RDWR)
    try:
        req = struct.pack("qqihh", 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        _, _, pid, kind, _ = struct.unpack("qqihh", fcntl.fcntl(fd, fcntl.F_GETLK, req))
        print(path, "F_GETLK type", kind, "unlocked is", fcntl.F_UNLCK, "pid", pid)
    except OSError as exc:
        print(path, "F_GETLK failed:", exc)
    finally:
        os.close(fd)
"""


def platform_reads(seen: list[dict[str, Any]]) -> str:
    """The raw platform reads the waker and hooks rely on, for the session's agy
    pid, as this machine answers them: what to compare against when a read
    disagrees with what the design expected (macOS's forms especially)."""
    pid = next((r["pid"] for r in reversed(seen) if r.get("pid")), None)
    if pid is None:
        return "no session record was seen\n"
    presence = Path.home() / ".gemini" / "antigravity-cli" / "presence"
    locks = sorted(str(p) for p in presence.glob("*.lock")) if presence.is_dir() else []
    if sys.platform == "darwin":
        # With no file named, lsof lists every open file: name the locks or skip it.
        by_lock = [["lsof", "-b", "-F", "pfln", "--", *locks], ["lsof", "-F", "pfln", "--", *locks]]
        commands = [
            *(by_lock if locks else []),
            ["lsof", "-b", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
            ["ps", "-o", "pid,ppid,lstart,stat,args", "-p", str(pid)],
            [sys.executable, "-c", GETLK, *locks],
        ]
    else:
        commands = [["grep", "-w", str(pid), "/proc/locks"], ["ls", "-li", str(presence)]]
    out = [f"agy pid {pid}; presence locks {locks}"]
    for argv in commands:
        try:
            done = harness.subprocess.run(argv, capture_output=True, text=True, timeout=10)
            out.append(f"$ {' '.join(argv)}  (exit {done.returncode})\n{done.stdout}{done.stderr}")
        except (OSError, harness.subprocess.TimeoutExpired) as exc:
            out.append(f"$ {' '.join(argv)}  ({exc})")
    return "\n".join(out) + "\n"


def trace_spanreed(directory: Path, trace: Path) -> Path:
    """``spanreed`` and ``spanreed-mcp`` first on the session's PATH, each of which
    records who its parent is and what it was given, appends its stderr, then
    execs the real one (same pid, so the parent check sees what it would have).
    The hooks and the MCP server decide whether the session is on the bus from
    their parent pid and SPANREED_AGY_SESSION (agy_hooks.find_session); this
    shows both when they decide wrongly."""
    directory.mkdir()
    for name in ("spanreed", "spanreed-mcp"):
        real = harness.require_cli(name)
        wrapper = directory / name
        wrapper.write_text(
            "#!/bin/sh\n"
            f'{{ echo "$(date -u +%T.%N | sed "s/[.]N$//") {name} pid=$$ ppid=$PPID'
            " parent=$(ps -o args= -p $PPID 2>/dev/null)"
            " session=${SPANREED_AGY_SESSION:-unset} root=${SPANREED_STATE_ROOT:-unset}"
            ' args=$*"; }'
            f" >> {trace}\n"
            f'exec {real} "$@" 2>> {trace}\n'
        )
        wrapper.chmod(0o755)
    return directory


def committed(watch: RecordWatch, msg_id: str) -> bool:
    record = watch.current() or {}
    return record.get("announced_through") == msg_id and record.get("notice_pending") is None


def test_mail_is_delivered_mid_turn_and_after_the_last_call(
    bus: Bus, tmux: Tmux, session: RecordWatch
) -> None:
    # G3 (a), mid-turn. A foreground `sleep 20` holds the turn; mail is sent 10 s in.
    tmux.keys(
        "live-agy",
        "Run the shell command 'sleep 20; echo finished' in the foreground, wait for it "
        "to finish, then say done.",
    )
    harness.wait_for(
        "the turn to start", lambda: (session.current() or {}).get("conversation_id"), 60, 0.5
    )
    harness.time.sleep(10)
    word = harness.token()
    msg_id = bus.send(AGENT, f"Live test: please reply to this message with exactly {word}.")
    bus.reply_to(msg_id, 180, containing=word)
    harness.wait_for(f"{msg_id} to be committed", lambda: committed(session, msg_id), 60)
    pending = [r["notice_pending"] for r in session.seen if r.get("notice_pending")]
    mid = [p for p in pending if p["through"] == msg_id]
    assert mid, f"no pending notice for {msg_id} was ever recorded: {pending}"
    assert mid[0]["invocation_num"] > 0, (
        f"the notice was first announced at invocation {mid[0]['invocation_num']}, not by a "
        "later call of the turn that was running when it arrived"
    )

    # G3 (b), after the last call: the session is idle, so only the waker can start a turn.
    harness.wait_for(
        "the session to go idle",
        lambda: (session.current() or {}).get("running_since") is None,
        120,
    )
    word = harness.token()
    msg_id = bus.send(AGENT, f"Live test: please reply to this message with exactly {word}.")
    bus.reply_to(msg_id, 180, containing=word)
    harness.wait_for(f"{msg_id} to be committed", lambda: committed(session, msg_id), 60)
    assert f"through {msg_id}" in session.log(), "the waker should have rung for it"
    assert (session.current() or {}).get("rings_undelivered") == 0
    harness.record_usage("agy", harness.Usage(turns=2))
