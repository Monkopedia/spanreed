"""The requester's ``spanreed sleeper ... --host PEER`` commands (#86, stage 3).

A fake bridge stands in for the real one here: a thread that claims requests
from the spool with :class:`Spool` and writes the answer the test chooses.
``tests/integration/test_bridge_sleeper_ops.py`` runs the commands end to end
over two real bridges.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spanreed import cli, sleeper_request
from spanreed.protocol import PeerLink
from spanreed.sleeper_request import Request
from spanreed.sleeper_spool import Spool
from spanreed.store import StateStore, pid_start_time

PEER = "adolin"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, state_root: Path) -> None:
    """The CLI's state root is the test's; no session anchors an agent id."""
    monkeypatch.setenv("SPANREED_STATE_ROOT", str(state_root))
    monkeypatch.delenv("SPANREED_AGENT_NAME", raising=False)
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.setattr(sleeper_request, "POLL_S", 0.01)


def write_peer(store: StateStore, host: str = PEER, **overrides: object) -> None:
    fields: dict[str, object] = {
        "host": host,
        "role": "connect",
        "bridge_pid": os.getpid(),
        "bridge_pid_start": pid_start_time(os.getpid()),
        "attached_at": datetime.now(UTC),
        "bridge_features": ["sleeper-ops"],
        "peer_features": ["sleeper-ops"],
    }
    fields.update(overrides)
    store.write_peer_link(PeerLink.model_validate(fields))


def spool_dir(store: StateStore, host: str = PEER) -> Path:
    return store.root / "sleeper-ops" / "out" / host


def spool_files(store: StateStore, host: str = PEER) -> list[str]:
    d = spool_dir(store, host)
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def result(outcome: str, *, exit_code: int | None = None, **fields: Any) -> Callable[..., Any]:
    """An answer for :class:`FakeBridge`: a function of the request frame."""
    codes = {"ok": 0, "failed": 1, "interrupted": 1, "invalid": 2, "expired": 2, "refused": 4}

    def answer(frame: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind": "sleeper-op-result",
            "request_id": frame["request_id"],
            "outcome": outcome,
            "exit": codes.get(outcome, 1) if exit_code is None else exit_code,
            "stdout": "",
            "stderr": "",
            "records": None,
            **fields,
        }

    return answer


class FakeBridge:
    """Claims each request as the bridge's main thread would and answers it."""

    def __init__(self, store: StateStore, answer: Callable[[dict[str, Any]], Any] | None) -> None:
        self.spool = Spool(store, PEER)
        self.answer = answer
        self.frames: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            for frame in self.spool.take_new().frames:
                self.frames.append(frame)
                if self.answer is not None:
                    reply = self.answer(frame)
                    if isinstance(reply, dict):
                        assert self.spool.accept_result(reply) is None  # pyright: ignore[reportUnknownArgumentType]
                    elif isinstance(reply, str):  # a reply file the CLI can't parse
                        (self.spool.dir / f"{frame['request_id']}.reply.json").write_text(reply)
            time.sleep(0.01)

    def __enter__(self) -> FakeBridge:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


@pytest.fixture
def attached(store: StateStore) -> StateStore:
    write_peer(store)
    return store


def main(argv: list[str]) -> int:
    return cli.main(argv)


# ------------------------------------------------------------- requested_by


class TestRequestedBy:
    def test_a_person_at_a_terminal_is_user_on_host(self) -> None:
        who = sleeper_request.requested_by()
        assert who.endswith(f" on {socket.gethostname()}")
        assert "(" not in who

    def test_an_agent_name_override_anchors_the_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPANREED_AGENT_NAME", "planner")
        assert sleeper_request.requested_by().endswith(" (agent-planner)")

    def test_a_registry_row_matching_claude_pid_anchors_the_id(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store.register_agent(
            name="me", working_dir="/somewhere", pid=os.getpid(), agent_id="agent-me"
        )
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        assert sleeper_request.requested_by().endswith(" (agent-me)")

    def test_a_claude_pid_with_no_row_is_not_an_anchor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cwd-derived id would name whoever stood there, so it is left out."""
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        assert "(" not in sleeper_request.requested_by()


# ------------------------------------------------------ refused before writing


class TestRefusedBeforeSending:
    """Spool step 1 and the arguments checked here: exit 2, nothing written."""

    @pytest.mark.parametrize(
        ("argv", "said"),
        [
            (["sleeper", "wake", "--host", "a/b", "X"], "is not a host label"),
            (["sleeper", "wake", "--host", "*", "X"], "is not a host label"),
            (["sleeper", "wake", "--host", PEER, "X", "--timeout", "0"], "--timeout"),
            (["sleeper", "wake", "--host", PEER, "X", "--timeout", "-1"], "--timeout"),
            (["sleeper", "wake", "--host", PEER, "X", "--timeout", "601"], "--timeout"),
            (["sleeper", "wake", "--host", PEER, "X", "--timeout", "nan"], "--timeout"),
            (
                ["sleeper", "create", "--host", PEER, "--name", "X", "--cwd", "proj",
                 "--permission-mode", "plan"],
                "must be absolute or start with ~",
            ),
        ],
    )  # fmt: skip
    def test_a_bad_argument(
        self,
        attached: StateStore,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        said: str,
    ) -> None:
        assert main(argv) == 2
        err = capsys.readouterr().err
        assert said in err and "Nothing was sent." in err
        assert spool_files(attached) == []

    def test_this_machine(self, store: StateStore, capsys: pytest.CaptureFixture[str]) -> None:
        host = socket.gethostname()
        write_peer(store, host=host)
        assert main(["sleeper", "list", "--host", host]) == 2
        assert "that is this machine; drop `--host`" in capsys.readouterr().err
        assert spool_files(store, host) == []

    def test_a_permission_mode_not_on_the_local_list(self, attached: StateStore) -> None:
        """Kept local and static with --host (owner, 2026-12-10, #86): argparse, exit 2."""
        with pytest.raises(SystemExit) as exc:
            main(
                ["sleeper", "create", "--host", PEER, "--name", "X", "--cwd", "/p",
                 "--permission-mode", "yolo"]
            )  # fmt: skip
        assert exc.value.code == 2
        assert spool_files(attached) == []

    def test_timeout_without_host(
        self, store: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Warned, and the local command runs (owner, 2026-12-10, PR #154)."""
        assert main(["sleeper", "list", "--timeout", "5"]) == 0
        out, err = capsys.readouterr()
        assert "warning: --timeout applies only with --host" in err
        assert "no sleepers" in out  # the local list ran
        assert spool_files(store) == []

    def test_an_illegal_agent_name_override_is_a_clean_refusal(
        self,
        attached: StateStore,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SPANREED_AGENT_NAME", "a@b")
        assert main(["sleeper", "wake", "--host", PEER, "X"]) == 2
        err = capsys.readouterr().err
        assert "SPANREED_AGENT_NAME does not name a legal agent" in err
        assert "Traceback" not in err and "Nothing was sent." in err
        assert spool_files(attached) == []

    def test_no_bridge_ever(self, store: StateStore, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["sleeper", "wake", "--host", PEER, "X"]) == 2
        err = capsys.readouterr().err
        assert err.startswith(f"spanreed sleeper wake --host {PEER} X: ")
        assert f"no bridge to {PEER} has ever attached here: run `spanreed conjoin {PEER}`" in err
        assert spool_files(store) == []

    def test_a_reconnecting_link(
        self, store: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        write_peer(store, detached_at=datetime.now(UTC) - timedelta(seconds=5))
        assert main(["sleeper", "wake", "--host", PEER, "X"]) == 2
        assert f"the bridge to {PEER} is reconnecting (link dropped" in capsys.readouterr().err
        assert spool_files(store) == []

    def test_a_stopped_link(self, store: StateStore, capsys: pytest.CaptureFixture[str]) -> None:
        write_peer(store, stopping_at=datetime.now(UTC))
        assert main(["sleeper", "wake", "--host", PEER, "X"]) == 2
        assert f"the bridge to {PEER} is stopped" in capsys.readouterr().err
        assert spool_files(store) == []

    @pytest.mark.parametrize("features", [None, [], ["other"]])
    def test_this_hosts_bridge_is_too_old(
        self, store: StateStore, capsys: pytest.CaptureFixture[str], features: object
    ) -> None:
        write_peer(store, bridge_features=features)
        assert main(["sleeper", "wake", "--host", PEER, "X"]) == 2
        assert f"Restart `conjoin` for {PEER}" in capsys.readouterr().err
        assert spool_files(store) == []

    @pytest.mark.parametrize("features", [None, []])
    def test_the_peer_is_too_old(
        self, store: StateStore, capsys: pytest.CaptureFixture[str], features: object
    ) -> None:
        write_peer(store, peer_features=features)
        assert main(["sleeper", "wake", "--host", PEER, "X"]) == 2
        assert capsys.readouterr().err == (
            f"spanreed sleeper wake --host {PEER} X: {PEER}'s bridge does not support remote "
            f"sleeper management (its spanreed predates it). Upgrade spanreed on {PEER} and "
            f"restart its end of `conjoin`. Nothing was sent.\n"
        )
        assert spool_files(store) == []


# ------------------------------------------------------------- the request


class TestTheRequestFile:
    def test_create_sends_every_argument_as_typed(self, attached: StateStore) -> None:
        with FakeBridge(attached, result("ok")) as fake:
            code = main(
                ["sleeper", "create", "--host", PEER, "--name", "nap", "--cwd", "~/proj",
                 "--permission-mode", "plan", "--", "--effort", "high"]
            )  # fmt: skip
        assert code == 0
        (frame,) = fake.frames
        assert frame["op"] == "create"
        assert frame["args"] == {
            "name": "nap",
            "cwd": "~/proj",  # not expanded here: ~ is the target's home
            "permission_mode": "plan",
            "model": None,
            "idle_timeout": None,  # the target's default, not this host's
            "trust": False,
            "claude_args": ["--effort", "high"],
        }

    def test_create_sends_idle_timeout_unparsed(self, attached: StateStore) -> None:
        with FakeBridge(attached, result("ok")) as fake:
            main(
                ["sleeper", "create", "--host", PEER, "--name", "nap", "--cwd", "/p",
                 "--permission-mode", "plan", "--idle-timeout", "15m", "--model", "m",
                 "--trust"]
            )  # fmt: skip
        args = fake.frames[0]["args"]
        assert (args["idle_timeout"], args["model"], args["trust"]) == ("15m", "m", True)

    @pytest.mark.parametrize(
        ("argv", "op", "args"),
        [
            (["list"], "list", {}),
            (["wake", "X"], "wake", {"name": "X"}),
            (["sleep", "X"], "sleep", {"name": "X"}),
            (["retire", "X"], "retire", {"name": "X"}),
        ],
    )
    def test_each_op_and_its_args(
        self, attached: StateStore, argv: list[str], op: str, args: dict[str, Any]
    ) -> None:
        with FakeBridge(attached, result("ok")) as fake:
            assert main(["sleeper", *argv, "--host", PEER]) == 0
        assert (fake.frames[0]["op"], fake.frames[0]["args"]) == (op, args)

    @pytest.mark.parametrize(("op", "seconds"), [("wake", 30), ("retire", 90)])
    def test_the_default_timeout_is_the_lifetime(
        self, attached: StateStore, op: str, seconds: int
    ) -> None:
        """30 s, or 90 s for retire; ``expires_at`` is ``created_at`` plus it."""
        seen: list[dict[str, Any]] = []

        def keep(_frame: dict[str, Any]) -> None:
            path = next(spool_dir(attached).glob("*.sent"))
            seen.append(json.loads(path.read_text()))

        with FakeBridge(attached, keep):
            main(["sleeper", op, "--host", PEER, "X", "--timeout", "0.3"])
        assert seen  # the explicit timeout, to keep the test short
        created = datetime.fromisoformat(seen[0]["created_at"])
        expires = datetime.fromisoformat(seen[0]["expires_at"])
        assert expires - created == timedelta(seconds=0.3)
        request = Request(peer=PEER, op=op, args={"name": "X"}, timeout=None)
        assert sleeper_request._check(request, attached)[0] == seconds  # pyright: ignore[reportPrivateUsage]

    def test_the_file_is_owner_only_and_carries_the_frame_fields(
        self, attached: StateStore
    ) -> None:
        seen: list[tuple[int, dict[str, Any]]] = []

        def keep(_frame: dict[str, Any]) -> None:
            path = next(spool_dir(attached).glob("*.sent"))
            seen.append((stat.S_IMODE(path.stat().st_mode), json.loads(path.read_text())))

        with FakeBridge(attached, keep):
            main(["sleeper", "wake", "--host", PEER, "X", "--timeout", "0.3"])
        mode, body = seen[0]
        assert mode == 0o600
        assert set(body) == {
            "request_id", "created_at", "expires_at", "op", "args", "requested_by"
        }  # fmt: skip
        assert len(body["request_id"]) == 32 and int(body["request_id"], 16) >= 0
        assert stat.S_IMODE(spool_dir(attached).stat().st_mode) == 0o700


# ---------------------------------------------------------------- the answer


class TestTheAnswer:
    @pytest.mark.parametrize(
        ("outcome", "code"),
        [("ok", 0), ("failed", 1), ("interrupted", 1), ("invalid", 2), ("expired", 2),
         ("refused", 4)],
    )  # fmt: skip
    def test_each_outcome_maps_to_its_exit(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str], outcome: str, code: int
    ) -> None:
        answer = result(outcome, stdout="line one\nline two", stderr="why")
        with FakeBridge(attached, answer):
            assert main(["sleeper", "wake", "--host", PEER, "X"]) == code
        out, err = capsys.readouterr()
        assert out == f"[{PEER}] line one\n[{PEER}] line two\n"
        assert err == f"[{PEER}] why\n"

    def test_the_files_are_removed_after_a_reply(self, attached: StateStore) -> None:
        with FakeBridge(attached, result("ok")):
            main(["sleeper", "wake", "--host", PEER, "X"])
        assert spool_files(attached) == []

    def test_list_prints_the_targets_text(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        answer = result("ok", stdout="nap  ASLEEP  (agent-nap)", records=[{"name": "nap"}])
        with FakeBridge(attached, answer):
            assert main(["sleeper", "list", "--host", PEER]) == 0
        assert capsys.readouterr().out == f"[{PEER}] nap  ASLEEP  (agent-nap)\n"

    def test_list_json_prints_the_records_unprefixed(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        records = [{"name": "nap", "state": "asleep"}]
        answer = result("ok", stdout="text", stderr="a warning", records=records)
        with FakeBridge(attached, answer):
            assert main(["sleeper", "list", "--host", PEER, "--json"]) == 0
        out, err = capsys.readouterr()
        assert json.loads(out) == records
        assert err == f"[{PEER}] a warning\n"  # the target's stderr is never dropped

    def test_list_json_not_ok_prints_nothing_on_stdout(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Owner, 2026-12-10 (#86): the text, prefixed, on stderr, and the mapped code."""
        with FakeBridge(attached, result("refused", stderr="refused: off")):
            assert main(["sleeper", "list", "--host", PEER, "--json"]) == 4
        out, err = capsys.readouterr()
        assert out == ""
        assert err == f"[{PEER}] refused: off\n"


class TestAnUnreadableReply:
    """Owner, 2026-12-10 (#86): print what text it has; exit 1 on a non-zero int exit, else 3."""

    def test_an_unknown_outcome_with_a_nonzero_exit(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with FakeBridge(attached, result("partial", exit_code=5, stdout="did half")):
            assert main(["sleeper", "wake", "--host", PEER, "X"]) == 1
        out, err = capsys.readouterr()
        assert out == f"[{PEER}] did half\n"
        assert "an outcome this spanreed does not know ('partial')" in err

    @pytest.mark.parametrize("exit_code", [0, None, True, "1"])
    def test_an_unknown_outcome_otherwise_is_outcome_unknown(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str], exit_code: object
    ) -> None:
        with FakeBridge(attached, result("new", exit=exit_code)):
            assert main(["sleeper", "wake", "--host", PEER, "X"]) == 3
        assert "Whether it ran is not known" in capsys.readouterr().err

    def test_a_known_outcome_with_missing_fields_never_exits_0(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def answer(frame: dict[str, Any]) -> dict[str, Any]:
            return {"request_id": frame["request_id"], "outcome": "ok", "exit": 0}

        with FakeBridge(attached, answer):
            assert main(["sleeper", "wake", "--host", PEER, "X"]) == 3
        assert "no readable stdout" in capsys.readouterr().err

    def test_list_json_ok_without_records(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with FakeBridge(attached, result("ok", stdout="nap  ASLEEP")):
            assert main(["sleeper", "list", "--host", PEER, "--json"]) == 3
        out, err = capsys.readouterr()
        assert out == "" and "no readable records" in err
        assert f"[{PEER}] nap  ASLEEP" in err

    @pytest.mark.parametrize(
        ("answer", "code"),
        [
            (result("weird", exit_code=1, stdout="hello"), 1),
            (result("failed", stdout="x", stderr=None), 1),
            (result("ok", exit_code=None, exit=None, stdout="x", stderr=None), 3),
        ],
    )
    def test_list_json_unreadable_keeps_stdout_empty(
        self,
        attached: StateStore,
        capsys: pytest.CaptureFixture[str],
        answer: Callable[..., Any],
        code: int,
    ) -> None:
        """Owner answer 4: under --json, stdout carries only an ``ok`` answer's records."""
        with FakeBridge(attached, answer):
            assert main(["sleeper", "list", "--host", PEER, "--json"]) == code
        out, err = capsys.readouterr()
        assert out == ""
        assert f"[{PEER}] " in err

    def test_a_reply_file_that_is_not_json(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with FakeBridge(attached, lambda _frame: "{not json"):
            assert main(["sleeper", "wake", "--host", PEER, "X"]) == 3
        assert "cannot tell how it went" in capsys.readouterr().err
        assert spool_files(attached) == []


# -------------------------------------------------------- no answer in time


class TestNoAnswerInTime:
    def test_never_claimed_is_not_sent(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Step 6: ``.json`` → ``.abandoned`` wins, so nothing was sent: exit 2."""
        assert main(["sleeper", "wake", "--host", PEER, "X", "--timeout", "0.2"]) == 2
        assert "not sent" in capsys.readouterr().err
        (name,) = spool_files(attached)
        assert name.endswith(".abandoned")

    def test_sent_and_unanswered_is_outcome_unknown(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with FakeBridge(attached, None):
            assert main(["sleeper", "wake", "--host", PEER, "X", "--timeout", "0.3"]) == 3
        err = capsys.readouterr().err
        assert "sent, outcome unknown" in err
        assert f"spanreed sleeper list --host {PEER}" in err and "sleeper-ops.jsonl" in err
        (name,) = spool_files(attached)
        assert name.endswith(".abandoned")

    def test_a_reply_landing_as_it_gives_up_is_used(
        self, attached: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The reply can land between the last poll and ``.sent`` → ``.abandoned``."""
        spool = Spool(attached, PEER)
        real_rename = os.rename

        def rename(src: Any, dst: Any) -> None:
            if str(src).endswith(".sent"):
                request_id = Path(src).name.removesuffix(".sent")
                spool.accept_result(result("ok")({"request_id": request_id}))
            real_rename(src, dst)

        monkeypatch.setattr(sleeper_request.os, "rename", rename)
        with FakeBridge(attached, None):
            assert main(["sleeper", "wake", "--host", PEER, "X", "--timeout", "0.3"]) == 0
        assert spool_files(attached) == []

    def test_neither_rename_wins_is_outcome_unknown(
        self, attached: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The bridge already expired it, so whether it was sent can't be told."""
        real_sleep = time.sleep

        def bridge_expires(seconds: float) -> None:
            for path in spool_dir(attached).glob("*.json"):
                path.rename(path.with_suffix(".abandoned"))
            real_sleep(seconds)

        monkeypatch.setattr(sleeper_request.time, "sleep", bridge_expires)
        assert main(["sleeper", "wake", "--host", PEER, "X", "--timeout", "0.2"]) == 3

    def test_ctrl_c_leaves_the_request_and_says_when_it_expires(
        self,
        attached: StateStore,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Owner, 2026-12-10 (#86): no traceback, exit 3, the request expires on its own."""

        def interrupt(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(sleeper_request.time, "sleep", interrupt)
        assert main(["sleeper", "wake", "--host", PEER, "X"]) == 3
        (name,) = spool_files(attached)
        request_id = name.removesuffix(".json")
        err = capsys.readouterr().err
        assert f"request {request_id} left in the spool; it expires at " in err


# ----------------------------------------------------------------- attach


@pytest.fixture
def listing(attached: StateStore) -> Iterator[Callable[[list[dict[str, Any]]], FakeBridge]]:
    bridges: list[FakeBridge] = []

    def start(records: list[dict[str, Any]]) -> FakeBridge:
        fake = FakeBridge(attached, result("ok", stdout="the list", records=records))
        bridges.append(fake.__enter__())
        return fake

    yield start
    for fake in bridges:
        fake.__exit__()


class TestAttachHost:
    def test_awake_prints_the_ssh_command(
        self,
        listing: Callable[[list[dict[str, Any]]], FakeBridge],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fake = listing([{"name": "X", "state": "awake", "tmux_session": "spanreed-X-7"}])
        assert main(["sleeper", "attach", "--host", PEER, "X"]) == 2
        assert fake.frames[0]["op"] == "list"
        assert capsys.readouterr().out == (
            f"[{PEER}] sleeper X is awake in tmux session spanreed-X-7. Attach from a shell on "
            f"{PEER}:\n"
            f"  ssh -t {PEER} tmux attach -t spanreed-X-7\n"
            f"(that needs an ssh path to {PEER}; if there is none, attach at {PEER} itself)\n"
        )

    def test_asleep_suggests_wake(
        self,
        listing: Callable[[list[dict[str, Any]]], FakeBridge],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        listing([{"name": "X", "state": "asleep", "tmux_session": None}])
        assert main(["sleeper", "attach", "--host", PEER, "X"]) == 2
        out = capsys.readouterr().out
        assert out.startswith(f"[{PEER}] sleeper X is asleep")
        assert f"`spanreed sleeper wake --host {PEER} X`" in out

    def test_no_such_sleeper(
        self,
        listing: Callable[[list[dict[str, Any]]], FakeBridge],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        listing([{"name": "other", "state": "asleep"}])
        assert main(["sleeper", "attach", "--host", PEER, "X"]) == 1
        err = capsys.readouterr().err
        assert f"[{PEER}] the list" in err and "there is no sleeper named 'X'" in err

    def test_not_ok_exits_as_list_would(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with FakeBridge(attached, result("refused", stderr="refused: off")):
            assert main(["sleeper", "attach", "--host", PEER, "X"]) == 4
        assert capsys.readouterr().err == f"[{PEER}] refused: off\n"

    def test_unreadable_records_are_never_ok(
        self, attached: StateStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with FakeBridge(attached, result("ok", records=["not an object"])):
            assert main(["sleeper", "attach", "--host", PEER, "X"]) == 3
        assert "no readable records" in capsys.readouterr().err
