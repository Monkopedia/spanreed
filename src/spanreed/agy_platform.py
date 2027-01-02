"""Platform reads: Linux (``/proc``) and macOS (``sysctl``).

Written for Antigravity sessions. :func:`start_time` is also the bus-wide
start-time reader, behind :func:`spanreed.store.pid_start_time`.

``docs/architecture.md``, "Linux and macOS", names each check and its two forms.
The Linux forms are measured, and so are the macOS forms, on a GitHub macOS
runner (findings.md, Tests 21 and 22). Each still fails safe: a read that cannot
answer says so (``unknown``), and callers never turn that into a live state or a
deletion.

This module imports nothing from :mod:`spanreed.store`.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Platform = Literal["linux", "darwin", "other"]


def current_platform() -> Platform:
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "darwin"
    return "other"


def stat_form(platform: Platform | None = None) -> str | None:
    """``SPANREED_AGY_STAT`` for the shim: ``gnu`` on Linux, ``bsd`` on macOS."""
    platform = platform or current_platform()
    return {"linux": "gnu", "darwin": "bsd"}.get(platform)


# ---------------------------------------------------------------- liveness

LivenessState = Literal["alive", "dead", "zombie", "unknown"]
"""``dead`` is a definite answer: no such process, or a start time read and
different. ``unknown`` is a read that could not answer, which never deletes
anything (architecture.md, "Liveness that cannot answer")."""


@dataclass(frozen=True)
class ProcInfo:
    """What one read of a live pid gives: its start time and whether it is a zombie."""

    start: int
    zombie: bool


def _kill_says_exists(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OverflowError:
        return False
    return True


def _linux_proc_info(pid: int) -> ProcInfo | None:
    """``/proc/<pid>/stat``: field 3 (state) and field 22 (start, clock ticks since boot)."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    try:
        after = data[data.rindex(")") + 2 :].split()
        return ProcInfo(start=int(after[19]), zombie=after[0] == "Z")
    except (ValueError, IndexError):
        return None


# macOS: struct kinfo_proc from sysctl({CTL_KERN, KERN_PROC, KERN_PROC_PID, pid}).
# Its first member is struct extern_proc, whose layout on 64-bit Darwin
# (<sys/proc.h>) starts:
#   union { struct { proc *p_forw, *p_back } p_st1; struct timeval p_starttime } p_un;  @0
#   struct vmspace *p_vmspace;                                                           @16
#   struct sigacts *p_sigacts;                                                           @24
#   int p_flag;                                                                          @32
#   char p_stat;                                                                         @36
#   pid_t p_pid;                                                                         @40
# struct timeval is { long tv_sec; int tv_usec } (16 bytes with padding).
# sizeof(struct kinfo_proc) is 648. The reads built on it passed on a macOS
# runner (findings.md, Test 22).
_CTL_KERN = 1
_KERN_PROC = 14
_KERN_PROC_PID = 1
_KINFO_PROC_SIZE = 648
_SZOMB = 5

SysctlFn = Callable[[int], bytes | None]
"""Returns the raw ``kinfo_proc`` bytes for a pid, ``b""`` for no entry, or ``None``
when the call itself failed. Replaced in tests."""


def _darwin_sysctl(pid: int) -> bytes | None:
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid)
        buf = ctypes.create_string_buffer(_KINFO_PROC_SIZE)
        size = ctypes.c_size_t(_KINFO_PROC_SIZE)
        rc = libc.sysctl(mib, 4, buf, ctypes.byref(size), None, ctypes.c_size_t(0))
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    if rc != 0:
        return None
    return buf.raw[: size.value]


def _darwin_proc_info(pid: int, sysctl: SysctlFn | None = None) -> ProcInfo | None:
    raw = (sysctl or _darwin_sysctl)(pid)
    if not raw or len(raw) < 44:
        return None
    tv_sec, tv_usec = struct.unpack_from("<qi", raw, 0)
    (p_stat,) = struct.unpack_from("<b", raw, 36)
    (p_pid,) = struct.unpack_from("<i", raw, 40)
    if p_pid != pid:
        return None
    return ProcInfo(start=tv_sec * 1_000_000 + tv_usec, zombie=p_stat == _SZOMB)


def proc_info(
    pid: int, *, platform: Platform | None = None, sysctl: SysctlFn | None = None
) -> ProcInfo | None:
    """One read of ``pid``'s start time and zombie state, in this platform's form.

    Linux: ``/proc/<pid>/stat`` field 22 (clock ticks since boot). macOS:
    ``kinfo_proc.p_starttime`` in microseconds since the epoch. ``None`` when the
    read cannot answer, including on any other platform. Pid 1 is read like any
    other; that it never counts as alive is the liveness callers' rule.
    """
    platform = platform or current_platform()
    if platform == "linux":
        return _linux_proc_info(pid)
    if platform == "darwin":
        return _darwin_proc_info(pid, sysctl)
    return None


def start_time(
    pid: int, *, platform: Platform | None = None, sysctl: SysctlFn | None = None
) -> int | None:
    """``pid``'s start time in this platform's form, or ``None`` if it cannot be read.

    The one form for writing and for comparing every ``pid_start`` on the bus
    (registry rows, peer links, sleepers, agy records) and the hook's own start
    (architecture.md, "One start-time form per platform").
    """
    info = proc_info(pid, platform=platform, sysctl=sysctl)
    return info.start if info is not None else None


def liveness(
    pid: int | None,
    recorded_start: int | None,
    *,
    platform: Platform | None = None,
    sysctl: SysctlFn | None = None,
    kill_says_exists: Callable[[int], bool] = _kill_says_exists,
) -> LivenessState:
    """Whether ``pid`` is still the process recorded with ``recorded_start``.

    ``dead`` only on a definite answer: ``kill`` reports no such process, or the
    start time is read and differs. A read that fails while ``kill`` says the
    pid exists is ``unknown``. A ``recorded_start`` of ``None`` means the start
    could not be read when it was recorded, so no comparison can be definite.
    """
    if pid is None or pid <= 1:
        return "dead"
    if not kill_says_exists(pid):
        return "dead"
    info = proc_info(pid, platform=platform, sysctl=sysctl)
    if info is None:
        # The process may have exited between the two reads.
        return "unknown" if kill_says_exists(pid) else "dead"
    if recorded_start is None:
        return "unknown"
    if info.start != recorded_start:
        return "dead"
    return "zombie" if info.zombie else "alive"


# ---------------------------------------------------------------- hook_start


def process_age(
    pid: int, *, platform: Platform | None = None, sysctl: SysctlFn | None = None
) -> float | None:
    """Seconds since ``pid`` started, from the ``liveness`` start-time form, or ``None``.

    Linux: field 22 against ``/proc/uptime``. macOS: ``p_starttime`` against the
    wall clock. Used for a hook's own deadline (``hook_start``).
    """
    platform = platform or current_platform()
    start = start_time(pid, platform=platform, sysctl=sysctl)
    if start is None:
        return None
    if platform == "linux":
        try:
            uptime = float(Path("/proc/uptime").read_text().split()[0])
            ticks = os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError):
            return None
        return max(0.0, uptime - start / ticks)
    return max(0.0, time.time() - start / 1_000_000)


# ---------------------------------------------------------------- lock_table


def presence_dir() -> Path:
    """Where ``agy`` keeps one ``<conversation>.lock`` per open conversation."""
    return Path.home() / ".gemini" / "antigravity-cli" / "presence"


def presence_lock(conversation_id: str) -> Path:
    return presence_dir() / f"{conversation_id}.lock"


RunFn = Callable[[list[str], float], tuple[int, str] | None]
"""Runs a command with a timeout, returning ``(returncode, stdout)``, or ``None``
when it could not run or timed out (the child killed and reaped). Replaced in tests."""


def run_bounded(argv: list[str], timeout: float) -> tuple[int, str] | None:
    """Run ``argv`` for at most ``timeout`` seconds. On timeout, ``SIGKILL`` and reap."""
    if timeout <= 0:
        return None
    try:
        child = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
    except OSError:
        return None
    try:
        out, _ = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
        return None
    return child.returncode, out.decode(errors="replace")


def _linux_flock_holders(path: Path, locks_text: str | None = None) -> set[int] | None:
    """Pids holding an ``flock`` on ``path`` per ``/proc/locks``, or ``None`` if unreadable.

    ``/proc/locks`` prints ``MAJOR:MINOR:INODE`` with major and minor in hex.
    Lines with ``->`` are waiters, not holders.
    """
    try:
        st = path.stat()
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    try:
        text = locks_text if locks_text is not None else Path("/proc/locks").read_text()
    except OSError:
        return None
    want = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    holders: set[int] = set()
    for line in text.splitlines():
        fields = line.split()
        if "->" in fields or len(fields) < 6 or fields[1] != "FLOCK":
            continue
        try:
            major, minor, inode = fields[5].split(":")
            key = (int(major, 16), int(minor, 16), int(inode))
            pid = int(fields[4])
        except ValueError:
            continue
        if key == want:
            holders.add(pid)
    return holders


# Darwin's struct flock: {off_t l_start; off_t l_len; pid_t l_pid; short l_type;
# short l_whence}. Its F_UNLCK is 2 and F_WRLCK 3.
_DARWIN_FLOCK = "qqihh"

FcntlFn = Callable[[int, int, bytes], bytes]
"""``fcntl.fcntl`` for ``F_GETLK``. Replaced in tests, which run on Linux, whose
``struct flock`` has another layout."""


def _darwin_flock_held(path: Path, fcntl_fn: FcntlFn | None = None) -> bool | None:
    """Whether any process holds a lock on ``path``, by ``fcntl(F_GETLK)``, which asks
    whether a write lock would conflict without taking one. ``None`` if it cannot
    answer. On Darwin it sees an ``flock`` lock as a write lock with pid -1, so it
    says *that* the file is locked, never by whom (measured, findings.md Test 22).
    The file is closed before this returns, so a later ``lsof`` does not list this
    process among its openers."""
    import fcntl

    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        req = struct.pack(_DARWIN_FLOCK, 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        res = (fcntl_fn or fcntl.fcntl)(fd, fcntl.F_GETLK, req)
        kind = struct.unpack(_DARWIN_FLOCK, res)[3]
    except (OSError, struct.error):
        return None
    finally:
        os.close(fd)
    return kind != fcntl.F_UNLCK


def _darwin_openers(
    paths: list[Path], timeout: float, run: RunFn | None
) -> dict[str, set[int]] | None:
    """Per named file, the pids that have it open, from one ``lsof -F pfn -- <paths>``.
    Keyed by the path as given and as resolved, since ``lsof`` may print either.
    No ``-b``: with it, macOS's ``lsof`` cannot stat a named file (Test 21). ``lsof``
    exits 1 when any named file is open by nobody and still lists the open ones."""
    result = (run or run_bounded)(["lsof", "-F", "pfn", "--", *map(str, paths)], timeout)
    if result is None:
        return None
    rc, out = result
    if rc not in (0, 1):
        return None
    names = {str(p): str(p) for p in paths}
    names.update({os.path.realpath(p): str(p) for p in paths})
    openers: dict[str, set[int]] = {str(p): set() for p in paths}
    pid: int | None = None
    for line in out.splitlines():
        if not line or line[0] not in "pfn":
            return None  # output that does not parse cannot answer
        if line[0] == "p":
            if not line[1:].isdecimal():
                return None
            pid = int(line[1:])
        elif line[0] == "n" and pid is not None and line[1:] in names:
            openers[names[line[1:]]].add(pid)
    return openers


def _darwin_lock_holders(
    path: Path, timeout: float, run: RunFn | None, fcntl_fn: FcntlFn | None = None
) -> set[int] | None:
    """The holder of a lock on ``path``: ``F_GETLK`` says it is locked, and ``lsof``
    names the one process that has it open (owner decision, #171). Locked with any
    other number of openers cannot say whose lock it is, so it cannot answer."""
    held = _darwin_flock_held(path, fcntl_fn)
    if held is None:
        return None
    if not held:
        return set()
    openers = _darwin_openers([path], timeout, run)
    if openers is None:
        return None
    who = openers[str(path)]
    return who if len(who) == 1 else None


def lock_holders(
    path: Path,
    *,
    timeout: float,
    platform: Platform | None = None,
    run: RunFn | None = None,
    locks_text: str | None = None,
    fcntl_fn: FcntlFn | None = None,
) -> set[int] | None:
    """The ``lock_table`` check: pids holding a lock on ``path``, or ``None`` if unreadable."""
    platform = platform or current_platform()
    if platform == "linux":
        return _linux_flock_holders(path, locks_text)
    if platform == "darwin":
        return _darwin_lock_holders(path, timeout, run, fcntl_fn)
    return None


def holds_presence(
    pid: int,
    conversation_id: str,
    *,
    timeout: float,
    platform: Platform | None = None,
    run: RunFn | None = None,
) -> bool | None:
    """Whether ``pid`` holds ``conversation_id``'s presence lock; ``None`` if unreadable."""
    holders = lock_holders(
        presence_lock(conversation_id), timeout=timeout, platform=platform, run=run
    )
    return None if holders is None else pid in holders


# ---------------------------------------------------------------- ports


_LOOPBACK_V4 = "0100007F"
_LOOPBACK_V6 = "00000000000000000000000001000000"
_TCP_LISTEN = "0A"


def _linux_listen_ports(pid: int) -> list[int] | None:
    """Loopback TCP ports ``pid`` listens on: its socket inodes in ``/proc/<pid>/fd``
    matched against the ``LISTEN`` rows of ``/proc/<pid>/net/tcp`` and ``tcp6``."""
    try:
        inodes: set[str] = set()
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
        ports: set[int] = set()
        for table in ("tcp", "tcp6"):
            for line in Path(f"/proc/{pid}/net/{table}").read_text().splitlines()[1:]:
                f = line.split()
                if len(f) < 10 or f[3] != _TCP_LISTEN or f[9] not in inodes:
                    continue
                addr, _, port = f[1].partition(":")
                if addr in (_LOOPBACK_V4, _LOOPBACK_V6):
                    ports.add(int(port, 16))
    except OSError:
        return None
    return sorted(ports)


def _darwin_listen_ports(pid: int, timeout: float, run: RunFn | None) -> list[int] | None:
    """``lsof -b -nP -a -p <pid> -iTCP -sTCP:LISTEN -Fn``, keeping ``127.0.0.1`` and
    ``[::1]`` (measured on a macOS runner, findings.md Test 21)."""
    result = (run or run_bounded)(
        ["lsof", "-b", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], timeout
    )
    if result is None:
        return None
    rc, out = result
    if rc not in (0, 1):
        return None
    ports: set[int] = set()
    for line in out.splitlines():
        if not line.startswith("n"):
            continue
        host, _, port = line[1:].rpartition(":")
        if host in ("127.0.0.1", "[::1]") and port.isdecimal():
            ports.add(int(port))
    return sorted(ports)


def listen_ports(
    pid: int, *, timeout: float, platform: Platform | None = None, run: RunFn | None = None
) -> list[int] | None:
    """The ``ports`` check: ``pid``'s loopback listening ports, or ``None`` if unreadable."""
    platform = platform or current_platform()
    if platform == "linux":
        return _linux_listen_ports(pid)
    if platform == "darwin":
        return _darwin_listen_ports(pid, timeout, run)
    return None


# ---------------------------------------------------------------- presence locks held


def presence_locks_held(
    pid: int,
    *,
    timeout: float,
    platform: Platform | None = None,
    run: RunFn | None = None,
    locks_text: str | None = None,
    fcntl_fn: FcntlFn | None = None,
) -> set[str] | None:
    """Every conversation whose presence lock ``pid`` holds, or ``None`` if unreadable.

    Linux: one read of ``/proc/locks`` against the inodes in the presence
    directory. macOS: ``F_GETLK`` on each lock file (in-process), then one
    ``lsof -F pfn`` over the locked ones, the ``lock_table`` rule for all of them
    at once: a locked file is ``pid``'s when ``pid`` has it open, and cannot
    answer when another process has it open too (#171). One process per cycle,
    as the waker's bound allows.
    """
    platform = platform or current_platform()
    directory = presence_dir()
    if platform == "linux":
        try:
            text = locks_text if locks_text is not None else Path("/proc/locks").read_text()
            names: dict[tuple[int, int, int], str] = {}
            if directory.is_dir():
                for entry in directory.iterdir():
                    if entry.suffix != ".lock":
                        continue
                    try:
                        st = entry.stat()
                    except FileNotFoundError:
                        continue
                    names[(os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)] = entry.stem
        except OSError:
            return None
        held: set[str] = set()
        for line in text.splitlines():
            f = line.split()
            if "->" in f or len(f) < 6 or f[1] != "FLOCK" or f[4] != str(pid):
                continue
            try:
                major, minor, inode = f[5].split(":")
                key = (int(major, 16), int(minor, 16), int(inode))
            except ValueError:
                continue
            if key in names:
                held.add(names[key])
        return held
    if platform == "darwin":
        try:
            files = sorted(directory.glob("*.lock")) if directory.is_dir() else []
        except OSError:
            return None
        locked: list[Path] = []
        for path in files:
            is_locked = _darwin_flock_held(path, fcntl_fn)
            if is_locked is None:
                return None
            if is_locked:
                locked.append(path)
        if not locked:
            return set()
        openers = _darwin_openers(locked, timeout, run)
        if openers is None:
            return None
        mine: set[str] = set()
        for path in locked:
            who = openers[str(path)]
            if pid not in who:
                continue  # another process's lock
            if len(who) > 1:
                return None  # whose lock it is cannot be told: blind (#171)
            mine.add(path.stem)
        return mine
    return None


# ---------------------------------------------------------------- self-tests


_FLOCK_CHILD = (
    "import fcntl, sys\n"
    "f = open(sys.argv[1])\n"
    "fcntl.flock(f, fcntl.LOCK_EX)\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"
)


def lock_table_selftest(
    workdir: Path, *, timeout: float = 3.0, platform: Platform | None = None
) -> str | None:
    """The ``lock_table`` self-test: ``None`` if it passes, else the reason.

    A child process takes an ``flock`` on a temporary file. The reader must
    report it held by that child, then not held once the child has released
    it. This catches a reader that answers wrongly instead of failing, such as
    an ``lsof`` that does not report ``flock`` locks at all (architecture.md,
    "The waker tests the lock reader at launch").
    """
    workdir.mkdir(parents=True, exist_ok=True)
    target = workdir / f"lock-selftest.{os.getpid()}"
    target.write_text("")
    child = None
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", _FLOCK_CHILD, str(target)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert child.stdout is not None and child.stdin is not None
        if child.stdout.readline().strip() != "held":
            return "the test child could not take its lock"
        held = lock_holders(target, timeout=timeout, platform=platform)
        if held is None:
            return "the lock table could not be read"
        if child.pid not in held:
            return f"the reader did not see the test child's lock (it saw {sorted(held)})"
        child.stdin.close()
        child.wait(timeout=timeout)
        after = lock_holders(target, timeout=timeout, platform=platform)
        if after is None:
            return "the lock table could not be read after release"
        if child.pid in after:
            return "the reader still saw the lock after the child released it"
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the self-test failed to run: {exc}"
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        target.unlink(missing_ok=True)
