"""The target's side of remote sleeper management (#86, ``sleeper_remote``).

Frames are handed to :class:`Target` directly, the way the bridge's reader and
worker will; no bridge, pipe or second machine is involved. Each security test
names, in its docstring, the check it exists to catch the removal of.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spanreed import sleeper_ops
from spanreed.sleeper_remote import (
    RECORD_RETENTION,
    RequestRecord,
    Target,
    Worker,
    prune_records,
)
from spanreed.store import StateStore


@pytest.fixture
def tools(tmp_path: Path) -> str:
    """A PATH holding fake ``claude`` and ``spanreed``, and nothing else."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("claude", "spanreed"):
        exe = bin_dir / tool
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
    return str(bin_dir)


@pytest.fixture
def switched_on(store: StateStore, tools: str) -> StateStore:
    """Remote access on, with ``tools`` as the recorded PATH."""
    store.set_sleeper_remote_access(tools)
    return store


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    path = tmp_path / "proj"
    path.mkdir()
    return path


def target(store: StateStore, **kw: Any) -> Target:
    return Target(store, self_host="adolin", peer="kaladin", role="serve", **kw)


def frame(
    op: str = "create",
    args: dict[str, Any] | None = None,
    *,
    request_id: str | None = None,
    expires_in: float = 30,
) -> dict[str, Any]:
    expires_at = (datetime.now(UTC) + timedelta(seconds=expires_in)).isoformat()
    sent: dict[str, Any] = {
        "kind": "sleeper-op",
        "request_id": request_id or uuid.uuid4().hex,
        "expires_at": expires_at,
        "op": op,
        "args": args if args is not None else {},
        "requested_by": "jmonk on kaladin",
    }
    return sent


def create_args(cwd: str, **overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "name": "nap",
        "cwd": cwd,
        "permission_mode": "plan",
        "model": None,
        "idle_timeout": None,
        "trust": False,
        "claude_args": [],
    }
    args.update(overrides)
    return args


def deliver(t: Target, sent: dict[str, Any]) -> dict[str, Any]:
    """What the bridge would do: reply, or run it on the worker. Returns the result."""
    receipt = t.receive(sent)
    if receipt.action == "run":
        assert receipt.request_id is not None
        result = t.run(receipt.request_id)
        assert result is not None, "a request this process queued must run here"
        return result
    assert receipt.action == "reply", receipt
    assert receipt.result is not None
    return receipt.result


def audit(store: StateStore) -> list[dict[str, Any]]:
    path = store.root / "logs" / "sleeper-ops.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait()
    return proc.pid


# ------------------------------------------------------------------ the switch


class TestSwitch:
    def test_it_is_off_by_default(self, store: StateStore) -> None:
        assert store.get_sleeper_remote_access() is None

    def test_a_request_is_refused_while_it_is_off(self, store: StateStore, proj: Path) -> None:
        """SECURITY. Catches removal of the switch check in ``Target.receive``."""
        result = deliver(target(store), frame("create", create_args(str(proj))))
        assert result["outcome"] == "refused"
        assert result["exit"] == 4
        assert "turned off on adolin" in result["stderr"]
        assert "spanreed sleeper remote-access on" in result["stderr"]
        assert store.sleepers.read("nap") is None
        assert [line["event"] for line in audit(store)] == ["refused"]
        records = list((store.root / "sleeper-ops" / "in").glob("*/*.json"))
        assert records == [], "a refusal records nothing"

    def test_list_is_refused_too(self, store: StateStore) -> None:
        """R2: one gate for everything, reads included."""
        assert deliver(target(store), frame("list"))["outcome"] == "refused"

    @pytest.mark.parametrize(
        "config",
        [
            "not json",
            json.dumps({"sleeper_remote_access": True}),
            json.dumps({"sleeper_remote_access": {"enabled": "true", "path_env": "/bin"}}),
            json.dumps({"sleeper_remote_access": {"enabled": 1, "path_env": "/bin"}}),
        ],
    )
    def test_anything_but_enabled_true_reads_as_off(self, store: StateStore, config: str) -> None:
        (store.root / "config.json").write_text(config)
        assert store.get_sleeper_remote_access() is None

    def test_on_and_off_take_effect_on_the_next_request(
        self, store: StateStore, tools: str
    ) -> None:
        t = target(store)
        assert deliver(t, frame("list"))["outcome"] == "refused"
        store.set_sleeper_remote_access(tools)
        assert deliver(t, frame("list"))["outcome"] == "ok"
        store.set_sleeper_remote_access(None)
        assert deliver(t, frame("list"))["outcome"] == "refused"

    def test_off_keeps_other_config_keys(self, store: StateStore, tools: str) -> None:
        store.set_status_tracking(True)
        store.set_sleeper_remote_access(tools)
        store.set_sleeper_remote_access(None)
        assert json.loads((store.root / "config.json").read_text()) == {"status_tracking": True}

    def test_a_request_queued_when_it_is_turned_off_does_not_start(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        t = target(switched_on)
        receipt = t.receive(frame("create", create_args(str(proj))))
        assert receipt.action == "run" and receipt.request_id
        switched_on.set_sleeper_remote_access(None)
        result = t.run(receipt.request_id)
        assert result is not None and result["outcome"] == "refused"
        assert switched_on.sleepers.read("nap") is None

    def test_a_create_uses_the_recorded_path_not_the_bridges(
        self, switched_on: StateStore, proj: Path, tools: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", "/nonexistent")
        result = deliver(target(switched_on), frame("create", create_args(str(proj))))
        assert result["outcome"] == "ok", result
        record = switched_on.sleepers.read("nap")
        assert record is not None
        assert record.path_env == tools
        assert record.claude_path == str(Path(tools) / "claude")

    def test_a_create_with_no_recorded_path_names_remote_access_on(
        self, store: StateStore, proj: Path
    ) -> None:
        (store.root / "config.json").write_text(
            json.dumps({"sleeper_remote_access": {"enabled": True}})
        )
        result = deliver(target(store), frame("create", create_args(str(proj))))
        assert result["outcome"] == "failed"
        assert "remote-access on" in result["stderr"]


# ------------------------------------------------- a remote create's own checks


class TestRemoteCreateChecks:
    """A remote create gets exactly the local checks, made on the target (``sleeper_ops``)."""

    def _create(self, store: StateStore, args: dict[str, Any]) -> dict[str, Any]:
        result = deliver(target(store), frame("create", args))
        assert store.sleepers.read("nap") is None, "a refused create leaves nothing"
        return result

    def test_the_claude_args_allowlist(self, switched_on: StateStore, proj: Path) -> None:
        """SECURITY. Catches removal of ``check_claude_args`` from ``sleeper_ops.create``."""
        result = self._create(
            switched_on, create_args(str(proj), claude_args=["--allowedTools", "Bash"])
        )
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert (
            "'--allowedTools' is not one of the claude flags a sleeper accepts"
            in (result["stderr"])
        )

    @pytest.mark.parametrize("where", ["home", "ancestor"])
    def test_trust_refuses_the_home_folder_and_above(
        self,
        switched_on: StateStore,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        where: str,
    ) -> None:
        """SECURITY. Catches removal of ``refuse_broad_folder`` from ``trust_folder``.

        Claude Code's state file exists and is well formed, so without the
        refusal the grant would be written and the create would succeed.
        """
        home = tmp_path / "home" / "u"
        home.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        state = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"projects": {}}))
        cwd = "~" if where == "home" else str(home.parent)
        result = self._create(switched_on, create_args(cwd, trust=True))
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert "--trust: refusing to trust" in result["stderr"]
        assert json.loads(state.read_text()) == {"projects": {}}, "no trust written"

    def test_a_permission_mode_is_required(self, switched_on: StateStore, proj: Path) -> None:
        """SECURITY. Catches a default on ``CreateArgs.permission_mode``: with no mode
        passed, every launch would take whatever Claude Code's settings say."""
        args = create_args(str(proj))
        del args["permission_mode"]
        result = self._create(switched_on, args)
        assert (result["outcome"], result["exit"]) == ("invalid", 2)
        assert "permission_mode" in result["stderr"]

    def test_the_permission_mode_must_be_a_known_one(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        """SECURITY. Catches removal of the ``PERMISSION_MODES`` check from
        ``sleeper_ops.create``, which argparse alone made before #86."""
        result = self._create(switched_on, create_args(str(proj), permission_mode="yolo"))
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert "'yolo' is not one of" in result["stderr"]

    def test_the_cwd_must_be_absolute(
        self, switched_on: StateStore, proj: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SECURITY. Catches removal of the absolute-or-~ check for a remote create.

        ``proj`` exists relative to the process's cwd here, so without the check
        it would resolve against wherever the bridge started, and succeed.
        """
        monkeypatch.chdir(proj.parent)
        result = self._create(switched_on, create_args("proj"))
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert "must be absolute or start with ~" in result["stderr"]

    def test_a_name_that_is_not_a_legal_id(self, switched_on: StateStore, proj: Path) -> None:
        result = self._create(switched_on, create_args(str(proj), name="../x"))
        assert result["outcome"] == "failed"
        assert "is not legal" in result["stderr"]

    def test_a_bad_idle_timeout(self, switched_on: StateStore, proj: Path) -> None:
        result = self._create(switched_on, create_args(str(proj), idle_timeout="soon"))
        assert result["outcome"] == "failed"
        assert "not a duration" in result["stderr"]

    def test_a_valid_create_succeeds_with_the_local_output(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        result = deliver(
            target(switched_on), frame("create", create_args(str(proj), idle_timeout="15m"))
        )
        assert (result["outcome"], result["exit"]) == ("ok", 0)
        assert result["stdout"].startswith("created sleeper nap (agent-nap), ASLEEP")
        assert result["records"] is None
        record = switched_on.sleepers.read("nap")
        assert record is not None and record.idle_timeout_s == 900


# ------------------------------------------------------------------ the frame


class TestInvalidFrames:
    def test_a_bad_request_id_gets_no_reply(self, switched_on: StateStore, proj: Path) -> None:
        receipt = target(switched_on).receive(
            frame("create", create_args(str(proj)), request_id="../../x")
        )
        assert receipt.action == "drop"
        assert receipt.note is not None and "invalid request_id" in receipt.note
        assert [line["event"] for line in audit(switched_on)] == ["invalid"]
        assert not (switched_on.root / "sleeper-ops" / "in").exists()

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"op": "explode"}, "'explode' is not one this host's spanreed knows"),
            ({"args": {"name": "nap", "extra": 1}}, "malformed"),
            ({"args": None}, "malformed"),
            ({"expires_at": None}, "expires_at is missing"),
            ({"expires_at": "tomorrow"}, "not an ISO 8601"),
            ({"expires_at": "2026-11-25T18:04:40"}, "not in UTC"),
            ({"expires_at": "2026-11-25T18:04:40+05:00"}, "not in UTC"),
            ({"requested_by": 7}, "requested_by"),
        ],
    )
    def test_a_malformed_frame_is_invalid_and_not_run(
        self, switched_on: StateStore, overrides: dict[str, Any], reason: str
    ) -> None:
        sent = frame("wake", {"name": "nap"})
        sent.update(overrides)
        result = deliver(target(switched_on), sent)
        assert (result["outcome"], result["exit"]) == ("invalid", 2)
        assert reason in result["stderr"]
        assert [line["event"] for line in audit(switched_on)] == ["invalid"]

    def test_a_trust_flag_of_the_wrong_type_is_invalid(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        result = deliver(target(switched_on), frame("create", create_args(str(proj), trust="yes")))
        assert result["outcome"] == "invalid"

    def test_an_expiry_too_far_ahead_is_invalid(self, switched_on: StateStore) -> None:
        """No request lives more than 600 s; 630 s allows for clock skew."""
        assert deliver(target(switched_on), frame("list", expires_in=620))["outcome"] == "ok"
        result = deliver(target(switched_on), frame("list", expires_in=700))
        assert result["outcome"] == "invalid"
        assert "ahead of this host's clock" in result["stderr"]


# ------------------------------------------------------------------ expiry


class TestExpiry:
    def test_an_expired_request_is_not_run(self, switched_on: StateStore, proj: Path) -> None:
        """SECURITY. Catches removal of the expiry check on arrival in ``Target.receive``."""
        sent = frame("create", create_args(str(proj)), expires_in=-1)
        result = deliver(target(switched_on), sent)
        assert (result["outcome"], result["exit"]) == ("expired", 2)
        assert "was not run" in result["stderr"]
        assert switched_on.sleepers.read("nap") is None
        assert [line["event"] for line in audit(switched_on)] == ["expired"]
        # Recorded, so a resend is answered from the record and never runs.
        assert deliver(target(switched_on), sent)["outcome"] == "expired"
        assert switched_on.sleepers.read("nap") is None

    def test_a_request_that_expires_while_queued_is_not_run(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        """SECURITY. Catches removal of the expiry re-check in ``Target.run`` (R9)."""
        now = [datetime.now(UTC)]
        t = target(switched_on, clock=lambda: now[0])
        receipt = t.receive(frame("create", create_args(str(proj)), expires_in=30))
        assert receipt.action == "run" and receipt.request_id
        now[0] += timedelta(seconds=31)  # it waited behind another operation
        result = t.run(receipt.request_id)
        assert result is not None and result["outcome"] == "expired"
        assert switched_on.sleepers.read("nap") is None
        assert [line["event"] for line in audit(switched_on)] == ["received", "expired"]


# ------------------------------------------------------------------ idempotency


class TestIdempotency:
    def test_a_duplicate_request_id_is_not_run_twice(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        """SECURITY. Catches removal of the idempotency record lookup in ``Target.receive``.

        A create run twice would also fail its second time ("already exists")
        and report failure for something that worked.
        """
        sent = frame("create", create_args(str(proj)))
        first = deliver(target(switched_on), sent)
        assert first["outcome"] == "ok"
        receipt = target(switched_on).receive(sent)
        assert receipt.action == "reply"
        assert receipt.result == first
        events = [line["event"] for line in audit(switched_on)]
        assert events == ["received", "done", "duplicate"]

    def test_a_resend_that_races_the_first_is_not_run_twice(
        self, switched_on: StateStore, proj: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SECURITY. Catches the record being created by an overwrite rather than
        create-only: two bridge processes for one peer can both find no record
        and both try to write one. The loser must defer to the winner's."""
        sent = frame("create", create_args(str(proj)))
        first = target(switched_on)
        assert first.receive(sent).action == "run"
        racer = target(switched_on, bridge_pid=os.getppid(), bridge_pid_start=None)
        real_read = racer._read  # pyright: ignore[reportPrivateUsage]
        calls: list[str] = []

        def read_missing_it_once(request_id: str) -> RequestRecord | None:
            calls.append(request_id)
            return None if len(calls) == 1 else real_read(request_id)

        # Its first look finds nothing, as if the first holder had not written yet.
        monkeypatch.setattr(racer, "_read", read_missing_it_once)
        assert racer.receive(sent).action == "wait", "the first holder is alive and has it"

    def test_a_duplicate_is_answered_from_the_record_even_once_switched_off(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        """Answering ``refused`` would report a create that ran as never allowed."""
        sent = frame("create", create_args(str(proj)))
        first = deliver(target(switched_on), sent)
        switched_on.set_sleeper_remote_access(None)
        assert deliver(target(switched_on), sent) == first

    def test_a_duplicate_of_one_still_queued_in_a_live_process_waits(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        sent = frame("create", create_args(str(proj)))
        t = target(switched_on)
        first = t.receive(sent)
        assert first.action == "run" and first.request_id
        assert t.receive(sent).action == "wait"
        assert t.result_if_done(first.request_id) is None
        result = t.run(first.request_id)
        assert result is not None
        assert t.result_if_done(first.request_id) == result

    def test_one_running_in_a_dead_process_is_interrupted_not_rerun(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        """SECURITY (R8). Catches a dead ``running`` record being queued again."""
        sent = frame("create", create_args(str(proj)))
        dead = target(switched_on, bridge_pid=dead_pid(), bridge_pid_start=None)
        receipt = dead.receive(sent)
        assert receipt.request_id is not None
        path = switched_on.root / "sleeper-ops" / "in" / "kaladin" / f"{receipt.request_id}.json"
        record = RequestRecord.model_validate_json(path.read_text())
        path.write_text(record.model_copy(update={"state": "running"}).model_dump_json())

        result = deliver(target(switched_on), sent)
        assert (result["outcome"], result["exit"]) == ("interrupted", 1)
        assert "its effect may be partial" in result["stderr"]
        assert "spanreed sleeper list --host adolin" in result["stderr"]
        assert switched_on.sleepers.read("nap") is None
        assert audit(switched_on)[-1]["event"] == "interrupted"
        assert deliver(target(switched_on), sent) == result, "and stays interrupted"

    def test_a_requeue_racing_another_bridge_process_runs_once(
        self, switched_on: StateStore, proj: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SECURITY. Catches the requeue in ``Target._decide`` not being atomic with
        its read: with A and B conjoined both ways, B has two bridge processes for
        A, and both can find a request queued under a dead one and take it over.

        The second bridge process looks at the record while the first has read
        it but not yet re-owned it. It may run only once, between them."""
        sent = frame("create", create_args(str(proj)))
        target(switched_on, bridge_pid=dead_pid(), bridge_pid_start=None).receive(sent)
        first = target(switched_on)
        second = target(switched_on, bridge_pid=os.getppid(), bridge_pid_start=None)
        real_read = first._read  # pyright: ignore[reportPrivateUsage]
        receipts: list[str] = []
        threads: list[threading.Thread] = []

        def read_then_let_the_other_look(request_id: str) -> RequestRecord | None:
            record = real_read(request_id)
            # The other process's reader gets its turn now. If the lookup and
            # the requeue are one locked step, it waits for ours (the join
            # times out) and finds the request held by a live process.
            other = threading.Thread(target=lambda: receipts.append(second.receive(sent).action))
            other.start()
            other.join(timeout=0.5)
            threads.append(other)
            monkeypatch.setattr(first, "_read", real_read)
            return record

        monkeypatch.setattr(first, "_read", read_then_let_the_other_look)
        receipts.append(first.receive(sent).action)
        for thread in threads:
            thread.join(timeout=10)
        assert sorted(receipts) == ["run", "wait"]

    def test_a_running_request_is_not_run_again_by_a_second_worker(
        self, switched_on: StateStore, proj: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SECURITY. Catches ``Target.run`` starting a request that is not still
        ``queued``, or checking that and marking it ``running`` in two steps.

        A second worker in this process starts on the same request while the
        first is between reading it and marking it running, and again while
        the create is under way. The create runs once.

        The first of those waits on the lock. It is joined at the start of the
        create, once the first worker has let go of the lock and before it takes
        it again to store the result, so it always finds the record ``running``.
        Left to the scheduler, it could find it ``done`` and return the stored
        result, which is also correct but not what this asserts."""
        sent = frame("create", create_args(str(proj)))
        receipt = target(switched_on).receive(sent)
        assert receipt.action == "run" and receipt.request_id is not None
        request_id = receipt.request_id
        first, second = target(switched_on), target(switched_on)
        real_create = sleeper_ops.create
        runs: list[str] = []
        others: list[dict[str, Any] | None] = []
        threads: list[threading.Thread] = []

        def counting_create(*args: Any, **kw: Any) -> int:
            runs.append(request_id)
            if len(runs) == 1:
                for thread in threads:
                    if thread is not threading.current_thread():
                        thread.join(timeout=10)  # the lock is free and the record running
                others.append(second.run(request_id))  # mid-create: the record is running
            return real_create(*args, **kw)

        monkeypatch.setattr(sleeper_ops, "create", counting_create)
        real_read = first._read  # pyright: ignore[reportPrivateUsage]

        def read_then_let_the_other_run(rid: str) -> RequestRecord | None:
            record = real_read(rid)
            monkeypatch.setattr(first, "_read", real_read)
            other = threading.Thread(target=lambda: others.append(second.run(rid)))
            other.start()
            other.join(timeout=0.5)
            threads.append(other)
            return record

        monkeypatch.setattr(first, "_read", read_then_let_the_other_run)
        result = first.run(request_id)
        for thread in threads:
            thread.join(timeout=10)
        assert result is not None and result["outcome"] == "ok"
        assert len(runs) == 1, f"the create ran {len(runs)} times"
        assert others == [None, None]

    def test_run_refuses_a_request_queued_in_another_live_process(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        """SECURITY. Catches ``Target.run`` not checking the record is queued in
        *this* bridge process: the one that holds it will run it."""
        sent = frame("create", create_args(str(proj)))
        holder = target(switched_on, bridge_pid=os.getppid(), bridge_pid_start=None)
        receipt = holder.receive(sent)
        assert receipt.action == "run" and receipt.request_id is not None
        assert target(switched_on).run(receipt.request_id) is None
        assert switched_on.sleepers.read("nap") is None
        result = holder.run(receipt.request_id)
        assert result is not None and result["outcome"] == "ok"

    def test_one_queued_in_a_dead_process_runs_here_if_not_expired(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        sent = frame("create", create_args(str(proj)))
        target(switched_on, bridge_pid=dead_pid(), bridge_pid_start=None).receive(sent)
        result = deliver(target(switched_on), sent)
        assert result["outcome"] == "ok"
        assert switched_on.sleepers.read("nap") is not None

    def test_one_queued_in_a_dead_process_and_expired_is_not_run(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        sent = frame("create", create_args(str(proj)), expires_in=30)
        target(switched_on, bridge_pid=dead_pid(), bridge_pid_start=None).receive(sent)
        later = datetime.now(UTC) + timedelta(seconds=60)
        result = deliver(target(switched_on, clock=lambda: later), sent)
        assert result["outcome"] == "expired"
        assert switched_on.sleepers.read("nap") is None

    def test_the_record_is_keyed_by_peer(self, switched_on: StateStore, proj: Path) -> None:
        """A request id is the requester's, only unique on its side."""
        sent = frame("list")
        assert deliver(target(switched_on), sent)["outcome"] == "ok"
        other = Target(switched_on, self_host="adolin", peer="mac", role="connect")
        assert other.receive(sent).action == "run"

    def test_old_records_are_pruned_and_recent_ones_kept(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        old = frame("list")
        deliver(target(switched_on), old)
        recent = frame("list")
        deliver(target(switched_on), recent)
        later = datetime.now(UTC) + RECORD_RETENTION - timedelta(hours=1)
        assert prune_records(switched_on, later) == 0
        assert prune_records(switched_on, later + timedelta(hours=2)) == 2
        assert list((switched_on.root / "sleeper-ops" / "in").glob("*/*.json")) == []

    def test_pruning_waits_for_the_peer_lock(self, switched_on: StateStore, proj: Path) -> None:
        """Catches ``prune_records`` deleting records outside the lock every other
        change to them is made under."""
        deliver(target(switched_on), frame("list"))
        later = datetime.now(UTC) + RECORD_RETENTION + timedelta(hours=1)
        pruned: list[int] = []
        holder = target(switched_on)
        with holder._lock():  # pyright: ignore[reportPrivateUsage]
            pruner = threading.Thread(
                target=lambda: pruned.append(prune_records(switched_on, later))
            )
            pruner.start()
            pruner.join(timeout=0.5)
            assert pruned == [], "it pruned while another process held the lock"
            assert len(list((switched_on.root / "sleeper-ops" / "in").glob("*/*.json"))) == 1
        pruner.join(timeout=10)
        assert pruned == [1]


# ------------------------------------------------------------------ the other ops


class TestOperations:
    def test_list_returns_the_records_and_the_text(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        deliver(target(switched_on), frame("create", create_args(str(proj))))
        result = deliver(target(switched_on), frame("list"))
        assert result["outcome"] == "ok"
        assert [r["name"] for r in result["records"]] == ["nap"]
        assert result["stdout"].startswith("nap  ASLEEP  (agent-nap)")

    def test_sleep_wake_and_retire(self, switched_on: StateStore, proj: Path) -> None:
        t = target(switched_on)
        deliver(t, frame("create", create_args(str(proj))))
        assert deliver(t, frame("sleep", {"name": "nap"}))["stdout"] == (
            "sleeper nap: already asleep"
        )
        woken = deliver(t, frame("wake", {"name": "nap"}))  # conftest refuses tmux
        assert (woken["outcome"], woken["exit"]) == ("failed", 1)
        retired = deliver(t, frame("retire", {"name": "nap"}))
        assert retired["outcome"] == "ok", retired
        assert switched_on.sleepers.read("nap") is None
        gone = deliver(t, frame("retire", {"name": "nap"}))
        assert gone["stderr"] == "spanreed sleeper retire: there is no sleeper named 'nap'"


# ------------------------------------------------------------------ the audit log


class TestAuditLog:
    def test_a_request_logs_received_then_done_with_its_args_in_full(
        self, switched_on: StateStore, proj: Path
    ) -> None:
        args = create_args(str(proj), claude_args=["--mcp-config", "/home/u/servers.json"])
        sent = frame("create", args)
        deliver(target(switched_on), sent)
        received, done = audit(switched_on)
        assert received["event"] == "received"
        assert received["args"] == args
        assert received["requested_by"] == "jmonk on kaladin"
        assert received["expires_at"] == sent["expires_at"]
        for line in (received, done):
            assert line["request_id"] == sent["request_id"]
            assert (line["peer"], line["role"], line["op"]) == ("kaladin", "serve", "create")
            assert line["bridge_pid"] == os.getpid()
            assert line["ts"].endswith("Z")
        assert done["event"] == "done"
        assert (done["outcome"], done["exit"]) == ("ok", 0)
        assert done["summary"] == "created sleeper nap (agent-nap), ASLEEP"

    def test_a_failure_summary_is_the_error(self, switched_on: StateStore) -> None:
        deliver(target(switched_on), frame("wake", {"name": "ghost"}))
        done = audit(switched_on)[-1]
        assert (done["outcome"], done["exit"]) == ("failed", 1)
        assert done["summary"] == "spanreed sleeper wake: there is no sleeper named 'ghost'"

    def test_the_log_and_records_are_owner_only(self, switched_on: StateStore) -> None:
        deliver(target(switched_on), frame("list"))
        log = switched_on.root / "logs" / "sleeper-ops.jsonl"
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        (record,) = (switched_on.root / "sleeper-ops" / "in" / "kaladin").glob("*.json")
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
        assert stat.S_IMODE(record.parent.stat().st_mode) == 0o700


# ------------------------------------------------------------------ a fault on the target

ENOSPC = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
ENOSPC_TEXT = f"OSError: [Errno {errno.ENOSPC}] {os.strerror(errno.ENOSPC)}"


def run_or_fault(t: Target, request_id: str) -> dict[str, Any] | None:
    """What :class:`Worker` does with a queued request."""
    try:
        return t.run(request_id)
    except Exception as exc:
        return t.fault(request_id, exc)


def record_of(store: StateStore, request_id: str) -> RequestRecord:
    path = store.root / "sleeper-ops" / "in" / "kaladin" / f"{request_id}.json"
    return RequestRecord.model_validate_json(path.read_text())


def raise_enospc(*_a: object, **_k: object) -> None:
    raise ENOSPC


class TestFault:
    """A fault inside :meth:`Target.run` answers ``failed`` with its text (owner, 2026-12-10, #132).

    Before, the worker turned it into ``None``, "another process holds it", so
    the request sat ``running`` with no answer, no note and no outcome line, and
    every resend waited on it for the life of the process.
    """

    def test_a_fault_storing_the_result_answers_failed_and_stores_that(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        monkeypatch.setattr(Target, "_finish", raise_enospc)

        result = run_or_fault(t, sent["request_id"])

        assert result is not None
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert ENOSPC_TEXT in result["stderr"]
        assert "It was started, so its effect may be partial" in result["stderr"]
        assert "spanreed sleeper list --host adolin" in result["stderr"]
        record = record_of(switched_on, sent["request_id"])
        assert (record.state, record.result) == ("done", result)
        (note,) = notes
        assert ENOSPC_TEXT in note and sent["request_id"] in note
        assert "its record was stored as failed" in note
        received, fault = audit(switched_on)
        assert received["event"] == "received"
        assert fault["event"] == "fault"
        assert (fault["op"], fault["outcome"], fault["exit"]) == ("list", "failed", 1)
        assert (fault["error"], fault["record"]) == (ENOSPC_TEXT, "done")
        # The resend is answered from the record: the same failed, never a wait.
        receipt = t.receive(sent)
        assert (receipt.action, receipt.result) == ("reply", result)
        assert audit(switched_on)[-1]["event"] == "duplicate"

    def test_a_fault_before_it_starts_says_it_was_not_run(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t = target(switched_on)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        real_write = Target._write  # pyright: ignore[reportPrivateUsage]
        calls: list[str] = []

        def fail_first_write(self: Target, request_id: str, record: RequestRecord) -> None:
            calls.append(record.state)
            if len(calls) == 1:  # the step to ``running``
                raise ENOSPC
            real_write(self, request_id, record)

        monkeypatch.setattr(Target, "_write", fail_first_write)
        result = run_or_fault(t, sent["request_id"])
        assert result is not None
        assert result["outcome"] == "failed"
        assert result["stderr"].endswith(f"{ENOSPC_TEXT}. It was not run.")
        assert calls == ["running", "done"]
        assert record_of(switched_on, sent["request_id"]).result == result

    def test_a_record_that_cannot_be_written_still_answers_and_is_noted(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        real_write = Target._write  # pyright: ignore[reportPrivateUsage]

        def write_only_running(self: Target, request_id: str, record: RequestRecord) -> None:
            if record.state != "running":
                raise ENOSPC
            real_write(self, request_id, record)

        monkeypatch.setattr(Target, "_finish", raise_enospc)
        monkeypatch.setattr(Target, "_write", write_only_running)

        result = run_or_fault(t, sent["request_id"])

        assert result is not None
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert ENOSPC_TEXT in result["stderr"]
        assert record_of(switched_on, sent["request_id"]).state == "running"
        (note,) = notes
        assert ENOSPC_TEXT in note
        assert "could NOT be updated" in note
        assert "keeps the answer in memory and gives it to any resend" in note
        fault = audit(switched_on)[-1]
        assert fault["event"] == "fault"
        assert fault["record"] == f"not updated: {ENOSPC_TEXT}"
        # Owner, 2026-12-10: while this bridge process lives a resend gets the
        # same failed, never a wait, though the record still says running.
        receipt = t.receive(sent)
        assert (receipt.action, receipt.result) == ("reply", result)
        assert audit(switched_on)[-1]["event"] == "duplicate"
        # So does a watch on it, and a new link's Target in the same process.
        assert t.result_if_done(sent["request_id"]) == result
        relinked = target(switched_on)
        assert relinked.receive(sent).result == result

    def test_after_a_restart_an_unrecorded_fault_falls_to_the_record(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The memory is the bridge process's: another process sees only the record."""
        t = target(switched_on)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        monkeypatch.setattr(Target, "_finish", raise_enospc)
        real_write = Target._write  # pyright: ignore[reportPrivateUsage]

        def write_only_running(self: Target, request_id: str, record: RequestRecord) -> None:
            if record.state != "running":
                raise ENOSPC
            real_write(self, request_id, record)

        monkeypatch.setattr(Target, "_write", write_only_running)
        assert run_or_fault(t, sent["request_id"]) is not None
        monkeypatch.undo()
        # Rewrite the holder as a dead process, as after a restart.
        path = switched_on.root / "sleeper-ops" / "in" / "kaladin" / f"{sent['request_id']}.json"
        record = record_of(switched_on, sent["request_id"])
        path.write_text(record.model_copy(update={"bridge_pid": dead_pid()}).model_dump_json())
        later = target(switched_on, bridge_pid=os.getppid(), bridge_pid_start=None)
        answer = later.receive(sent).result
        assert answer is not None and answer["outcome"] == "interrupted"

    def test_a_record_that_cannot_be_read_still_answers_and_is_noted(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        monkeypatch.setattr(Target, "_read", raise_enospc)

        result = run_or_fault(t, sent["request_id"])

        assert result is not None
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert ENOSPC_TEXT in result["stderr"]
        assert "Whether it ran is not known" in result["stderr"]
        (note,) = notes
        assert "op unknown" in note and "could NOT be updated" in note
        fault = audit(switched_on)[-1]
        assert (fault["event"], fault["op"]) == ("fault", None)
        # The resend is answered from memory, before its record would be read.
        receipt = t.receive(sent)
        assert (receipt.action, receipt.result) == ("reply", result)
        monkeypatch.undo()
        assert record_of(switched_on, sent["request_id"]).state == "queued"

    def test_a_fault_after_the_result_was_stored_answers_the_stored_result(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The record decides: every resend gets the stored result, so the first answer does too."""
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        real_log = Target._log  # pyright: ignore[reportPrivateUsage]

        def no_done_line(self: Target, event: str, **fields: object) -> None:
            if event == "done":
                raise ENOSPC
            real_log(self, event, **fields)

        monkeypatch.setattr(Target, "_log", no_done_line)
        result = run_or_fault(t, sent["request_id"])
        assert result is not None
        assert result["outcome"] == "ok"
        assert record_of(switched_on, sent["request_id"]).result == result
        assert "its result was already stored" in notes[0]
        assert [line["event"] for line in audit(switched_on)] == ["received", "fault"]
        assert t.receive(sent).result == result

    def test_an_unwritable_log_is_named_on_the_note(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        monkeypatch.setattr(Target, "_finish", raise_enospc)
        monkeypatch.setattr(Target, "_log", raise_enospc)
        result = run_or_fault(t, sent["request_id"])
        assert result is not None and result["outcome"] == "failed"
        assert f"The audit line could not be written either ({ENOSPC_TEXT})" in notes[0]

    def test_the_worker_answers_a_fault_instead_of_none(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t = target(switched_on)
        sent = frame("list")
        assert t.receive(sent).action == "run"
        monkeypatch.setattr(Target, "_finish", raise_enospc)
        worker = Worker()
        got: list[dict[str, Any] | None] = []
        worker.submit(t, sent["request_id"], got.append)
        deadline = time.monotonic() + 10
        while not got and time.monotonic() < deadline:
            time.sleep(0.01)
        assert worker.close(timeout=10)
        (result,) = got
        assert result is not None and result["outcome"] == "failed"


class TestFaultOnReceipt:
    """Any fault on the target, receiving a request too, answers ``failed`` (owner, 2026-12-10).

    Review 6284605137: a ``received`` line that failed after the record was
    written ``queued`` left the request with no worker and every resend waiting
    on it for the life of the process.
    """

    def test_a_received_line_that_fails_once_is_answered_and_its_resend_too(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The review's probe: the ``received`` line fails once, then the disk recovers."""
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        real_log = Target._log  # pyright: ignore[reportPrivateUsage]
        failed_once: list[str] = []

        def received_fails_once(self: Target, event: str, **fields: object) -> None:
            if event == "received" and not failed_once:
                failed_once.append(event)
                raise ENOSPC
            real_log(self, event, **fields)

        monkeypatch.setattr(Target, "_log", received_fails_once)
        receipt = t.receive(sent)

        assert receipt.action == "reply"
        result = receipt.result
        assert result is not None
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert result["stderr"].endswith(f"{ENOSPC_TEXT}. It was not run.")
        record = record_of(switched_on, sent["request_id"])
        assert (record.state, record.result) == ("done", result)
        (note,) = notes
        assert ENOSPC_TEXT in note and "its record was stored as failed" in note
        assert [(x["event"], x["record"]) for x in audit(switched_on)] == [("fault", "done")]
        resent = t.receive(sent)
        assert (resent.action, resent.result) == ("reply", result)
        assert audit(switched_on)[-1]["event"] == "duplicate"

    def test_a_record_that_cannot_be_created_is_answered_from_memory(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        monkeypatch.setattr(Target, "_write_new", raise_enospc)

        receipt = t.receive(sent)

        assert receipt.action == "reply" and receipt.result is not None
        result = receipt.result
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert result["stderr"].endswith(f"{ENOSPC_TEXT}. It was not run.")
        assert "could NOT be updated" in notes[0]
        assert audit(switched_on)[-1]["record"] == f"not updated: {ENOSPC_TEXT}"
        # Still failing, or recovered: while this process lives, the same answer.
        assert t.receive(sent).result == result
        monkeypatch.undo()
        assert t.receive(sent).result == result
        assert not list((switched_on.root / "sleeper-ops" / "in" / "kaladin").glob("*.json"))

    def test_a_record_that_cannot_be_read_on_receipt_is_answered_from_memory(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("list")
        monkeypatch.setattr(Target, "_read", raise_enospc)

        receipt = t.receive(sent)

        assert receipt.action == "reply" and receipt.result is not None
        result = receipt.result
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert ENOSPC_TEXT in result["stderr"]
        assert "Whether it ran is not known" in result["stderr"]
        assert ENOSPC_TEXT in notes[0]
        assert f"(list, request_id {sent['request_id']})" in notes[0]  # the frame's op
        assert t.receive(sent).result == result
        assert t.result_if_done(sent["request_id"]) == result

    def test_an_answer_whose_audit_line_fails_is_failed_and_stored(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``refused`` whose one line can't be written: a fault, so ``failed``, stored."""
        t = target(store)
        sent = frame("list")
        monkeypatch.setattr(Target, "_log_once", raise_enospc)
        result = t.receive(sent).result
        assert result is not None
        assert result["outcome"] == "failed"
        assert result["stderr"].endswith(f"{ENOSPC_TEXT}. It was not run.")
        assert record_of(store, sent["request_id"]).result == result
        assert t.receive(sent).result == result

    def test_a_fault_on_a_request_another_live_process_holds_leaves_it_to_that_process(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A resend that faults reading a record another live bridge holds is not answered
        ``failed`` over it: that process runs it and answers, and a ``failed`` stored over
        its record would disagree with the answer it then writes."""
        notes: list[str] = []
        sent = frame("list")
        holder = target(switched_on, bridge_pid=os.getppid(), bridge_pid_start=None)
        assert holder.receive(sent).action == "run"
        t = target(switched_on, note=notes.append)
        real_read = Target._read  # pyright: ignore[reportPrivateUsage]
        calls: list[str] = []

        def read_fails_once(self: Target, request_id: str) -> RequestRecord | None:
            calls.append(request_id)
            if len(calls) == 1:
                raise ENOSPC
            return real_read(self, request_id)

        monkeypatch.setattr(Target, "_read", read_fails_once)
        assert t.receive(sent).action == "wait"
        assert record_of(switched_on, sent["request_id"]).state == "queued"
        assert f"held by another live bridge process (pid {os.getppid()})" in notes[0]
        assert audit(switched_on)[-1]["record"] == f"held by live bridge pid {os.getppid()}"

    def test_a_fault_on_the_invalid_line_gives_every_resend_the_same_failed(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 6285143877: a resend is judged invalid before any record is looked up,
        so the answer to a fault on the ``invalid`` line lives in memory, not a record."""
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        sent = frame("frobnicate")
        real_log_once = Target._log_once  # pyright: ignore[reportPrivateUsage]
        failed_once: list[bool] = []

        def invalid_fails_once(
            self: Target, event: str, frame: dict[str, Any], result: dict[str, Any]
        ) -> None:
            if not failed_once:
                failed_once.append(True)
                raise ENOSPC
            real_log_once(self, event, frame, result)

        monkeypatch.setattr(Target, "_log_once", invalid_fails_once)
        first = t.receive(sent).result
        assert first is not None
        assert (first["outcome"], first["exit"]) == ("failed", 1)
        assert first["stderr"].endswith(f"{ENOSPC_TEXT}. It was not run.")
        # The disk has recovered: the resend still gets the same failed, not invalid.
        assert t.receive(sent).result == first
        assert not list((switched_on.root / "sleeper-ops" / "in").rglob("*.json"))
        assert f"(frobnicate, request_id {sent['request_id']})" in notes[0]
        assert "keeps no record" in notes[0]
        fault = next(x for x in audit(switched_on) if x["event"] == "fault")
        assert fault["record"].startswith("none: an invalid request keeps no record")
        # After a restart (another bridge process) the existing rule: judged invalid again.
        later = target(switched_on, bridge_pid=os.getppid(), bridge_pid_start=None)
        again = later.receive(sent).result
        assert again is not None and again["outcome"] == "invalid"

    def test_a_record_read_fault_on_the_watch_is_answered_not_raised(
        self, switched_on: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review 6285143877: ``result_if_done`` runs on the bridge's main loop, where a
        raise ends the link. A read fault there is answered ``failed`` instead."""
        sent = frame("list")
        holder = target(switched_on, bridge_pid=os.getppid(), bridge_pid_start=None)
        assert holder.receive(sent).action == "run"
        notes: list[str] = []
        t = target(switched_on, note=notes.append)
        assert t.receive(sent).action == "wait"
        monkeypatch.setattr(Target, "_read", raise_enospc)

        result = t.result_if_done(sent["request_id"])

        assert result is not None
        assert (result["outcome"], result["exit"]) == ("failed", 1)
        assert ENOSPC_TEXT in result["stderr"]
        assert ENOSPC_TEXT in notes[0]
        assert t.receive(sent).result == result
