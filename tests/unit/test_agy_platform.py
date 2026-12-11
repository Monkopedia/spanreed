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
    """``kinfo_proc`` from ``sysctl kern.proc.pid.<pid>`` (measured on a macOS runner, findings.md Tests 21-22)."""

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


def darwin_getlk(kind: int) -> agy_platform.FcntlFn:
    """A Darwin ``fcntl(F_GETLK)`` answering ``kind``: 3 (F_WRLCK) for a held lock,
    2 (F_UNLCK) for none. Measured for agy's presence lock: 3 with pid -1 (Test 22)."""

    def fcntl_fn(_fd: int, _cmd: int, req: bytes) -> bytes:
        start, length, _pid, _kind, whence = struct.unpack("qqihh", req)
        return struct.pack("qqihh", start, length, -1, kind, whence)

    return fcntl_fn


HELD, FREE = darwin_getlk(3), darwin_getlk(2)


def broken_getlk(_fd: int, _cmd: int, _req: bytes) -> bytes:
    raise OSError("EINVAL")


class TestDarwinLockTable:
    """F_GETLK says whether it is locked, ``lsof -F pfn`` who has it open (#171)."""

    def _holders(
        self,
        tmp_path: Path,
        result: tuple[int, str] | None,
        getlk: agy_platform.FcntlFn = HELD,
    ) -> set[int] | None:
        target = tmp_path / "c.lock"
        target.write_text("")
        seen: list[list[str]] = []

        def run(argv: list[str], timeout: float) -> tuple[int, str] | None:
            seen.append(argv)
            assert argv[:4] == ["lsof", "-F", "pfn", "--"] and timeout == 1.5
            return result

        return agy_platform.lock_holders(
            target, timeout=1.5, platform="darwin", run=run, fcntl_fn=getlk
        )

    def test_locked_with_one_opener_is_that_openers(self, tmp_path: Path) -> None:
        # The measured shape: agy (2151) the only opener, its lock field blank (Test 21).
        out = f"p2151\nf92\nn{tmp_path / 'c.lock'}\n"
        assert self._holders(tmp_path, (0, out)) == {2151}

    def test_unlocked_needs_no_lsof(self, tmp_path: Path) -> None:
        assert self._holders(tmp_path, None, getlk=FREE) == set()

    def test_locked_with_two_openers_cannot_answer(self, tmp_path: Path) -> None:
        target = tmp_path / "c.lock"
        out = f"p2151\nf92\nn{target}\np77\nf3\nn{target}\n"
        assert self._holders(tmp_path, (0, out)) is None

    def test_locked_with_no_opener_cannot_answer(self, tmp_path: Path) -> None:
        assert self._holders(tmp_path, (1, "")) is None

    def test_getlk_failing_cannot_answer(self, tmp_path: Path) -> None:
        assert self._holders(tmp_path, (0, ""), getlk=broken_getlk) is None

    def test_timeout_or_error_cannot_answer(self, tmp_path: Path) -> None:
        assert self._holders(tmp_path, None) is None
        assert self._holders(tmp_path, (2, "")) is None

    def test_a_missing_file_is_not_held(self, tmp_path: Path) -> None:
        got = agy_platform.lock_holders(
            tmp_path / "gone.lock", timeout=1, platform="darwin", fcntl_fn=HELD
        )
        assert got == set()


def test_run_bounded_kills_on_timeout() -> None:
    start = time.monotonic()
    assert agy_platform.run_bounded(["sleep", "5"], 0.2) is None
    assert time.monotonic() - start < 2
    assert agy_platform.run_bounded(["sh", "-c", "echo hi"], 2) == (0, "hi\n")


# ---------------------------------------------------------------- stage 3: the waker's reads

_FLOCKER = (
    "import fcntl,sys; f=open(sys.argv[1]); fcntl.flock(f, fcntl.LOCK_EX);"
    " print('held', flush=True); sys.stdin.read()"
)


@pytest.mark.skipif(sys.platform != "linux", reason="the /proc form")
def test_linux_listen_ports_finds_a_loopback_listener() -> None:
    import socket

    with socket.socket() as listener, socket.socket() as other:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        other.bind(("127.0.0.1", 0))  # bound, not listening
        port = listener.getsockname()[1]
        ports = agy_platform.listen_ports(os.getpid(), timeout=1)
        assert ports is not None and port in ports
        assert other.getsockname()[1] not in ports


def test_listen_ports_of_a_dead_pid_cannot_answer() -> None:
    assert agy_platform.listen_ports(2**22 + 1, timeout=1, platform="linux") is None


class TestDarwinPorts:
    """``lsof -b -nP -a -p <pid> -iTCP -sTCP:LISTEN -Fn`` (measured on a macOS runner, findings.md Tests 21-22)."""

    def _ports(self, result: tuple[int, str] | None) -> list[int] | None:
        def run(argv: list[str], timeout: float) -> tuple[int, str] | None:
            assert argv[:3] == ["lsof", "-b", "-nP"] and "-sTCP:LISTEN" in argv
            return result

        return agy_platform.listen_ports(42, timeout=3, platform="darwin", run=run)

    def test_loopback_only(self) -> None:
        out = "p42\nf9\nn127.0.0.1:5000\nf10\nn[::1]:6000\nf11\nn*:7000\nf12\nn10.0.0.2:8000\n"
        assert self._ports((0, out)) == [5000, 6000]

    def test_none_listening_is_an_empty_answer(self) -> None:
        assert self._ports((1, "")) == []

    def test_timeout_or_error_cannot_answer(self) -> None:
        assert self._ports(None) is None
        assert self._ports((2, "")) is None


@pytest.fixture
def presence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "presence"
    directory.mkdir()
    monkeypatch.setattr(agy_platform, "presence_dir", lambda: directory)
    return directory


@pytest.mark.skipif(sys.platform != "linux", reason="the /proc/locks form")
def test_linux_presence_locks_held_by_a_pid(presence: Path) -> None:
    for name in ("conv-a", "conv-b"):
        (presence / f"{name}.lock").write_text("")
    child = subprocess.Popen(
        [sys.executable, "-c", _FLOCKER, str(presence / "conv-a.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"
        assert agy_platform.presence_locks_held(child.pid, timeout=1) == {"conv-a"}
        assert agy_platform.presence_locks_held(os.getpid(), timeout=1) == set()
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait()
    assert agy_platform.presence_locks_held(child.pid, timeout=1) == set()


class TestDarwinPresenceLocks:
    """F_GETLK on each lock file, then one ``lsof -F pfn`` over the locked ones (#171)."""

    def _held(
        self,
        presence: Path,
        result: tuple[int, str] | None,
        pid: int = 42,
        locked: tuple[str, ...] = ("a", "b"),
    ) -> set[str] | None:
        for name in ("a", "b"):
            (presence / f"{name}.lock").write_text("")

        inodes = {(presence / f"{n}.lock").stat().st_ino: n for n in ("a", "b")}

        def getlk(fd: int, cmd: int, req: bytes) -> bytes:
            name = inodes[os.fstat(fd).st_ino]
            return (HELD if name in locked else FREE)(fd, cmd, req)

        def run(argv: list[str], timeout: float) -> tuple[int, str] | None:
            assert argv[:4] == ["lsof", "-F", "pfn", "--"]
            assert sorted(Path(p).stem for p in argv[4:]) == sorted(locked)
            return result

        return agy_platform.presence_locks_held(
            pid, timeout=3, platform="darwin", run=run, fcntl_fn=getlk
        )

    def test_a_locked_file_that_pid_alone_has_open_is_its(self, presence: Path) -> None:
        out = f"p42\nf5\nn{presence}/a.lock\np77\nf3\nn{presence}/b.lock\n"
        assert self._held(presence, (0, out)) == {"a"}

    def test_an_unlocked_file_is_not_held_even_if_open(self, presence: Path) -> None:
        out = f"p42\nf5\nn{presence}/a.lock\n"
        assert self._held(presence, (0, out), locked=("a",)) == {"a"}

    def test_another_opener_of_its_locked_file_is_blind(self, presence: Path) -> None:
        out = f"p42\nf5\nn{presence}/a.lock\np77\nf3\nn{presence}/a.lock\n"
        assert self._held(presence, (0, out)) is None

    def test_rc_1_with_output_is_an_answer(self, presence: Path) -> None:
        # Review 6290753146: one named file open by nobody makes lsof exit 1, and it
        # still lists the ones that are open.
        out = f"p42\nf5\nn{presence}/a.lock\n"
        assert self._held(presence, (1, out)) == {"a"}

    def test_output_that_does_not_parse_cannot_answer(self, presence: Path) -> None:
        assert self._held(presence, (0, "?unexpected\n")) is None
        assert self._held(presence, (1, "pnot-a-pid\n")) is None

    def test_timeout_or_error_cannot_answer(self, presence: Path) -> None:
        assert self._held(presence, None) is None
        assert self._held(presence, (2, "")) is None

    def test_nothing_locked_needs_no_lsof(self, presence: Path) -> None:
        assert self._held(presence, None, locked=()) == set()

    def test_no_lock_files_needs_no_lsof(self, presence: Path) -> None:
        def run(argv: list[str], timeout: float) -> tuple[int, str] | None:
            raise AssertionError("lsof was run")

        assert agy_platform.presence_locks_held(1, timeout=3, platform="darwin", run=run) == set()


def test_other_platforms_cannot_answer() -> None:
    assert agy_platform.presence_locks_held(1, timeout=1, platform="other") is None
    assert agy_platform.listen_ports(1, timeout=1, platform="other") is None


@pytest.mark.skipif(sys.platform != "linux", reason="the /proc/locks reader")
def test_lock_table_selftest_passes_on_linux(tmp_path: Path) -> None:
    assert agy_platform.lock_table_selftest(tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_lock_table_selftest_catches_a_reader_that_sees_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An lsof that does not report flock locks reads as "not held": the test must fail.
    def blind(path: Path, *, timeout: float, platform: object = None) -> set[int]:
        return set()

    monkeypatch.setattr(agy_platform, "lock_holders", blind)
    failure = agy_platform.lock_table_selftest(tmp_path)
    assert failure is not None and "did not see the test child's lock" in failure


def test_lock_table_selftest_reports_an_unreadable_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(path: Path, *, timeout: float, platform: object = None) -> None:
        return None

    monkeypatch.setattr(agy_platform, "lock_holders", unreadable)
    assert agy_platform.lock_table_selftest(tmp_path) == "the lock table could not be read"
