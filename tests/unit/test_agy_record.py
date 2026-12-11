"""Antigravity session records, the waker overlay, and stale cleanup (#140)."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spanreed import agy_platform
from spanreed.agy_record import (
    WAKER_DEAD,
    AgyDir,
    AgyRecord,
    LockTimeout,
    last_msg_id,
    overlay_wake,
)
from spanreed.protocol import Agent, AgyRow
from spanreed.store import StateStore

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")


def make_record(pid: int, **fields: object) -> AgyRecord:
    base: dict[str, object] = {
        "pid": pid,
        "pid_start": agy_platform.start_time(pid),
        "agent_id": "agent-agy-x",
        "cwd": "/w",
        "started_at": datetime.now(UTC),
        "agy_path": "/usr/bin/agy",
        "agy_version": "1.5.28",
        "version_tested": True,
    }
    base.update(fields)
    return AgyRecord.model_validate(base)


def row(pid: int, wake: str = "on", agent_id: str = "agent-agy-x") -> Agent:
    return Agent(
        agent_id=agent_id,
        name="agy-x",
        working_dir="/w",
        pid=pid,
        last_seen=datetime.now(UTC),
        agy=AgyRow(wake=wake, note=None),
    )


def test_record_round_trips_and_token_is_owner_only(tmp_path: Path) -> None:
    d = AgyDir(tmp_path / "agy")
    rec = make_record(os.getpid())
    with d.lock(rec.pid, timeout=1):
        d.write(rec)
    assert d.read(rec.pid) == rec
    d.write_token(rec.pid, "ab" * 16)
    assert stat.S_IMODE(d.token_path(rec.pid).stat().st_mode) == 0o600
    assert stat.S_IMODE(d.path.stat().st_mode) == 0o700
    assert d.read_token(rec.pid) == "ab" * 16
    assert "abab" not in d.record_path(rec.pid).read_text()


def test_unparseable_record_reads_as_none(tmp_path: Path) -> None:
    d = AgyDir(tmp_path / "agy")
    d.ensure()
    d.record_path(5).write_text("{not json")
    assert d.read(5) is None


def test_lock_wait_is_bounded(tmp_path: Path) -> None:
    d = AgyDir(tmp_path / "agy")
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        # flock is per open file description, so a second open in another
        # thread contends exactly as another process would.
        with d.lock(7, timeout=1):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    try:
        with pytest.raises(LockTimeout), d.lock(7, timeout=0.1):
            pass
    finally:
        release.set()
        t.join()
    with d.lock(7, timeout=0.1):
        pass


@linux_only
def test_prune_deletes_only_definitely_exited_sessions(tmp_path: Path) -> None:
    d = AgyDir(tmp_path / "agy")
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    dead = make_record(child.pid)
    child.wait()
    live = make_record(os.getpid())
    unknown_start = make_record(os.getppid(), pid_start=None)
    for rec in (dead, live, unknown_start):
        with d.lock(rec.pid, timeout=1):
            d.write(rec)
        d.write_token(rec.pid, "t")
    d.log_path(dead.pid).write_text("log line\n")
    d.fast_path(dead.pid).write_text("1 2")
    d.write_read_marker(dead.pid, "msg-1")

    assert d.prune_stale() == [dead.pid]
    assert not d.read_marker_path(dead.pid).exists()
    assert not d.record_path(dead.pid).exists()
    assert not d.token_path(dead.pid).exists()
    assert not d.lock_path(dead.pid).exists()
    assert not d.fast_path(dead.pid).exists()
    assert d.log_path(dead.pid).exists(), "the log is kept"
    assert d.read(live.pid) is not None
    assert d.read(unknown_start.pid) is not None, "a liveness that cannot answer never deletes"


@linux_only
def test_prune_deletes_an_orphaned_token_only_for_a_gone_pid(tmp_path: Path) -> None:
    d = AgyDir(tmp_path / "agy")
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    d.write_token(child.pid, "t")
    d.write_token(os.getpid(), "t")
    assert d.prune_stale() == [child.pid]
    assert not d.token_path(child.pid).exists()
    assert d.token_path(os.getpid()).exists()


class TestOverlay:
    def test_missing_record_is_waker_dead(self, tmp_path: Path) -> None:
        out = overlay_wake(row(os.getpid()), AgyDir(tmp_path / "agy"))
        assert out.agy == AgyRow(wake=WAKER_DEAD, note="session record missing")

    def test_mirrored_row_is_left_to_its_synced_wake(self, tmp_path: Path) -> None:
        r = row(os.getpid(), agent_id="agent-agy-x@peer")
        assert overlay_wake(r, AgyDir(tmp_path / "agy")) is r

    def test_no_waker_recorded_is_waker_dead(self, tmp_path: Path) -> None:
        d = AgyDir(tmp_path / "agy")
        with d.lock(os.getpid(), timeout=1):
            d.write(make_record(os.getpid()))
        out = overlay_wake(row(os.getpid()), d)
        assert out.agy is not None and out.agy.wake == WAKER_DEAD

    @linux_only
    def test_live_waker_leaves_the_row(self, tmp_path: Path) -> None:
        d = AgyDir(tmp_path / "agy")
        waker = os.getppid()
        rec = make_record(
            os.getpid(), waker_pid=waker, waker_pid_start=agy_platform.start_time(waker)
        )
        with d.lock(rec.pid, timeout=1):
            d.write(rec)
        assert overlay_wake(row(os.getpid()), d).agy == AgyRow(wake="on")

    @linux_only
    def test_dead_or_zombie_waker_is_waker_dead(self, tmp_path: Path) -> None:
        d = AgyDir(tmp_path / "agy")
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        start = agy_platform.start_time(child.pid)
        rec = make_record(os.getpid(), waker_pid=child.pid, waker_pid_start=start)
        with d.lock(rec.pid, timeout=1):
            d.write(rec)
        try:
            for _ in range(200):
                info = agy_platform.proc_info(child.pid)
                if info is not None and info.zombie:
                    break
                threading.Event().wait(0.01)
            zombie = overlay_wake(row(os.getpid()), d).agy
            assert zombie is not None and zombie.wake == WAKER_DEAD
            assert zombie.note is not None and "zombie" in zombie.note
        finally:
            child.wait()
        dead = overlay_wake(row(os.getpid()), d).agy
        assert dead is not None and dead.wake == WAKER_DEAD

    def test_unreadable_waker_liveness_is_waker_dead(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        d = AgyDir(tmp_path / "agy")
        rec = make_record(os.getpid(), waker_pid=4242, waker_pid_start=9)
        with d.lock(rec.pid, timeout=1):
            d.write(rec)
        real = agy_platform.liveness

        def fake(pid: int | None, start: int | None, **kw: object) -> agy_platform.LivenessState:
            return "unknown" if pid == 4242 else real(pid, start)

        monkeypatch.setattr(agy_platform, "liveness", fake)
        out = overlay_wake(row(os.getpid()), d)
        assert out.agy == AgyRow(wake=WAKER_DEAD, note="waker liveness unreadable")

    def test_store_list_agents_applies_the_overlay(self, store: StateStore) -> None:
        store.register_agent(
            "agy-x", "/w", os.getpid(), "agent-agy-x", agy=AgyRow(wake="on", note=None)
        )
        (listed,) = store.list_agents()
        assert listed.agy is not None and listed.agy.wake == WAKER_DEAD


def test_last_msg_id(tmp_path: Path) -> None:
    inbox = tmp_path / "i.jsonl"
    assert last_msg_id(inbox) is None
    inbox.write_text("")
    assert last_msg_id(inbox) is None
    inbox.write_text('{"msg_id": "m1"}\n{"msg_id": "m2"}\n{"msg_id": "torn')
    assert last_msg_id(inbox) == "m2"
    inbox.write_text('{"msg_id": "m1"}\nnot json\n')
    assert last_msg_id(inbox) == "m1"
