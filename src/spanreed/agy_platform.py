"""Platform reads for Antigravity sessions: Linux (``/proc``) and macOS (``sysctl``).

``docs/architecture.md``, "Linux and macOS", names each check and its two forms.
The Linux forms are measured. The macOS forms are designed from documented
behaviour and **not measured**, so each fails safe: a read that cannot answer
says so (``unknown``), and callers never turn that into a live state or a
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
# sizeof(struct kinfo_proc) is 648. Not measured: there is no Mac to run this on.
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
    read cannot answer, including on any other platform.
    """
    platform = platform or current_platform()
    if pid <= 1:
        return None
    if platform == "linux":
        return _linux_proc_info(pid)
    if platform == "darwin":
        return _darwin_proc_info(pid, sysctl)
    return None


def start_time(
    pid: int, *, platform: Platform | None = None, sysctl: SysctlFn | None = None
) -> int | None:
    """``pid``'s start time in this platform's form, or ``None`` if it cannot be read.

    The one form for writing and for comparing ``pid_start``, ``waker_pid_start``
    and the hook's own start (architecture.md, "One start-time form per platform").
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


def _darwin_lock_holders(path: Path, timeout: float, run: RunFn | None) -> set[int] | None:
    """Pids with a lock on ``path`` per ``lsof -b -F pfl`` (designed, not measured).

    ``lsof`` exits 1 with no output when nothing has the file open: that is an
    answer (no holder), not a failure. ``-b`` avoids kernel calls that can block.
    """
    if not path.exists():
        return set()
    result = (run or run_bounded)(["lsof", "-b", "-F", "pfl", "--", str(path)], timeout)
    if result is None:
        return None
    rc, out = result
    if rc not in (0, 1) or (rc == 1 and out.strip()):
        return None
    holders: set[int] = set()
    pid: int | None = None
    for line in out.splitlines():
        if line.startswith("p"):
            try:
                pid = int(line[1:])
            except ValueError:
                return None
        elif line.startswith("l") and pid is not None and line[1:].strip() not in ("",):
            holders.add(pid)
    return holders


def lock_holders(
    path: Path,
    *,
    timeout: float,
    platform: Platform | None = None,
    run: RunFn | None = None,
    locks_text: str | None = None,
) -> set[int] | None:
    """The ``lock_table`` check: pids holding a lock on ``path``, or ``None`` if unreadable."""
    platform = platform or current_platform()
    if platform == "linux":
        return _linux_flock_holders(path, locks_text)
    if platform == "darwin":
        return _darwin_lock_holders(path, timeout, run)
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
