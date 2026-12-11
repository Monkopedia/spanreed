"""``spanreed agy``: the launcher before the waker (#140, stage 1)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import pytest

from spanreed import agy_launcher, agy_platform, cli
from spanreed.agy_launcher import (
    TOKEN_ENV,
    LaunchRefused,
    VersionCheck,
    check_version,
    default_name,
    prepare,
)
from spanreed.identity import derive_agent_identity, session_agent_identity
from spanreed.protocol import AgyRow
from spanreed.store import StateStore

TESTED = VersionCheck("1.5.28", True, None)


def which_agy(_name: str) -> str:
    return "/opt/bin/agy"


def no_agy(_name: str) -> None:
    return None


def version_is_tested(_path: str) -> VersionCheck:
    return TESTED


def no_refusal(*_args: object) -> None:
    return None


def _prepare(store: StateStore, tmp_path: Path, **kw: object) -> agy_launcher.Prepared:
    cwd = tmp_path / "my-repo"
    cwd.mkdir(exist_ok=True)
    args: dict[str, object] = {
        "name": None,
        "agy_args": ["--conversation", "c1"],
        "cwd": cwd,
        "environ": {"PATH": "/usr/bin", "HOME": "/h"},
        "which": which_agy,
        "version_check": version_is_tested,
    }
    args.update(kw)
    return prepare(store, **args)  # type: ignore[arg-type]


def test_missing_agy_is_refused(store: StateStore, tmp_path: Path) -> None:
    with pytest.raises(LaunchRefused, match="not on PATH"):
        _prepare(store, tmp_path, which=no_agy)
    assert store.list_agents(include_stale=True) == []


def test_default_name_is_agy_basename_never_the_cwd_hash(tmp_path: Path) -> None:
    assert default_name(tmp_path / "spanreed") == "agy-spanreed"


def test_prepare_registers_writes_record_and_token_and_env(
    store: StateStore, tmp_path: Path
) -> None:
    prepared = _prepare(store, tmp_path)
    pid = os.getpid()
    rec = prepared.record
    assert rec.agent_id == "agent-agy-my-repo"
    assert rec.pid == pid
    assert rec.wake == "starting"
    assert rec.version_tested is True and rec.agy_version == "1.5.28"
    assert rec.announced_through is None
    assert rec.notice_pending is None and rec.inbox_size_seen is None
    assert store.agy.read(pid) == rec

    token = store.agy.read_token(pid)
    assert token is not None and len(token) == 32
    int(token, 16)
    assert prepared.env["ANTIGRAVITY_SERVER_CSRF_TOKEN"] == token
    assert prepared.env["SPANREED_AGY_SESSION"] == str(pid)
    assert "SPANREED_AGENT_NAME" not in prepared.env
    assert token not in " ".join(prepared.argv), "the token is never on the command line"
    assert prepared.argv == ["/opt/bin/agy", "--conversation", "c1"]
    assert token not in store.agy.record_path(pid).read_text()

    (r,) = store.list_agents(include_stale=True)
    assert r.agent_id == "agent-agy-my-repo" and r.name == "agy-my-repo"
    assert r.pid == pid
    assert r.agy is not None and r.agy.wake in ("starting", "waker_dead")


def test_marker_is_the_inbox_last_line_before_the_row(store: StateStore, tmp_path: Path) -> None:
    inbox = store.inbox_path("agent-agy-my-repo")
    inbox.write_text(
        json.dumps(
            {
                "msg_id": "m-old",
                "from_agent": "a",
                "to_agent": "agent-agy-my-repo",
                "body": "b",
                "ts": datetime.now(UTC).isoformat(),
            }
        )
        + "\n"
    )
    prepared = _prepare(store, tmp_path)
    assert prepared.record.announced_through == "m-old"
    # Pre-launch mail was never announced, so it is never re-announced (G19).
    assert prepared.record.reannounce_checked == "m-old"


def test_untested_version_warns_and_continues(store: StateStore, tmp_path: Path) -> None:
    warning = "spanreed agy: WARNING: agy 9.9 is not a version"

    def untested(_path: str) -> VersionCheck:
        return VersionCheck("9.9", False, warning)

    prepared = _prepare(store, tmp_path, version_check=untested)
    assert prepared.warning == warning
    assert prepared.record.version_tested is False


def test_check_version_reads_the_bare_version() -> None:
    def run(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, stdout="1.5.28\n", stderr="")

    assert check_version("/a", run=run) == VersionCheck("1.5.28", True, None)

    def run_29(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, stdout="1.5.29\n", stderr="")

    # 1.5.29 passed the full live suite on Linux and macOS (findings.md, Test 23).
    assert check_version("/a", run=run_29) == VersionCheck("1.5.29", True, None)

    def run_new(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, stdout="2.0.1\n", stderr="")

    out = check_version("/a", run=run_new)
    assert out.version == "2.0.1" and not out.tested
    assert out.warning is not None and "2.0.1" in out.warning and "1.5.28, 1.5.29" in out.warning

    def run_fails(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("agy", 10)

    out = check_version("/a", run=run_fails)
    assert out.version is None and not out.tested and out.warning is not None


def test_live_holder_is_refused_naming_its_pid(store: StateStore, tmp_path: Path) -> None:
    holder = os.getppid()
    store.register_agent("agy-my-repo", "/x", holder, "agent-agy-my-repo")
    with pytest.raises(LaunchRefused, match=f"pid {holder}"):
        _prepare(store, tmp_path)
    assert store.agy.pids() == []


def test_stale_holder_does_not_block(store: StateStore, tmp_path: Path) -> None:
    child = subprocess.Popen(["true"])
    child.wait()
    store.register_agent("old", "/x", child.pid, "agent-agy-my-repo")
    prepared = _prepare(store, tmp_path)
    (r,) = store.list_agents(include_stale=True)
    assert r.pid == prepared.record.pid
    assert r.agy is not None


def test_race_inside_the_registry_lock_cleans_up(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agy_launcher, "_live_holder_refusal", no_refusal)
    store.register_agent("agy-my-repo", "/x", os.getppid(), "agent-agy-my-repo")
    with pytest.raises(LaunchRefused, match="taken while this launch"):
        _prepare(store, tmp_path)
    assert store.agy.pids() == []
    assert not store.agy.token_path(os.getpid()).exists()


def test_a_failed_record_write_leaves_no_token(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_record: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(store.agy, "write", fail)
    with pytest.raises(OSError):
        _prepare(store, tmp_path)
    assert not store.agy.token_path(os.getpid()).exists()


def test_bad_name_is_refused(store: StateStore, tmp_path: Path) -> None:
    with pytest.raises(LaunchRefused, match="--name"):
        _prepare(store, tmp_path, name="has space")


def test_run_execs_agy_with_the_environment(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agy_launcher.shutil, "which", which_agy)
    monkeypatch.setattr(agy_launcher, "check_version", version_is_tested)
    calls: list[tuple[str, list[str], dict[str, str]]] = []

    class Exec(Exception):
        pass

    def execve(path: str, argv: list[str], env: dict[str, str]) -> NoReturn:
        calls.append((path, argv, env))
        raise Exec

    spawned: list[tuple[int, dict[str, str]]] = []

    def spawn(pid: int, environ: Mapping[str, str]) -> int:
        spawned.append((pid, dict(environ)))
        return os.getpid()  # a live pid, so its start time can be recorded

    err = io.StringIO()
    with pytest.raises(Exec):
        agy_launcher.run(
            name="w", agy_args=["-c"], store=store, stderr=err, execve=execve, spawn=spawn
        )
    ((path, argv, env),) = calls
    assert path == "/opt/bin/agy" and argv == ["/opt/bin/agy", "-c"]
    assert env["SPANREED_AGY_SESSION"] == str(os.getpid())
    assert "agent-w registered" in err.getvalue() and "its waker is pid" in err.getvalue()
    ((pid, _env),) = spawned
    assert pid == os.getpid()
    record = store.agy.read(pid)
    assert record is not None and record.waker_pid == os.getpid()
    assert record.waker_pid_start == agy_platform.start_time(os.getpid())
    # Every notice points at this file, so the launch writes it.
    assert (store.root / "disposition-policy.md").read_text().startswith("# Spanreed bus")


def test_run_still_execs_agy_when_the_waker_cannot_start(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agy_launcher.shutil, "which", which_agy)
    monkeypatch.setattr(agy_launcher, "check_version", version_is_tested)

    class Exec(Exception):
        pass

    def execve(path: str, argv: list[str], env: dict[str, str]) -> NoReturn:
        raise Exec

    def spawn(pid: int, environ: Mapping[str, str]) -> int:
        raise OSError("fork failed")

    err = io.StringIO()
    with pytest.raises(Exec):
        agy_launcher.run(name="w", agy_args=[], store=store, stderr=err, execve=execve, spawn=spawn)
    assert "its waker did NOT start (fork failed)" in err.getvalue()
    (agent,) = store.list_agents()
    assert agent.agy is not None and agent.agy.wake == "waker_dead"


def test_run_refuses_before_registering_when_the_policy_cannot_be_written(
    store: StateStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agy_launcher.shutil, "which", which_agy)
    monkeypatch.setattr(agy_launcher, "check_version", version_is_tested)
    from spanreed import cli

    def fail(*_a: object, **_k: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(cli, "write_private_text", fail)

    def execve(path: str, argv: list[str], env: dict[str, str]) -> NoReturn:
        raise AssertionError("agy must not start")

    def spawn(pid: int, environ: Mapping[str, str]) -> int:
        raise AssertionError("no waker either")

    err = io.StringIO()
    code = agy_launcher.run(
        name="w", agy_args=[], store=store, stderr=err, execve=execve, spawn=spawn
    )
    assert code == 1 and "cannot write the disposition policy file" in err.getvalue()
    assert store.list_agents() == [] and store.agy.read(os.getpid()) is None


# pytest runs threads; the launcher does not. The forked child only calls setsid,
# fork, dup2 and execve, which is safe either way.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_spawn_waker_double_forks_away_from_this_process(state_root: Path) -> None:
    # The waker must not be this process's child (so agy, after the exec, never has
    # to reap it), and it must not carry the token in its environment.
    missing_pid = 2**22 + 7  # no record: the waker logs why and exits
    env = {**os.environ, "SPANREED_STATE_ROOT": str(state_root), TOKEN_ENV: "secret"}
    waker = agy_launcher.spawn_waker(missing_pid, env)
    assert waker > 0
    with pytest.raises(ChildProcessError):
        os.waitpid(waker, os.WNOHANG)
    log = state_root / "agy" / f"{missing_pid}.log"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and "is missing" not in (
        log.read_text() if log.exists() else ""
    ):
        time.sleep(0.05)
    assert "is missing" in log.read_text()
    assert "secret" not in log.read_text()


def test_cli_refusal_exits_1(
    state_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
    monkeypatch.setattr(agy_launcher.shutil, "which", no_agy)
    assert cli.main(["agy", "--name", "w", "--", "-c"]) == 1
    assert "not on PATH" in capsys.readouterr().err


class TestIdentity:
    """``SPANREED_AGY_SESSION`` counts only for a child of that session (G12)."""

    def _session(self, state_root: Path, monkeypatch: pytest.MonkeyPatch, pid: int) -> None:
        monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
        store = StateStore(state_root)
        from tests.unit.test_agy_record import make_record

        with store.agy.lock(pid, timeout=1):
            store.agy.write(make_record(pid, agent_id="agent-agy-w"))
        monkeypatch.setenv("SPANREED_AGY_SESSION", str(pid))
        monkeypatch.setenv("SPANREED_AGENT_NAME", "inherited")

    def test_parent_with_a_record_names_the_session(
        self, state_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._session(state_root, monkeypatch, os.getppid())
        assert derive_agent_identity() == ("agent-agy-w", "agy-w")
        assert session_agent_identity() == ("agent-agy-w", "agy-w", None)

    def test_not_the_parent_is_ignored(
        self, state_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._session(state_root, monkeypatch, os.getpid())
        assert derive_agent_identity() == ("agent-inherited", "inherited")

    def test_a_recycled_start_time_is_ignored(
        self, state_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from spanreed import agy_platform
        from tests.unit.test_agy_record import make_record

        monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
        parent = os.getppid()
        start = agy_platform.start_time(parent)
        assert start is not None
        store = StateStore(state_root)
        with store.agy.lock(parent, timeout=1):
            store.agy.write(make_record(parent, agent_id="agent-agy-w", pid_start=start + 1))
        monkeypatch.setenv("SPANREED_AGY_SESSION", str(parent))
        monkeypatch.setenv("SPANREED_AGENT_NAME", "inherited")
        assert derive_agent_identity() == ("agent-inherited", "inherited")

    def test_no_record_is_ignored(self, state_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
        monkeypatch.setenv("SPANREED_AGY_SESSION", str(os.getppid()))
        monkeypatch.delenv("SPANREED_AGENT_NAME", raising=False)
        monkeypatch.chdir(state_root)
        assert derive_agent_identity()[0].startswith("agent-")
        assert derive_agent_identity()[0] != "agent-agy-w"

    def test_garbage_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for value in ("", "x", "-1", "0", "1"):
            monkeypatch.setenv("SPANREED_AGY_SESSION", value)
            monkeypatch.setenv("SPANREED_AGENT_NAME", "n")
            assert derive_agent_identity() == ("agent-n", "n")


class TestVerdict:
    def _row(self, store: StateStore, wake: str) -> None:
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w", agy=AgyRow(wake=wake))
        # A live waker (our parent) so the overlay leaves the stored wake.
        from spanreed import agy_platform
        from tests.unit.test_agy_record import make_record

        waker = os.getppid()
        rec = make_record(
            os.getpid(),
            agent_id="agent-agy-w",
            waker_pid=waker,
            waker_pid_start=agy_platform.start_time(waker),
        )
        with store.agy.lock(rec.pid, timeout=1):
            store.agy.write(rec)

    @pytest.mark.parametrize("wake", ["on", "on_untested"])
    def test_live_wakes(self, store: StateStore, wake: str) -> None:
        self._row(store, wake)
        live, text = store.delivery_verdict("agent-agy-w")
        assert live, text
        assert "Antigravity" in text

    @pytest.mark.parametrize(
        "wake",
        ["starting", "no_conversation", "held", "blind", "stalled", "off", "a-future-state"],
    )
    def test_every_other_wake_is_not_live(self, store: StateStore, wake: str) -> None:
        self._row(store, wake)
        live, text = store.delivery_verdict("agent-agy-w")
        assert not live
        assert wake.upper() in text and "next turn" in text

    def test_dead_waker_is_not_live(self, store: StateStore) -> None:
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w", agy=AgyRow(wake="on"))
        live, text = store.delivery_verdict("agent-agy-w")
        assert not live and "WAKER_DEAD" in text

    def test_same_pid_reregister_without_agy_keeps_the_field(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The session's own MCP register_agent must not make it read as a live Claude."""
        from spanreed import mcp_server

        monkeypatch.setenv("SPANREED_STATE_ROOT", str(store.root))
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w", agy=AgyRow(wake="starting"))
        mcp_server.register_agent(
            name="agy-w", working_dir="/w", pid=os.getpid(), agent_id="agent-agy-w"
        )
        (r,) = store.list_agents()
        assert r.agy is not None
        live, text = store.delivery_verdict("agent-agy-w")
        assert not live and "NOT WOKEN" in text

    def test_a_takeover_by_another_pid_clears_the_field(self, store: StateStore) -> None:
        store.register_agent("agy-w", "/w", os.getppid(), "agent-agy-w", agy=AgyRow(wake="on"))
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w")
        (r,) = store.list_agents()
        assert r.agy is None

    def test_the_waker_writes_wake_onto_its_own_row(self, store: StateStore) -> None:
        start = agy_platform.start_time(os.getpid())
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w", agy=AgyRow(wake="on"))
        assert store.set_agy_wake("agent-agy-w", os.getpid(), start, AgyRow(wake="held", note="n"))
        doc = (store.root / "registry.json").read_text()
        assert '"held"' in doc

    def test_the_waker_leaves_a_taken_over_row_alone(self, store: StateStore) -> None:
        start = agy_platform.start_time(os.getpid())
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w")  # no agy field
        assert not store.set_agy_wake("agent-agy-w", os.getpid(), start, AgyRow(wake="on"))
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w", agy=AgyRow(wake="on"))
        assert not store.set_agy_wake("agent-agy-w", os.getppid(), start, AgyRow(wake="off"))
        assert not store.set_agy_wake(
            "agent-agy-w", os.getpid(), (start or 0) + 1, AgyRow(wake="off")
        )
        assert '"off"' not in (store.root / "registry.json").read_text()

    def test_a_recycled_pid_clears_the_field(self, store: StateStore) -> None:
        """Same pid, different start time: another process, so not the session's own row."""
        from spanreed.store import _RegistryDoc  # pyright: ignore[reportPrivateUsage]

        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w", agy=AgyRow(wake="on"))
        path = store.root / "registry.json"
        doc = _RegistryDoc.model_validate_json(path.read_text())
        doc.agents[0].pid_start = (doc.agents[0].pid_start or 0) + 1
        path.write_text(doc.model_dump_json())
        store.register_agent("agy-w", "/w", os.getpid(), "agent-agy-w")
        (r,) = store.list_agents()
        assert r.agy is None


class TestMirrored:
    """A peer's agy row: its synced ``agy.wake`` decides, with the sync's age."""

    def _mirror(self, store: StateStore, wake: str) -> None:
        from spanreed import store as store_module
        from spanreed.protocol import Agent
        from tests.unit.test_store import _peer_link  # pyright: ignore[reportPrivateUsage]

        store.write_peer_link(_peer_link("adolin", last_registry_at=datetime.now(UTC)))
        store.sync_remote_agents(
            "adolin",
            [
                Agent(
                    agent_id="agent-agy-w",
                    name="agy-w",
                    working_dir="/w",
                    pid=77,
                    last_seen=datetime.now(UTC),
                    agy=AgyRow(wake=wake, note="why"),
                )
            ],
            os.getpid(),
            store_module.pid_start_time(os.getpid()),
        )

    def test_sync_carries_the_field_and_no_overlay_applies(self, store: StateStore) -> None:
        self._mirror(store, "on")
        (r,) = store.list_agents()
        assert r.agent_id == "agent-agy-w@adolin"
        assert r.agy == AgyRow(wake="on", note="why")
        live, _ = store.delivery_verdict("agent-agy-w@adolin")
        assert live

    def test_a_mirrored_off_is_not_live_and_says_how_old(self, store: StateStore) -> None:
        self._mirror(store, "off")
        live, text = store.delivery_verdict("agent-agy-w@adolin")
        assert not live
        assert "OFF" in text and "snapshot adolin sent" in text and "why" in text
