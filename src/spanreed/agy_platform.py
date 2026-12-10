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
import sys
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
