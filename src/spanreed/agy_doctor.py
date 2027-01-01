"""``spanreed agy --doctor [--pid P]``: the launch checks, on demand (#140).

architecture.md, "``spanreed agy --doctor``". Each check prints its name, pass
or fail, and what that means. No check makes a model call. Without ``--pid`` it
starts a throwaway ``agy`` under a pseudo-terminal, with a fresh token and no
prompt, and kills it afterwards.
"""

from __future__ import annotations

import json
import os
import pty
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

from spanreed import __version__, agy_api, agy_platform
from spanreed.agy_launcher import TOKEN_ENV, check_version
from spanreed.agy_record import AgyDir

PLUGIN_NAME = "spanreed-agy"
PLUGIN_INSTALL = "agy plugin install spanreed/plugins/spanreed-agy"
"""The README's command. It also replaces an installed copy (findings.md, Test 24)."""
PLUGIN_CHECKOUT = "git -C spanreed fetch --tags && git -C spanreed checkout v{version}"
"""The README's command too. An older clone does not have the new tag until the fetch."""
CLONE_PARENT = "from the folder that holds your `spanreed` clone (not inside it)"
"""Where both must run: their paths start with ``spanreed``."""
LOG_PORT = re.compile(r"listening on random port at (\d+) for HTTP\b")


@dataclass
class Check:
    name: str
    ok: bool
    meaning: str
    output: str = ""
    warn: bool = False
    """Printed as WARN and does not fail the doctor: an untested ``agy`` version, or a
    plugin from another release than the package (#181). The owner's rule for both is
    to check and warn, never refuse."""


class Report:
    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.checks: list[Check] = []

    def add(self, check: Check) -> None:
        self.checks.append(check)
        mark = "WARN" if check.warn else "pass" if check.ok else "FAIL"
        self.out.write(f"[{mark}] {check.name}: {check.meaning}\n")
        if check.output and not check.ok:
            for line in check.output.rstrip().splitlines():
                self.out.write(f"         {line}\n")
        self.out.flush()

    @property
    def ok(self) -> bool:
        return all(c.ok or c.warn for c in self.checks)


# ---------------------------------------------------------------- platform checks


def check_lock_table() -> Check:
    with tempfile.TemporaryDirectory(prefix="spanreed-doctor-") as d:
        failure = agy_platform.lock_table_selftest(Path(d))
    if failure is None:
        return Check(
            "lock_table", True, "the lock reader saw a test child's flock, and its release"
        )
    return Check(
        "lock_table",
        False,
        "a launched session would get lock_table: unavailable and wake off; the hooks "
        "fall back to the conversation id",
        failure,
    )


ZOMBIE_WAIT_S = 5.0


def check_liveness() -> Check:
    name = "liveness"
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        start = agy_platform.start_time(child.pid)
        alive = agy_platform.liveness(child.pid, start)
        if start is None or alive != "alive":
            return Check(
                name,
                False,
                "start times cannot be read: launched sessions read wake off",
                f"start_time={start} liveness={alive}",
            )
        assert child.stdin is not None
        child.stdin.close()
        # Exited, not reaped: nothing waits on the child until `finally`. Polled
        # rather than os.waitid(WNOWAIT), which macOS's Python does not have.
        zombie = agy_platform.liveness(child.pid, start)
        deadline = time.monotonic() + ZOMBIE_WAIT_S
        while zombie == "alive" and time.monotonic() < deadline:
            time.sleep(0.05)
            zombie = agy_platform.liveness(child.pid, start)
        if zombie != "zombie":
            return Check(
                name,
                False,
                "an exited, unreaped child did not read as a zombie, so a dead waker "
                "could read as alive",
                f"liveness of the zombie={zombie}",
            )
        return Check(name, True, "alive, start time and zombie read correctly")
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()


def check_hook_start(started: float) -> Check:
    age = agy_platform.process_age(os.getpid())
    elapsed = time.monotonic() - started
    if age is None:
        return Check(
            "hook_start",
            False,
            "hooks will time their deadline as 2.5 s from Python's start instead",
            "the process start time could not be read",
        )
    if not (elapsed - 1.0 <= age <= elapsed + 600.0):
        return Check(
            "hook_start",
            False,
            "the process start time disagrees with the clock",
            f"process age {age:.2f} s, doctor running for {elapsed:.2f} s",
        )
    return Check("hook_start", True, f"process age {age:.2f} s agrees with the clock")


def check_stat() -> Check:
    form = agy_platform.stat_form()
    if form is None:
        return Check("stat", False, "no stat form for this platform; the shim runs Python")
    argv = ["stat", "-c", "%s %i"] if form == "gnu" else ["stat", "-f", "%z %i"]
    with tempfile.NamedTemporaryFile(prefix="spanreed-doctor-") as f:
        f.write(b"spanreed\n")
        f.flush()
        st = os.stat(f.name)
        result = agy_platform.run_bounded([*argv, f.name], 3.0)
    want = f"{st.st_size} {st.st_ino}"
    got = result[1].strip() if result is not None else "(no answer)"
    if result is not None and result[0] == 0 and got == want:
        return Check("stat", True, f"`{' '.join(argv)}` prints the size and inode")
    return Check(
        "stat",
        False,
        "the shim cannot skip, so every model call starts Python (about 120 ms)",
        f"expected {want!r}, got {got!r}",
    )


# ---------------------------------------------------------------- agy checks


def _release(version: object) -> tuple[int, ...] | None:
    """``0.5.0`` as ``(0, 5, 0)``; ``None`` for anything but dotted numbers."""
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(\.[0-9]+)*", version):
        return None
    return tuple(int(part) for part in version.split("."))


def plugin_version_check(plugin: object, package: str) -> Check:
    """The enabled plugin's version against the package's (#181). The two are installed
    separately and share the hook names and the ``.fast`` format, so a pair from
    different releases is a warning."""
    have, want = _release(plugin), _release(package)
    if have is not None and have == want:
        return Check("plugin", True, f"{PLUGIN_NAME} {plugin} installed and enabled")
    if want is None:
        return Check(
            "plugin",
            False,
            f"{PLUGIN_NAME} {plugin or '(no version)'} is installed and enabled, but this "
            f"spanreed-bus is {package}, not a release, so the two cannot be compared; "
            f"install the plugin from the clone the package was built from. Run this "
            f"{CLONE_PARENT}: `{PLUGIN_INSTALL}`",
            warn=True,
        )
    if have is None:
        found = (
            f"{PLUGIN_NAME} is installed and enabled, but its version ({plugin!r}) cannot be "
            f"compared with spanreed-bus {package}"
            if plugin is not None
            else f"{PLUGIN_NAME} is installed and enabled, but `agy` lists no version for it "
            f"to compare with spanreed-bus {package}"
        )
    else:
        found = (
            f"{PLUGIN_NAME} {plugin} is {'older' if have < want else 'newer'} than "
            f"spanreed-bus {package}; mail delivery may not work between them"
        )
    return Check(
        "plugin",
        False,
        f"{found}. To update the plugin, run this {CLONE_PARENT}: "
        f"`{PLUGIN_CHECKOUT.format(version=package)} && {PLUGIN_INSTALL}`. "
        f"It replaces the installed copy",
        warn=True,
    )


def check_plugin(agy: str) -> Check:
    result = agy_platform.run_bounded([agy, "plugin", "list", "--json"], 10.0)
    if result is None or result[0] != 0:
        return Check("plugin", False, "`agy plugin list --json` failed", str(result))
    try:
        entries = json.loads(result[1])
    except ValueError:
        return Check("plugin", False, "`agy plugin list --json` did not print JSON", result[1])
    listed = cast("list[object]", entries) if isinstance(entries, list) else []
    for item in listed:
        entry = cast("dict[str, object]", item) if isinstance(item, dict) else {}
        if entry.get("name") == PLUGIN_NAME:
            if entry.get("enabled") is True:
                return plugin_version_check(entry.get("version"), __version__)
            return Check(
                "plugin",
                False,
                f"{PLUGIN_NAME} is installed but disabled: `agy plugin enable {PLUGIN_NAME}`",
            )
    return Check(
        "plugin",
        False,
        f"{PLUGIN_NAME} is not installed: `agy plugin install <spanreed>/plugins/spanreed-agy`; "
        f"without it no hook delivers mail",
    )


def probe_checks(report: Report, server: agy_api.Server) -> None:
    meanings = {
        "heartbeat": "the port answers with our token",
        "token_enforced": "the server refuses a call without the token",
        "send_method": "SendAgentMessage exists and validates",
        "send_fields": "SendAgentMessage still has recipient, content, senderId, displayTitle",
        "get_conversation": "the status read (GetConversation) exists",
    }
    for name, result in agy_api.probe(server).items():
        if result == "pass":
            report.add(Check(f"probe {name}", True, meanings[name]))
        else:
            consequence = (
                "wake would be blind: rung without the idle check"
                if name == "get_conversation"
                else "wake would be off: mail shown at the next turn, not rung"
            )
            report.add(Check(f"probe {name}", False, consequence, result))


class _Tail:
    """The last few KiB a throwaway ``agy`` wrote to its terminal, for a failure report."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.data = bytearray()

    def drain(self) -> None:
        while True:
            try:
                chunk = os.read(self.fd, 4096)
            except OSError:
                return
            if not chunk:
                return
            self.data += chunk
            del self.data[:-4096]

    def text(self) -> str:
        plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", self.data.decode(errors="replace"))
        return plain.strip()[-1000:]


def throwaway_server(
    report: Report, agy: str, *, within_s: float = 15.0
) -> None:  # pragma: no cover - needs a real agy
    token = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix="spanreed-doctor-") as d:
        log = Path(d) / "agy.log"
        env = {**os.environ, TOKEN_ENV: token}
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execve(agy, [agy, "--log-file", str(log)], env)
            finally:
                os._exit(127)  # never return into the doctor in the child
        tail = _Tail(fd)
        threading.Thread(target=tail.drain, daemon=True).start()
        report.out.write(
            f"         (started a throwaway agy, pid {pid}, with no prompt; it also runs "
            f"agy's updater)\n"
        )
        exited = False
        try:
            port, why = agy_api.wait_for_port(
                lambda: agy_platform.listen_ports(pid, timeout=3.0), token, within_s=within_s
            )
            exited = os.waitpid(pid, os.WNOHANG)[0] != 0
            if exited:
                report.add(
                    Check(
                        "ports",
                        False,
                        "the throwaway agy exited before its server could be checked",
                        tail.text(),
                    )
                )
                return
            ports = agy_platform.listen_ports(pid, timeout=3.0) or []
            if port is None:
                report.add(
                    Check(
                        "ports",
                        False,
                        "a launched session would read wake off",
                        f"{why}; ports {ports}",
                    )
                )
                return
            report.add(
                Check(
                    "ports",
                    True,
                    f"loopback ports {ports}; exactly one ({port}) answers Heartbeat",
                )
            )
            logged = LOG_PORT.search(log.read_text(errors="replace")) if log.exists() else None
            if logged is None:
                report.add(
                    Check("log port", False, "agy's log has no HTTP port line (cross-check only)")
                )
            else:
                report.add(
                    Check(
                        "log port",
                        int(logged.group(1)) == port,
                        f"agy's log names port {logged.group(1)} (cross-check only)",
                    )
                )
            probe_checks(report, agy_api.Server(port, token))
        finally:
            if not exited:
                for sig in (15, 9):
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        break
                    time.sleep(0.5)
                    if os.waitpid(pid, os.WNOHANG)[0] != 0:
                        exited = True
                        break
                if not exited:
                    os.waitpid(pid, 0)
            os.close(fd)


def running_session(
    report: Report, store_agy: AgyDir, pid: int, *, http: agy_api.PostFn = agy_api.post
) -> None:
    record = store_agy.read(pid)
    token = store_agy.read_token(pid)
    if record is None or token is None:
        report.add(Check("session", False, f"no session record or token for pid {pid}"))
        return
    alive = agy_platform.liveness(pid, record.pid_start)
    report.add(Check("liveness", alive == "alive", f"agy pid {pid} reads {alive}"))
    report.out.write(
        f"         {record.agent_id}: wake {record.wake}"
        + (f" ({record.note})" if record.note else "")
        + f"; rings_undelivered {record.rings_undelivered}, last_ring_at {record.last_ring_at}\n"
    )
    ports = agy_platform.listen_ports(pid, timeout=3.0)
    port, why = agy_api.find_port(ports or [], token, http=http)
    if port is None:
        report.add(
            Check("ports", False, "the waker could not ring this session", f"{why}; ports {ports}")
        )
    else:
        report.add(Check("ports", port == record.port, f"port {port} (recorded: {record.port})"))
        probe_checks(report, agy_api.Server(port, token, http=http))
    conv = record.conversation_id
    held = agy_platform.presence_locks_held(pid, timeout=3.0)
    if held is None:
        report.add(Check("lock_table", False, "agy's presence locks could not be read"))
    elif conv is None:
        report.add(
            Check("lock_table", True, f"no conversation recorded yet; agy holds {sorted(held)}")
        )
    else:
        report.add(
            Check(
                "lock_table",
                held == {conv},
                f"agy holds {sorted(held)}; the recorded conversation is {conv}",
            )
        )


def guarded(name: str, check: Callable[[], Check]) -> Check:
    """``check()``, or a FAIL under ``name`` if it raised: one check that crashes on
    this platform must not hide the others behind a traceback."""
    try:
        return check()
    except Exception as exc:  # any crash is that check's failure
        return Check(
            name, False, "the check crashed on this platform", f"{type(exc).__name__}: {exc}"
        )


def run(
    *,
    pid: int | None,
    agy_dir: AgyDir,
    out: TextIO | None = None,
    which: Callable[[str], str | None] = shutil.which,
    started: float | None = None,
) -> int:
    report = Report(out or sys.stdout)
    started = time.monotonic() if started is None else started
    report.out.write(f"spanreed agy --doctor ({agy_platform.current_platform()})\n")
    agy = which("agy")
    if agy is None:
        report.add(Check("agy", False, "agy is not on PATH"))
    else:
        v = check_version(agy)
        report.add(
            Check(
                "version",
                v.tested,
                f"agy {v.version} is tested" if v.tested else (v.warning or "untested"),
                warn=not v.tested,
            )
        )
        report.add(check_plugin(agy))
    platform_checks: list[tuple[str, Callable[[], Check]]] = [
        ("lock_table", check_lock_table),
        ("liveness", check_liveness),
        ("hook_start", lambda: check_hook_start(started)),
        ("stat", check_stat),
    ]
    for name, check in platform_checks:
        report.add(guarded(name, check))
    try:
        if pid is not None:
            running_session(report, agy_dir, pid)
        elif agy is not None:
            throwaway_server(report, agy)
    except Exception as exc:  # reported by name, as for the checks above
        name = "session" if pid is not None else "ports"
        report.add(
            Check(name, False, "the check crashed on this platform", f"{type(exc).__name__}: {exc}")
        )
    report.out.write("all checks passed\n" if report.ok else "some checks FAILED (above)\n")
    return 0 if report.ok else 1
