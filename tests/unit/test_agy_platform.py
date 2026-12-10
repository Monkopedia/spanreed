"""Platform reads for Antigravity sessions (``spanreed.agy_platform``).

Linux forms run for real. The macOS forms are fed ``kinfo_proc`` bytes built
from the documented layout, since there is no Mac to run them on.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import time

import pytest

from spanreed import agy_platform

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")


@linux_only
def test_own_process_is_alive_with_its_start_time() -> None:
    start = agy_platform.start_time(os.getpid())
    assert start is not None
    assert agy_platform.liveness(os.getpid(), start) == "alive"


@linux_only
def test_a_different_start_time_is_a_definite_dead() -> None:
    start = agy_platform.start_time(os.getpid())
    assert start is not None
    assert agy_platform.liveness(os.getpid(), start + 1) == "dead"


def test_no_such_process_is_dead() -> None:
    assert agy_platform.liveness(2**22 + 12345, 1, kill_says_exists=lambda _p: False) == "dead"


def test_pid_none_zero_and_one_are_dead() -> None:
    for pid in (None, 0, 1):
        assert agy_platform.liveness(pid, 5) == "dead"


@linux_only
def test_an_unreaped_child_reads_as_a_zombie() -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    start = agy_platform.start_time(child.pid)
    assert start is not None
    try:
        for _ in range(200):
            info = agy_platform.proc_info(child.pid)
            if info is not None and info.zombie:
                break
            time.sleep(0.01)
        assert agy_platform.liveness(child.pid, start) == "zombie"
    finally:
        child.wait()
    assert agy_platform.liveness(child.pid, start) == "dead"


def test_a_read_that_cannot_answer_is_unknown_never_dead() -> None:
    state = agy_platform.liveness(4242, 7, platform="other", kill_says_exists=lambda _p: True)
    assert state == "unknown"


def test_no_recorded_start_cannot_be_definite() -> None:
    state = agy_platform.liveness(
        4242,
        None,
        platform="darwin",
        sysctl=lambda pid: _kinfo(pid, 1, 2, 2),
        kill_says_exists=lambda _p: True,
    )
    assert state == "unknown"


def _kinfo(pid: int, sec: int, usec: int, p_stat: int) -> bytes:
    raw = bytearray(648)
    struct.pack_into("<qi", raw, 0, sec, usec)
    struct.pack_into("<b", raw, 36, p_stat)
    struct.pack_into("<i", raw, 40, pid)
    return bytes(raw)


class TestDarwinForm:
    """``kinfo_proc`` from ``sysctl kern.proc.pid.<pid>`` (designed, not measured)."""

    def test_start_time_is_microseconds_since_the_epoch(self) -> None:
        start = agy_platform.start_time(
            4242, platform="darwin", sysctl=lambda pid: _kinfo(pid, 1_700_000_000, 250, 2)
        )
        assert start == 1_700_000_000_000_250

    def test_szomb_is_a_zombie(self) -> None:
        start = 1_700_000_000_000_250
        state = agy_platform.liveness(
            4242,
            start,
            platform="darwin",
            sysctl=lambda pid: _kinfo(pid, 1_700_000_000, 250, 5),
            kill_says_exists=lambda _p: True,
        )
        assert state == "zombie"

    def test_matching_start_is_alive(self) -> None:
        state = agy_platform.liveness(
            4242,
            1_000_001,
            platform="darwin",
            sysctl=lambda pid: _kinfo(pid, 1, 1, 2),
            kill_says_exists=lambda _p: True,
        )
        assert state == "alive"

    def test_no_entry_while_kill_says_it_exists_is_unknown(self) -> None:
        state = agy_platform.liveness(
            4242, 5, platform="darwin", sysctl=lambda _pid: b"", kill_says_exists=lambda _p: True
        )
        assert state == "unknown"

    def test_a_failed_call_is_unknown(self) -> None:
        state = agy_platform.liveness(
            4242, 5, platform="darwin", sysctl=lambda _pid: None, kill_says_exists=lambda _p: True
        )
        assert state == "unknown"

    def test_an_entry_for_another_pid_is_not_trusted(self) -> None:
        assert (
            agy_platform.proc_info(4242, platform="darwin", sysctl=lambda _p: _kinfo(99, 1, 1, 2))
            is None
        )


def test_stat_form_per_platform() -> None:
    assert agy_platform.stat_form("linux") == "gnu"
    assert agy_platform.stat_form("darwin") == "bsd"
    assert agy_platform.stat_form("other") is None
