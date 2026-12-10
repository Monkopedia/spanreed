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
from pathlib import Path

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


@linux_only
def test_process_age_of_self_is_small_and_positive() -> None:
    age = agy_platform.process_age(os.getpid())
    assert age is not None and 0 <= age < 3600


@linux_only
def test_linux_lock_table_reports_a_child_flock_then_its_release(tmp_path: Path) -> None:
    target = tmp_path / "conv.lock"
    target.write_text("")
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys,time; f=open(sys.argv[1]); fcntl.flock(f, fcntl.LOCK_EX);"
            " print('held', flush=True); sys.stdin.read()",
            str(target),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"
        assert agy_platform.lock_holders(target, timeout=1) == {child.pid}
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait()
    assert agy_platform.lock_holders(target, timeout=1) == set()


def test_linux_lock_table_parsing_skips_waiters(tmp_path: Path) -> None:
    target = tmp_path / "c.lock"
    target.write_text("")
    st = target.stat()
    dev = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    text = (
        f"1: FLOCK  ADVISORY  WRITE 4242 {dev} 0 EOF\n"
        f"1: -> FLOCK  ADVISORY  WRITE 5151 {dev} 0 EOF\n"
        f"2: POSIX  ADVISORY  WRITE 6161 {dev} 0 EOF\n"
    )
    assert agy_platform.lock_holders(target, timeout=1, platform="linux", locks_text=text) == {4242}


def test_a_missing_lock_file_has_no_holder(tmp_path: Path) -> None:
    assert agy_platform.lock_holders(tmp_path / "none", timeout=1, platform="linux") == set()


class TestDarwinLockTable:
    """``lsof -b -F pfl`` (designed, not measured)."""

    def _holders(self, tmp_path: Path, result: tuple[int, str] | None) -> set[int] | None:
        target = tmp_path / "c.lock"
        target.write_text("")
        seen: list[list[str]] = []

        def run(argv: list[str], timeout: float) -> tuple[int, str] | None:
            seen.append(argv)
            assert timeout == 1.5
            return result

        out = agy_platform.lock_holders(target, timeout=1.5, platform="darwin", run=run)
        assert seen[0][:3] == ["lsof", "-b", "-F"]
        return out

    def test_a_lock_field_is_a_holder(self, tmp_path: Path) -> None:
        out = "p4242\nf5\nlW\np5151\nf3\nl \n"
        assert self._holders(tmp_path, (0, out)) == {4242}

    def test_not_open_by_anyone_is_an_answer(self, tmp_path: Path) -> None:
        assert self._holders(tmp_path, (1, "")) == set()

    def test_timeout_or_error_cannot_answer(self, tmp_path: Path) -> None:
        assert self._holders(tmp_path, None) is None
        assert self._holders(tmp_path, (2, "")) is None


def test_run_bounded_kills_on_timeout() -> None:
    start = time.monotonic()
    assert agy_platform.run_bounded(["sleep", "5"], 0.2) is None
    assert time.monotonic() - start < 2
    assert agy_platform.run_bounded(["sh", "-c", "echo hi"], 2) == (0, "hi\n")
