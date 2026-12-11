"""Tests for the Codex worker.

``codex`` is not installed on this machine or on CI, so everything here runs
against the stub app-server in ``test_codex_client.py`` — the stdlib RFC 6455
server on a unix socket. It is imported rather than re-implemented: a second
stub would be a second thing to keep honest, and this one already encodes the
protocol's sharp edges (server→client requests answered on their own thread,
notifications interleaved with responses).

Most of these exist because of a specific way this worker could be silently
wrong:

- ``--cwd`` missing → refuse. It is the only bound on an unauthenticated
  sender's ability to run commands.
- ``--mode full`` → warn at startup **and on every turn**. The owner allowed
  the mode on condition the warning is impossible to miss.
- ``--mode ask`` → refuse to start without a TTY, then prompt on the terminal
  and block there. A worker with nobody to ask blocks forever while looking
  healthy in the registry.
- approvals → both outcomes in the log file. An auto-approved command that
  appears nowhere is the one that cannot be reviewed.
- ``effort`` → on ``turn/start``, never on ``thread/start``, which accepts it
  and ignores it.
- a turn that fails → the sender gets the error. Silence leaves a peer blocked
  on a reply that is never coming.
- auth refresh → answered from ``auth.json``, and the token value never reaches
  the log.
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from spanreed import cli
from spanreed.codex_approvals import CONFINED_MODES, MODES, SANDBOX_ESCAPE, SANDBOX_MODES
from spanreed.codex_worker import (
    AGENT_MESSAGE_DELTA,
    ANSWERED_BY,
    ASK_BLOCKED_NOTICE,
    AUTH_TOKENS_REFRESH,
    BOUNDARY_BY_MODE,
    FULL_ACCESS_BANNER,
    RATE_LIMITS_UPDATED,
    THREAD_STATUS_CHANGED,
    CodexWorker,
    NoTerminalForAskMode,
    WorkerConfig,
    no_terminal_for_ask,
)
from spanreed.protocol import Message
from spanreed.store import StateStore
from tests.unit.retracted_claims import FORBIDDEN_IN_EMITTED_STRINGS, RETRACTED_IN_PROSE
from tests.unit.test_codex_client import Handler, StubServer

SENDER = "agent-sender"
THREAD_ID = "t-worker-1"
SECRET_TOKEN = "sk-not-a-real-token-but-treat-it-like-one"

TurnStream = Callable[[StubServer, dict[str, Any]], None]
MakeWorker = Callable[..., tuple[StubServer, CodexWorker]]


# ------------------------------------------------------------- stub wiring


def app_server(turn: TurnStream | None = None) -> Handler:
    """A stub that answers the calls a worker makes.

    ``turn`` runs once ``turn/start`` has been accepted and owns everything the
    turn streams; the default streams one agent message and completes.
    """

    def stream_hello(stub: StubServer, msg: dict[str, Any]) -> None:
        stub.notify(AGENT_MESSAGE_DELTA, {"delta": "looks "})
        stub.notify(AGENT_MESSAGE_DELTA, {"delta": "good to me"})
        stub.notify("turn/completed", {"usage": {"input": 1}})

    streaming = turn if turn is not None else stream_hello

    def handler(stub: StubServer, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method == "initialize":
            stub.reply(msg["id"], {"serverInfo": {"name": "stub-app-server", "version": "0"}})
        elif method == "thread/start":
            stub.reply(msg["id"], {"threadId": THREAD_ID})
        elif method == "turn/start":
            # turn/start returns on *acceptance*; the output arrives afterwards
            # as notifications.
            stub.reply(msg["id"], {"status": "inProgress"})
            streaming(stub, msg)
        else:
            stub.reply(msg["id"], {"ok": method})

    return handler


class FakeTerminal(io.StringIO):
    """A stdin that claims to be a terminal and answers a scripted queue.

    ``ask`` mode reads from stdin and blocks there forever, so a test cannot use
    the real one: a wrong answer here is a hung suite rather than a failure.
    Exhausting the queue is EOF, which is also the "the operator's terminal went
    away" case the worker has to survive — one object covers both because they
    are the same event.
    """

    def __init__(self, *answers: str) -> None:
        super().__init__("".join(f"{answer}\n" for answer in answers))

    def isatty(self) -> bool:
        return True


class CapturingTerminal(io.StringIO):
    """A stream that captures what is written AND reports itself a terminal.

    The guard requires BOTH stdin and the prompt stream to be TTYs, because the
    prompt travels on stderr and the answer on stdin -- checking only stdin left
    the wedge one stream over. A plain StringIO used as prompt_out is therefore
    correctly refused, which is why these tests need this rather than StringIO.
    """

    def isatty(self) -> bool:
        return True


GRANULAR: dict[str, Any] = {
    # The granular AskForApproval object `ask` sends, written out here rather
    # than imported from the code it checks: a test that asserts a constant
    # equals itself cannot fail. The schema-conformance test below is the other
    # half -- this pins what is SENT, that one pins that it is LEGAL.
    "granular": {
        "sandbox_approval": True,
        "mcp_elicitations": True,
        "rules": True,
        "request_permissions": False,
        "skill_approval": False,
    }
}


def frames(stub: StubServer, method: str) -> list[dict[str, Any]]:
    """Every frame of one method the worker sent, in order."""
    return [m for m in stub.received if m.get("method") == method]


def params_of(stub: StubServer, method: str) -> dict[str, Any]:
    """Params of the first frame of ``method``."""
    return frames(stub, method)[0]["params"]


def turn_text(frame: dict[str, Any]) -> str:
    """The text a ``turn/start`` frame carried."""
    return str(frame["params"]["input"][0]["text"])


def register_sender(store: StateStore) -> None:
    """Put the sender on the registry — a reply to an unknown id is refused."""
    store.register_agent(name="sender", working_dir="/tmp", pid=os.getpid(), agent_id=SENDER)


def mail(store: StateStore, worker: CodexWorker, body: str) -> Message:
    return store.send_message(from_agent=SENDER, to_agent=worker.config.agent_id, body=body)


def replies(store: StateStore) -> list[Message]:
    return store.recv_messages(SENDER)


def log_of(worker: CodexWorker) -> str:
    return worker.log.path.read_text()


# ------------------------------------------------------------------- --cwd


class TestCwdIsRequired:
    """``--cwd`` has no default — not $HOME, not the process cwd, not whatever
    config.toml marks trusted. The machine this design was validated on marks
    all of $HOME trusted, so an inherited default hands over the home dir."""

    def test_cli_refuses_without_cwd(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["codex", "--name", "reviewer"]) == 2
        err = capsys.readouterr().err
        assert "--cwd is required and has no default" in err
        # The refusal has to carry the reason, not just the rule.
        assert "authenticate" in err

    def test_cli_refuses_a_cwd_that_is_not_a_directory(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        missing = tmp_path / "nope"
        assert cli.main(["codex", "--name", "r", "--cwd", str(missing)]) == 2
        assert "existing directory" in capsys.readouterr().err

    def test_config_refuses_a_missing_directory(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="existing directory"):
            WorkerConfig(name="reviewer", cwd=tmp_path / "gone")

    def test_config_resolves_cwd_to_an_absolute_path(
        self, monkeypatch: pytest.MonkeyPatch, worker_cwd: Path
    ) -> None:
        """A relative --cwd resolved later would be resolved against the wrong
        process's directory; codex_approvals.contains() refuses one outright."""
        monkeypatch.chdir(worker_cwd.parent)
        config = WorkerConfig(name="reviewer", cwd=Path(worker_cwd.name))
        assert config.cwd == worker_cwd.resolve()

    def test_bad_mode_is_refused(self, worker_cwd: Path) -> None:
        with pytest.raises(ValueError, match="--mode"):
            WorkerConfig(name="reviewer", cwd=worker_cwd, mode="yolo")

    def test_the_retired_mode_names_are_refused_rather_than_silently_accepted(
        self, worker_cwd: Path
    ) -> None:
        """`workspace` and `danger` were the names until the modes were made to
        mirror Codex's own. A stale invocation must fail loudly rather than fall
        through to a default -- `danger` silently becoming `auto` would confine a
        worker its operator believes is unconfined, and `workspace` silently
        becoming `auto` is the harmless direction of the same defect."""
        for retired in ("workspace", "danger"):
            with pytest.raises(ValueError, match="--mode"):
                WorkerConfig(name="reviewer", cwd=worker_cwd, mode=retired)


# ------------------------------------------------------------------ startup


class TestStartup:
    def test_thread_start_sends_sandbox_mode_not_sandbox_policy(
        self, make_worker: MakeWorker
    ) -> None:
        """ClientRequest.json: thread/start takes `sandbox` (a SandboxMode
        *enum*); the SandboxPolicy *object* belongs on turn/start under
        `sandboxPolicy`. Sending the object under the enum's name is the kind of
        mistake app-server accepts and ignores."""
        stub, _worker = make_worker()
        params = params_of(stub, "thread/start")
        assert params["sandbox"] == "workspace-write"
        assert "sandboxPolicy" not in params
        assert params["approvalPolicy"] == "on-request"
        assert params["cwd"] == str(_worker.config.cwd)

    @pytest.mark.parametrize(
        ("mode", "sandbox", "policy", "sandbox_policy_type"),
        [
            ("ask", "workspace-write", GRANULAR, "workspaceWrite"),
            ("auto", "workspace-write", "on-request", "workspaceWrite"),
            ("full", "danger-full-access", "never", "dangerFullAccess"),
        ],
    )
    def test_mode_maps_to_the_schema_values_at_BOTH_levels(
        self,
        make_worker: MakeWorker,
        store: StateStore,
        mode: str,
        sandbox: str,
        policy: Any,
        sandbox_policy_type: str,
    ) -> None:
        """Both sandbox levels, per mode, in one place.

        `sandbox` (the SandboxMode enum on thread/start) and `sandboxPolicy`
        (the SandboxPolicy object on turn/start) are different parameters, and a
        run on 2026-09-17 measured the turn-level object ALONE confining
        nothing. A test that checked only the thread level would have passed
        against a worker that sent no policy at all, and vice versa.
        """
        stub, worker = make_worker(mode=mode)
        params = params_of(stub, "thread/start")
        assert (params["sandbox"], params["approvalPolicy"]) == (sandbox, policy)
        register_sender(store)
        mail(store, worker, "one")
        worker.run(max_polls=1)
        assert params_of(stub, "turn/start")["sandboxPolicy"]["type"] == sandbox_policy_type

    def test_instructions_are_additive_developer_instructions(
        self, make_worker: MakeWorker
    ) -> None:
        """`developerInstructions`, not `baseInstructions`: the latter replaces
        Codex's built-in agent prompt, so a one-line persona would strip the
        model's tool guidance."""
        stub, _worker = make_worker(instructions="Be terse. Review Kotlin only.")
        params = params_of(stub, "thread/start")
        assert "baseInstructions" not in params
        assert "Be terse. Review Kotlin only." in params["developerInstructions"]
        assert "Spanreed bus worker" in params["developerInstructions"]

    def test_worker_registers_on_the_bus(self, make_worker: MakeWorker, store: StateStore) -> None:
        _stub, worker = make_worker()
        agents = {a.agent_id: a for a in store.list_agents()}
        entry = agents[worker.config.agent_id]
        assert entry.name == "reviewer"
        assert entry.working_dir == str(worker.config.cwd)
        assert entry.pid == os.getpid()
        assert entry.status == "idle"

    def test_close_leaves_the_bus(self, make_worker: MakeWorker, store: StateStore) -> None:
        _stub, worker = make_worker()
        worker.close()
        assert all(a.agent_id != worker.config.agent_id for a in store.list_agents())

    def test_restart_starts_a_fresh_thread(self, make_worker: MakeWorker) -> None:
        """A restarted worker does not resume the old thread (owner decision)."""
        stub, _worker = make_worker()
        assert "thread/resume" not in stub.methods
        assert len(frames(stub, "thread/start")) == 1


class TestFullMode:
    """`--mode full` is allowed with any sender, but must warn loudly — at
    startup *and* on every turn. That was the owner's explicit choice, and it
    survived the rename from `danger`: the mode is Codex's, the warning is
    this project's."""

    def test_warns_at_startup(self, make_worker: MakeWorker) -> None:
        _stub, worker = make_worker(mode="full")
        assert FULL_ACCESS_BANNER in log_of(worker)
        assert "MODE=full: sandbox=danger-full-access, approvalPolicy=never" in log_of(worker)

    def test_warns_again_on_every_turn(self, make_worker: MakeWorker, store: StateStore) -> None:
        _stub, worker = make_worker(mode="full")
        register_sender(store)
        mail(store, worker, "first")
        mail(store, worker, "second")
        worker.run(max_polls=1)
        # Once at startup, once per turn: a log the owner scrolls through must
        # say what mode the command they are reading ran under.
        assert log_of(worker).count(FULL_ACCESS_BANNER) == 3

    def test_confined_modes_do_not_warn(self, make_worker: MakeWorker) -> None:
        for mode in CONFINED_MODES:
            _stub, worker = make_worker(mode=mode)
            assert "MODE=full" not in log_of(worker), mode


class TestAskModeNeedsATerminal:
    """`ask` refuses to start where there is nobody to ask (owner, 2026-09-17).

    The failure it prevents is the one this project keeps paying for: the worker
    would register, report `idle`, accept mail, and then block on its first
    approval forever — with no timeout, because not-auto-declining is the other
    half of the same decision. Healthy in the registry, wedged in fact.
    """

    def test_the_predicate_answers_per_mode(self) -> None:
        # Only `ask` needs one: `auto` answers approvals itself and `full` is
        # never asked, so both are legitimately headless — which is the normal
        # way a worker runs.
        tty = FakeTerminal()
        assert no_terminal_for_ask("ask", io.StringIO(), tty) is not None
        assert no_terminal_for_ask("ask", tty, tty) is None
        # BOTH streams, not just stdin. A TTY stdin with a redirected prompt is
        # the `2> worker.log` invocation, and it must be refused too.
        assert no_terminal_for_ask("ask", tty, io.StringIO()) is not None
        for headless in ("auto", "full"):
            assert no_terminal_for_ask(headless, io.StringIO(), io.StringIO()) is None, headless

    def test_the_refusal_names_the_stream_that_actually_failed(self) -> None:
        """`is not None` does not check WHICH stream the message blames.

        The message is built by filling a `{stream}` field in ASK_NO_TTY. The
        earlier form substituted a phrase with `str.replace`, which silently
        no-ops if the sentence is reworded -- and the failure mode is a `2>
        worker.log` worker told its *stdin* is the problem, sending the
        operator to fix the one stream that was fine.
        """
        tty = FakeTerminal()
        piped_stdin = no_terminal_for_ask("ask", io.StringIO(), tty)
        redirected_prompt = no_terminal_for_ask("ask", tty, io.StringIO())
        assert piped_stdin is not None and redirected_prompt is not None
        assert "stdin is not a TTY" in piped_stdin
        assert "the prompt stream is not a TTY" in redirected_prompt
        # Distinct messages, and neither still carries the unfilled field.
        assert piped_stdin != redirected_prompt
        assert "{stream}" not in piped_stdin + redirected_prompt
        # stdin is checked first, so a run with neither stream on a terminal
        # reports stdin rather than silently blaming whichever came last.
        both_bad = no_terminal_for_ask("ask", io.StringIO(), io.StringIO())
        assert both_bad is not None and "stdin is not a TTY" in both_bad

    def test_a_closed_stdin_is_not_a_terminal(self) -> None:
        # A detached or closed stream raises from isatty() rather than
        # answering False. Letting that escape would turn a refusal into a
        # traceback on the one machine whose only channel back is a paste.
        closed = io.StringIO()
        closed.close()
        assert no_terminal_for_ask("ask", closed, FakeTerminal()) is not None

    def test_the_worker_refuses_to_start_and_leaves_no_registry_row(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        _stub, worker = make_worker(mode="ask", prompt_in=io.StringIO(), start=False)
        with pytest.raises(NoTerminalForAskMode):
            worker.start()
        assert all(a.agent_id != worker.config.agent_id for a in store.list_agents())
        assert "REFUSING TO START" in log_of(worker)

    def test_serve_exits_non_zero_with_the_reason_and_no_app_server_dump(
        self, make_worker: MakeWorker, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Exit 1 and a sentence. NOT through the FAILED TO START arm: nothing
        was spawned, so that arm's page of empty app-server capture would bury a
        one-line configuration error under evidence about a process that does
        not exist."""
        _stub, worker = make_worker(mode="ask", prompt_in=io.StringIO(), start=False)
        assert worker.serve() == 1
        err = capsys.readouterr().err
        assert "--mode ask needs a terminal to ask at" in err
        assert "block on its first approval forever while still looking healthy" in err
        assert "FAILED TO START" not in log_of(worker)

    def test_the_cli_refuses_before_anything_is_spawned(
        self, worker_cwd: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO())
        assert cli.main(["codex", "--name", "r", "--cwd", str(worker_cwd), "--mode", "ask"]) == 2
        err = capsys.readouterr().err
        assert "--mode ask needs a terminal to ask at" in err

    def test_the_cli_runs_ask_when_stdin_is_a_terminal(
        self, worker_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The other half: a guard that refuses everything is not a guard. With a
        terminal present the command gets all the way to connecting to an
        app-server, and fails there instead — on a connect that is stubbed out,
        so no `codex` is spawned on a machine that happens to have one."""
        # Both streams, since the guard now checks both: the CLI constructs the
        # worker with no explicit prompt stream, so it falls back to sys.stderr.
        monkeypatch.setattr("sys.stdin", FakeTerminal())
        monkeypatch.setattr("sys.stderr", CapturingTerminal())

        def no_server(self: Any) -> dict[str, Any]:
            raise RuntimeError("stubbed: this test does not spawn a real app-server")

        monkeypatch.setattr("spanreed.codex_client.CodexClient.connect", no_server)
        assert cli.main(["codex", "--name", "r", "--cwd", str(worker_cwd), "--mode", "ask"]) == 1
        log = (worker_cwd.parent / "spanreed-state" / "codex" / "r.log").read_text()
        assert "FAILED TO START" in log, "it did not get as far as the app-server"
        assert "this test does not spawn a real app-server" in log


class TestAskModePromptsTheOperator:
    """Every approval goes to the terminal, and the operator's answer is the
    verdict — not a confirmation of the worker's own."""

    def test_a_yes_approves_a_request_the_worker_would_have_declined(
        self, make_worker: MakeWorker, store: StateStore, worker_cwd: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        out = CapturingTerminal()
        stub, worker = make_worker(
            app_server(_approval_turn(str(worker_cwd), str(outside))),
            mode="ask",
            prompt_in=FakeTerminal("y", "y"),
            prompt_out=out,
        )
        register_sender(store)
        mail(store, worker, "do the thing")
        worker.run(max_polls=1)

        # Both approved, including the one decide() would have refused for
        # being outside --cwd: in this mode the operator decides.
        assert [r["result"]["decision"] for r in stub.client_replies] == ["approved", "approved"]
        assert "APPROVE execCommandApproval" in log_of(worker)
        assert "APPROVED BY THE OPERATOR at the worker's terminal" in log_of(worker)
        # And the operator saw what they were approving.
        printed = out.getvalue()
        assert "rm -rf junk" in printed
        assert "execCommandApproval" in printed
        assert str(outside) in printed

    def test_a_no_declines_a_request_the_worker_would_have_approved(
        self, make_worker: MakeWorker, store: StateStore, worker_cwd: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        stub, worker = make_worker(
            app_server(_approval_turn(str(worker_cwd), str(outside))),
            mode="ask",
            prompt_in=FakeTerminal("n", "n"),
        )
        register_sender(store)
        mail(store, worker, "do the thing")
        worker.run(max_polls=1)
        assert [r["result"]["decision"] for r in stub.client_replies] == ["abort", "abort"]
        assert "DECLINED BY THE OPERATOR at the worker's terminal" in log_of(worker)

    def test_the_prompt_says_the_worker_and_its_queue_are_blocked(
        self, make_worker: MakeWorker, store: StateStore, worker_cwd: Path
    ) -> None:
        """Rule 7, and the owner's decision that this waits indefinitely: the
        cost of the choice is printed rather than discovered."""
        out = CapturingTerminal()
        _stub, worker = make_worker(
            app_server(_approval_turn(str(worker_cwd), str(worker_cwd))),
            mode="ask",
            prompt_in=FakeTerminal("y", "y"),
            prompt_out=out,
        )
        register_sender(store)
        mail(store, worker, "go")
        worker.run(max_polls=1)
        printed = out.getvalue()
        assert ASK_BLOCKED_NOTICE in printed
        assert "THE WORKER IS BLOCKED AND WILL WAIT HERE INDEFINITELY" in printed
        assert "every message queued behind it waits too" in printed
        assert "Approve this? [y/n]: " in printed

    def test_an_unreadable_answer_is_re_asked_rather_than_guessed_at(
        self, make_worker: MakeWorker, worker_cwd: Path
    ) -> None:
        """A stray newline in a terminal the operator is also typing into must
        not become an approval."""
        out = CapturingTerminal()
        _stub, worker = make_worker(
            mode="ask", prompt_in=FakeTerminal("", "maybe", "Y"), prompt_out=out
        )
        reply = worker.handle_server_request(
            "execCommandApproval", {"command": ["ls"], "cwd": str(worker_cwd)}
        )
        assert reply == {"decision": "approved"}
        assert out.getvalue().count("Approve this? [y/n]: ") == 3
        assert "'maybe' is not an answer" in out.getvalue()

    def test_a_terminal_that_goes_away_declines_and_says_it_was_not_asked(
        self, make_worker: MakeWorker, worker_cwd: Path
    ) -> None:
        """EOF is not a timeout and not an answer. There is no longer anybody to
        ask, and no amount of waiting produces one, so the request fails closed —
        and the log says, in full, that nobody answered it."""
        out = CapturingTerminal()
        _stub, worker = make_worker(mode="ask", prompt_in=FakeTerminal(), prompt_out=out)
        reply = worker.handle_server_request(
            "execCommandApproval", {"command": ["ls"], "cwd": str(worker_cwd)}
        )
        assert reply == {"decision": "abort"}
        log = log_of(worker)
        assert "DECLINED WITHOUT BEING ASKED" in log
        assert "This is not a timeout and not the operator's answer" in log
        assert "DECLINE execCommandApproval" in log

    def test_a_permissions_request_is_an_empty_grant_and_never_prompted(
        self, make_worker: MakeWorker, worker_cwd: Path
    ) -> None:
        """Owner decision 2026-12-10 (#159): answer with {"permissions": {}}.
        0.176.0's response schema has no `decision` field. The operator is not
        asked even in ask mode, because the answer is an empty grant whatever
        they say, and a prompt would log an APPROVED that granted nothing."""
        out = CapturingTerminal()
        _stub, worker = make_worker(mode="ask", prompt_in=FakeTerminal("y"), prompt_out=out)
        reply = worker.handle_server_request(
            "item/permissions/requestApproval",
            {"permissions": {"network": {"enabled": True}}, "cwd": str(worker_cwd)},
        )
        assert reply == {"permissions": {}}
        assert "Approve this?" not in out.getvalue()
        log = log_of(worker)
        assert "DECLINE item/permissions/requestApproval" in log
        assert "TO THE OPERATOR" not in log

    def test_every_prompt_and_answer_reaches_the_approval_log(
        self, make_worker: MakeWorker, worker_cwd: Path
    ) -> None:
        """ "Every prompt and answer goes to the approval log like any other
        decision" — so the file shows the question as well as the verdict."""
        _stub, worker = make_worker(mode="ask", prompt_in=FakeTerminal("y"))
        worker.handle_server_request(
            "execCommandApproval", {"command": ["git", "push"], "cwd": str(worker_cwd)}
        )
        log = log_of(worker)
        assert "PUTTING execCommandApproval TO THE OPERATOR and blocking until" in log
        assert "the operator answered APPROVED" in log
        assert "[codex-approval] APPROVE execCommandApproval subject=git push" in log

    def test_a_slow_operator_does_not_lose_the_turn(
        self, make_worker: MakeWorker, store: StateStore, worker_cwd: Path
    ) -> None:
        """The prompt waits indefinitely, so the turn's deadline must not be
        running while it waits.

        The deadline measures the SERVER's silence. Time spent inside this
        worker's own approval handler is not silence, and without crediting it
        back an ask-mode worker would take the operator's answer and then tell
        the sender the turn never finished — turning "waits indefinitely" into
        "waits indefinitely and then throws the turn away".
        """

        class SlowOperator(FakeTerminal):
            def readline(self, size: int = -1) -> str:  # type: ignore[override]
                time.sleep(0.5)
                return super().readline(size)

        def ask_then_answer(stub: StubServer, msg: dict[str, Any]) -> None:
            stub.ask("slow-1", "execCommandApproval", {"command": ["ls"], "cwd": str(worker_cwd)})
            stub.wait_for(lambda: bool(stub.client_replies))
            stub.notify(AGENT_MESSAGE_DELTA, {"delta": "done"})
            stub.notify("turn/completed", {})

        _stub, worker = make_worker(
            app_server(ask_then_answer), mode="ask", prompt_in=SlowOperator("y")
        )
        # Shorter than the operator takes, so the turn can only complete if that
        # time is not charged against it.
        worker.client.turn_timeout = 0.3
        register_sender(store)
        mail(store, worker, "go")
        worker.run(max_polls=1)
        (reply,) = replies(store)
        assert "did not finish" not in reply.body
        assert reply.body == "done", "the turn was abandoned while the operator read the prompt"

    def test_the_other_modes_do_not_prompt(self, make_worker: MakeWorker, worker_cwd: Path) -> None:
        """A prompt in `auto` would block a worker whose whole point is that it
        does not need anybody, and `full` is never asked at all."""
        for mode in ("auto", "full"):
            out = CapturingTerminal()
            _stub, worker = make_worker(mode=mode, prompt_out=out, prompt_in=FakeTerminal("y"))
            worker.handle_server_request(
                "execCommandApproval", {"command": ["ls"], "cwd": str(worker_cwd)}
            )
            assert out.getvalue() == "", mode


# ---------------------------------------------------------------- approvals


def _approval_turn(inside: str, outside: str) -> TurnStream:
    """A turn that asks for one command inside --cwd and one outside it."""

    def stream(stub: StubServer, msg: dict[str, Any]) -> None:
        stub.ask("ap-1", "execCommandApproval", {"command": ["ls", "-la"], "cwd": inside})
        stub.wait_for(lambda: len(stub.client_replies) >= 1)
        stub.ask("ap-2", "execCommandApproval", {"command": ["rm", "-rf", "junk"], "cwd": outside})
        stub.wait_for(lambda: len(stub.client_replies) >= 2)
        stub.notify("turn/completed", {})

    return stream


class TestApprovals:
    def test_inside_cwd_approved_outside_declined_and_both_logged(
        self, make_worker: MakeWorker, store: StateStore, worker_cwd: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        stub, worker = make_worker(app_server(_approval_turn(str(worker_cwd), str(outside))))
        register_sender(store)
        mail(store, worker, "do the thing")
        worker.run(max_polls=1)

        decisions = [r["result"]["decision"] for r in stub.client_replies]
        # execCommandApproval is v1, whose response type is ReviewDecision:
        # approved | approved_for_session | approved_mcp_policy_amendment |
        # timed_out | abort. There is no "decline" in it at all -- the negative
        # is `abort`. This test previously asserted ["approve", "decline"],
        # neither of which is a member of that enum, so it was pinning the bug
        # in place: a server given an invalid value errors or ignores it, and
        # the worker logs an approval that never took effect.
        assert decisions == ["approved", "abort"]

        log = log_of(worker)
        assert "APPROVE execCommandApproval" in log
        assert "DECLINE execCommandApproval" in log
        # The log has to name *what* ran, not just that something did.
        assert "ls -la" in log
        assert "rm -rf junk" in log
        assert str(outside) in log

    def test_elicitation_is_declined_with_an_action(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """A worker has no human, so an elicitation cannot be answered. Silence
        would hang the turn forever — there is no server-side timeout."""

        def stream(stub: StubServer, msg: dict[str, Any]) -> None:
            stub.ask(
                "el-1",
                "mcpServer/elicitation/request",
                {"mode": "form", "message": "Which branch?", "requestedSchema": {}},
            )
            stub.wait_for(lambda: bool(stub.client_replies))
            stub.notify("turn/completed", {})

        stub, worker = make_worker(app_server(stream))
        register_sender(store)
        mail(store, worker, "ship it")
        worker.run(max_polls=1)
        assert stub.client_replies[0]["result"] == {"action": "decline"}
        assert "mcpServer/elicitation/request" in log_of(worker)

    def test_unknown_server_request_is_refused_not_dropped(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        def stream(stub: StubServer, msg: dict[str, Any]) -> None:
            stub.ask("x-1", "some/methodNobodyImplements", {})
            stub.wait_for(lambda: bool(stub.client_replies))
            stub.notify("turn/completed", {})

        stub, worker = make_worker(app_server(stream))
        register_sender(store)
        mail(store, worker, "hello")
        worker.run(max_polls=1)
        assert stub.client_replies[0]["error"]["code"] == -32601
        assert "unhandled server request" in log_of(worker)


# -------------------------------------------------------------------- turns


class TestTurns:
    def test_effort_rides_on_turn_start_and_never_on_thread_start(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """thread/start accepts `effort` and ignores it, so a worker-level
        effort has to be re-applied on every turn or it is silently absent."""
        stub, worker = make_worker(effort="medium", model="gpt-5.6-sol")
        register_sender(store)
        mail(store, worker, "one")
        mail(store, worker, "two")
        worker.run(max_polls=1)

        assert "effort" not in params_of(stub, "thread/start")
        assert params_of(stub, "thread/start")["model"] == "gpt-5.6-sol"
        turns = frames(stub, "turn/start")
        assert len(turns) == 2
        for turn in turns:
            assert turn["params"]["effort"] == "medium"
            assert turn["params"]["model"] == "gpt-5.6-sol"

    def test_turn_carries_the_scoped_sandbox_policy(
        self, make_worker: MakeWorker, store: StateStore, worker_cwd: Path
    ) -> None:
        """Only the turn-level policy object carries writableRoots, which is
        what scopes writes to --cwd."""
        stub, worker = make_worker()
        register_sender(store)
        mail(store, worker, "one")
        worker.run(max_polls=1)
        policy = params_of(stub, "turn/start")["sandboxPolicy"]
        assert policy["type"] == "workspaceWrite"
        assert policy["writableRoots"] == [str(worker_cwd)]
        assert policy["networkAccess"] is False

    def test_reply_goes_back_to_the_sender(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        _stub, worker = make_worker()
        register_sender(store)
        original = mail(store, worker, "review the diff")
        assert worker.run(max_polls=1) == 1

        (reply,) = replies(store)
        assert reply.body == "looks good to me"
        assert reply.from_agent == worker.config.agent_id
        assert reply.to_agent == SENDER
        assert reply.in_reply_to == original.msg_id

    def test_the_turn_carries_the_body_and_says_it_is_mail(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        stub, worker = make_worker()
        register_sender(store)
        original = mail(store, worker, "please review PR 42")
        worker.run(max_polls=1)
        text = turn_text(frames(stub, "turn/start")[0])
        assert "please review PR 42" in text
        assert SENDER in text
        assert original.msg_id in text

    def test_two_messages_run_as_two_turns_in_order(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """FIFO, one turn per message, each with its own reply. Codex's native
        `steer` is deliberately not used: a steered turn produces one reply for
        two senders' messages, which the bus cannot express."""

        def echo(stub: StubServer, msg: dict[str, Any]) -> None:
            body = turn_text(msg).splitlines()[-1]
            stub.notify(AGENT_MESSAGE_DELTA, {"delta": f"echo:{body}"})
            stub.notify("turn/completed", {})

        stub, worker = make_worker(app_server(echo))
        register_sender(store)
        first = mail(store, worker, "first")
        second = mail(store, worker, "second")
        assert worker.run(max_polls=1) == 2

        turns = frames(stub, "turn/start")
        assert [turn_text(t).splitlines()[-1] for t in turns] == ["first", "second"]
        assert [(r.body, r.in_reply_to) for r in replies(store)] == [
            ("echo:first", first.msg_id),
            ("echo:second", second.msg_id),
        ]

    def test_a_message_is_not_run_twice(self, make_worker: MakeWorker, store: StateStore) -> None:
        """The cursor advances per message, so the next poll sees nothing."""
        stub, worker = make_worker()
        register_sender(store)
        mail(store, worker, "once")
        assert worker.run(max_polls=1) == 1
        assert worker.run(max_polls=1) == 0
        assert len(frames(stub, "turn/start")) == 1

    def test_status_is_idle_again_after_a_turn(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        _stub, worker = make_worker()
        register_sender(store)
        mail(store, worker, "work")
        worker.run(max_polls=1)
        entry = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert entry.status == "idle"


class TestTurnFailure:
    """`turn/failed` / `turn/aborted`: the sender gets the error. No retry —
    a retry would re-run a turn whose side effects already happened, and
    silence would leave the sender blocked on a reply that never comes."""

    @pytest.mark.parametrize("terminal", ["turn/failed", "turn/aborted"])
    def test_failure_produces_an_error_reply(
        self, make_worker: MakeWorker, store: StateStore, terminal: str
    ) -> None:
        def fail(stub: StubServer, msg: dict[str, Any]) -> None:
            stub.notify(AGENT_MESSAGE_DELTA, {"delta": "I started, then "})
            stub.notify(terminal, {"error": {"message": "model exploded"}})

        _stub, worker = make_worker(app_server(fail))
        register_sender(store)
        original = mail(store, worker, "do it")
        worker.run(max_polls=1)

        (reply,) = replies(store)
        assert terminal in reply.body
        assert "model exploded" in reply.body
        # The partial output is not thrown away: it is often the diagnosis.
        assert "I started, then" in reply.body
        assert reply.in_reply_to == original.msg_id

    def test_a_turn_that_never_ends_still_replies(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """An accepted turn with no terminal event is a partial result, not a
        completed one (spike README, run 29 called it completed)."""

        def silent(stub: StubServer, msg: dict[str, Any]) -> None:
            stub.notify("turn/started", {})

        _stub, worker = make_worker(app_server(silent))
        worker.client.turn_timeout = 0.4
        register_sender(store)
        mail(store, worker, "hang please")
        worker.run(max_polls=1)

        (reply,) = replies(store)
        assert "did not finish" in reply.body

    def test_an_empty_turn_says_so_rather_than_replying_with_nothing(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        def quiet(stub: StubServer, msg: dict[str, Any]) -> None:
            stub.notify("turn/completed", {})

        _stub, worker = make_worker(app_server(quiet))
        register_sender(store)
        mail(store, worker, "say nothing")
        worker.run(max_polls=1)
        (reply,) = replies(store)
        assert "no agent message" in reply.body

    def test_a_refused_turn_replies_with_the_error(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """app-server refusing `turn/start` must not take the worker down: the
        queue behind this message would go with it."""

        def refuse(stub: StubServer, msg: dict[str, Any]) -> None:
            method = msg.get("method")
            if method == "initialize":
                stub.reply(msg["id"], {"serverInfo": {"name": "stub"}})
            elif method == "thread/start":
                stub.reply(msg["id"], {"threadId": THREAD_ID})
            elif method == "turn/start":
                stub.reply(msg["id"], error={"code": -32600, "message": "thread is busy"})
            else:
                stub.reply(msg["id"], {"ok": method})

        _stub, worker = make_worker(refuse)
        register_sender(store)
        mail(store, worker, "go")
        worker.run(max_polls=1)
        (reply,) = replies(store)
        assert "could not start" in reply.body
        assert "thread is busy" in reply.body
        assert worker.run(max_polls=1) == 0, "the message must not be retried"

    def test_a_failed_start_returns_one_and_leaves_no_registry_row(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        def broken(stub: StubServer, msg: dict[str, Any]) -> None:
            if msg.get("method") == "initialize":
                stub.reply(msg["id"], {"serverInfo": {"name": "stub"}})
            else:
                stub.reply(msg["id"], error={"code": -32603, "message": "no model configured"})

        _stub, worker = make_worker(broken, start=False)
        assert worker.serve() == 1
        assert all(a.agent_id != worker.config.agent_id for a in store.list_agents())
        assert "FAILED TO START" in log_of(worker)

    def test_an_undeliverable_reply_is_logged_and_does_not_stop_the_worker(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """The sender deregistered while its turn ran. Losing the reply is bad;
        taking the worker down and losing the queue behind it is worse."""
        _stub, worker = make_worker()
        register_sender(store)
        mail(store, worker, "answer me")
        store.deregister_agent(SENDER)
        assert worker.run(max_polls=1) == 1
        log = log_of(worker)
        assert "COULD NOT BE DELIVERED" in log
        assert "looks good to me" in log


# ----------------------------------------------------------- the idle read


class TestIdleRead:
    """The doc claimed observed status and quota "fall out" of the
    notifications. They do not: a synchronous client only reads frames inside a
    call, so between turns an idle worker reads nothing and those notifications
    sit unread. This is that gap closed."""

    def test_status_notification_between_turns_reaches_the_registry(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)
        stub.notify(THREAD_STATUS_CHANGED, {"status": "active"})
        # No mail, so this poll is nothing but the idle read.
        assert worker.poll_once() == 0
        entry = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert entry.status == "working"
        assert "observed thread status active" in log_of(worker)

    def test_the_real_thread_status_object_reaches_the_registry(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """codex-cli 0.176.0 sends ``status`` as a ThreadStatus object, not a
        string. Reading only a string left every live transition unmapped
        (findings.md, Test 18). The payloads are copied from that run."""
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)

        def status() -> str | None:
            entry = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
            return entry.status

        stub.notify(
            THREAD_STATUS_CHANGED,
            {"threadId": "t", "status": {"type": "active", "activeFlags": ["waitingOnApproval"]}},
        )
        worker.poll_once()
        assert status() == "working", "waiting on an approval is still working"
        stub.notify(THREAD_STATUS_CHANGED, {"threadId": "t", "status": {"type": "idle"}})
        worker.poll_once()
        assert status() == "idle"
        log = log_of(worker)
        assert "observed thread status active" in log
        assert "observed thread status idle" in log
        assert "unmapped" not in log

    def test_a_status_object_with_an_unknown_type_is_logged_not_guessed(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)
        stub.notify(THREAD_STATUS_CHANGED, {"status": {"type": "notLoaded"}})
        stub.notify(THREAD_STATUS_CHANGED, {"status": {"activeFlags": []}})
        worker.poll_once()
        entry = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert entry.status == "idle", "an unknown value must not move the registry"
        assert log_of(worker).count("unmapped") == 2

    def test_system_error_is_blocked_with_the_reason_and_the_worker_stays_up(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """Owner decision 2026-12-10 (#162): systemError shows on the bus as
        blocked, with the reason, and the worker keeps running."""
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)

        def entry() -> Any:
            return next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)

        stub.notify(THREAD_STATUS_CHANGED, {"threadId": "t", "status": {"type": "systemError"}})
        worker.poll_once()
        assert entry().status == "blocked"
        assert entry().focus is not None
        assert "systemError" in entry().focus
        assert "still running" in entry().focus
        assert "bus status blocked" in log_of(worker)
        # Still up: the next poll runs, and the next transition clears both.
        stub.notify(THREAD_STATUS_CHANGED, {"threadId": "t", "status": {"type": "idle"}})
        assert worker.poll_once() == 0
        assert entry().status == "idle"
        assert entry().focus is None
        assert "cleared the reason" in log_of(worker)

    def test_a_turn_after_system_error_clears_the_reason(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """The per-turn floor is a transition too, so it must not leave a stale
        reason beside a working or idle status."""
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)
        stub.notify(THREAD_STATUS_CHANGED, {"status": {"type": "systemError"}})
        worker.poll_once()
        store.send_message(from_agent=SENDER, to_agent=worker.config.agent_id, body="hi")
        assert worker.poll_once() == 1
        e = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert e.status == "idle"
        assert e.focus is None

    def test_a_system_error_during_a_turn_survives_the_end_of_turn_floor(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """A thread most likely fails mid-turn. The end-of-turn idle is a floor,
        not an observation, so it must not wipe an observed blocked (review of
        #163, reproduced with this stub before the fix)."""

        def fails_mid_turn(stub: StubServer, msg: dict[str, Any]) -> None:
            stub.notify(THREAD_STATUS_CHANGED, {"status": {"type": "systemError"}})
            stub.notify(AGENT_MESSAGE_DELTA, {"delta": "partial"})
            stub.notify("turn/completed", {})

        stub, worker = make_worker(app_server(fails_mid_turn))
        assert stub.wait_for(lambda: stub.conn is not None)
        store.send_message(from_agent=SENDER, to_agent=worker.config.agent_id, body="hi")
        assert worker.poll_once() == 1
        e = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert e.status == "blocked"
        assert e.focus is not None and "systemError" in e.focus
        assert "leaving blocked" in log_of(worker)

    def test_clearing_the_reason_leaves_a_focus_written_since_alone(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)
        stub.notify(THREAD_STATUS_CHANGED, {"status": {"type": "systemError"}})
        worker.poll_once()
        store.set_focus(worker.config.agent_id, "written by someone after the error")
        stub.notify(THREAD_STATUS_CHANGED, {"status": {"type": "idle"}})
        worker.poll_once()
        e = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert e.status == "idle"
        assert e.focus == "written by someone after the error"

    def test_a_restarted_worker_clears_its_predecessors_reason(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        """A crashed worker never deregisters, and registration keeps focus, so
        its reason would outlive it. Seeded as a stale row from a dead pid."""
        store.register_agent(
            name="reviewer", working_dir="/w", pid=2**22 + 12345, agent_id="agent-reviewer"
        )
        store.set_focus("agent-reviewer", "BLOCKED: Codex reported systemError for thread t.")
        _stub, worker = make_worker()
        assert worker.config.agent_id == "agent-reviewer"
        e = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert e.focus is None
        assert "left by a previous run" in log_of(worker)

    def test_a_focus_the_worker_did_not_set_is_left_alone(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)
        store.set_focus(worker.config.agent_id, "set by someone else")
        stub.notify(THREAD_STATUS_CHANGED, {"status": {"type": "active", "activeFlags": []}})
        worker.poll_once()
        e = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert e.focus == "set by someone else"

    def test_rate_limits_between_turns_are_consumed_and_logged(
        self, make_worker: MakeWorker
    ) -> None:
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)
        stub.notify(RATE_LIMITS_UPDATED, {"primary": {"usedPercent": 91}})
        worker.poll_once()
        assert worker.rate_limits == {"primary": {"usedPercent": 91}}
        assert "quota" in log_of(worker)
        assert "91" in log_of(worker)

    def test_an_unmapped_status_is_logged_not_guessed(
        self, make_worker: MakeWorker, store: StateStore
    ) -> None:
        stub, worker = make_worker()
        assert stub.wait_for(lambda: stub.conn is not None)
        stub.notify(THREAD_STATUS_CHANGED, {"status": "chartreuse"})
        worker.poll_once()
        entry = next(a for a in store.list_agents() if a.agent_id == worker.config.agent_id)
        assert entry.status == "idle", "an unknown value must not move the registry"
        assert "unmapped" in log_of(worker)


# ------------------------------------------------------------ auth refresh


def write_auth(path: Path, **overrides: Any) -> Path:
    """An ``auth.json`` shaped like the real one (spike README, run 25, which
    listed its keys: ``OPENAI_API_KEY, auth_mode, last_refresh, tokens``)."""
    payload: dict[str, Any] = {
        "OPENAI_API_KEY": None,
        "auth_mode": "chatgpt",
        "last_refresh": "2026-09-01T00:00:00Z",
        "tokens": {
            "id_token": "header.payload.sig",
            "access_token": SECRET_TOKEN,
            "refresh_token": "rt-also-secret",
            "account_id": "acct-9f3",
        },
    }
    payload.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _auth_turn(stub: StubServer, msg: dict[str, Any]) -> None:
    """A turn that hits a 401 and asks the client for a token."""
    stub.ask("auth-1", AUTH_TOKENS_REFRESH, {"reason": "unauthorized", "previousAccountId": None})
    stub.wait_for(lambda: bool(stub.client_replies))
    stub.notify("turn/completed", {})


class TestAuthRefresh:
    def test_answers_from_auth_json(
        self, make_worker: MakeWorker, store: StateStore, tmp_path: Path
    ) -> None:
        write_auth(tmp_path / "codex-home" / "auth.json")
        stub, worker = make_worker(app_server(_auth_turn))
        register_sender(store)
        mail(store, worker, "go")
        worker.run(max_polls=1)
        assert stub.client_replies[0]["result"] == {
            "accessToken": SECRET_TOKEN,
            "chatgptAccountId": "acct-9f3",
        }

    def test_the_token_value_never_reaches_the_log(
        self, make_worker: MakeWorker, store: StateStore, tmp_path: Path
    ) -> None:
        """Not truncated, not hashed, not "for debugging"."""
        write_auth(tmp_path / "codex-home" / "auth.json")
        _stub, worker = make_worker(app_server(_auth_turn))
        register_sender(store)
        mail(store, worker, "go")
        worker.run(max_polls=1)
        log = log_of(worker)
        assert "AUTH REFRESH" in log, "the refresh itself must be visible"
        assert SECRET_TOKEN not in log
        assert "rt-also-secret" not in log
        for length in (8, 12, 16):
            assert SECRET_TOKEN[:length] not in log
        # The account id is an identifier, not a credential: the owner should be
        # able to see which account a worker charged.
        assert "acct-9f3" in log

    def test_missing_file_declines_loudly(self, make_worker: MakeWorker, store: StateStore) -> None:
        stub, worker = make_worker(app_server(_auth_turn))
        register_sender(store)
        mail(store, worker, "go")
        worker.run(max_polls=1)
        assert stub.client_replies[0]["error"]["code"] == -32601
        log = log_of(worker)
        assert "AUTH REFRESH" in log and "DECLINED" in log
        assert "codex login" in log

    def test_a_file_without_a_token_declines_and_names_what_is_missing(
        self, make_worker: MakeWorker, store: StateStore, tmp_path: Path
    ) -> None:
        write_auth(tmp_path / "codex-home" / "auth.json", tokens={"account_id": "acct-9f3"})
        stub, worker = make_worker(app_server(_auth_turn))
        register_sender(store)
        mail(store, worker, "go")
        worker.run(max_polls=1)
        assert stub.client_replies[0]["error"]["code"] == -32601
        assert "tokens.access_token" in log_of(worker)

    def test_answers_directly_without_a_turn(self, make_worker: MakeWorker, tmp_path: Path) -> None:
        """The handler is pure enough to call on its own — worth pinning, since
        a 401 can arrive during any call, not only during a turn."""
        write_auth(tmp_path / "codex-home" / "auth.json")
        _stub, worker = make_worker()
        assert worker.handle_server_request(AUTH_TOKENS_REFRESH, {"reason": "unauthorized"}) == {
            "accessToken": SECRET_TOKEN,
            "chatgptAccountId": "acct-9f3",
        }


class TestBoundaryInstructionMatchesTheMode:
    """What the model is told must match what the code enforces.

    The preamble used to claim unconditionally that writes outside --cwd are
    "declined by the worker before they reach you". That is false in EVERY mode,
    the default included: _decide_exec reads params["cwd"] and never what the
    command targets, so `rm -rf /elsewhere` launched from --cwd is approved. It
    is false a second way in `full`, where approval_policy() is "never" and
    nothing is asked at all.

    An earlier version of this docstring said the claim was "true in workspace
    mode" (the mode now called `auto`), which is the belief that produced rounds
    three and four of the review of #56 -- the defect kept reappearing in
    whichever branch nobody had executed. Nothing here is true in `auto` either.
    """

    def test_full_does_not_promise_a_boundary_it_does_not_have(self) -> None:
        text = BOUNDARY_BY_MODE["full"].format(cwd="/w")
        assert "NO SANDBOX" in text
        assert "declined by the worker" not in text
        # A phrase that does not span the wrap. "nothing constrains you" broke
        # across a line and the assertion failed on correct text -- the second
        # time that has happened in this repo, hence the note.
        assert "no mechanism will stop you" in text

    def test_confined_modes_describe_the_sandbox_that_is_asked_for(self) -> None:
        for mode in CONFINED_MODES:
            text = BOUNDARY_BY_MODE[mode].format(cwd="/w")
            assert "workspaceWrite" in text, mode
            assert "/w" in text, mode

    def test_auto_says_it_can_leave_its_sandbox_at_any_senders_request(self) -> None:
        """Owner decision 2026-12-10 (#159): auto keeps approving, and says so."""
        text = BOUNDARY_BY_MODE["auto"].format(cwd="/w")
        assert SANDBOX_ESCAPE in text
        assert "runs OUTSIDE the sandbox" in text

    def test_confined_modes_say_tmp_stays_writable(self) -> None:
        for mode in CONFINED_MODES:
            assert "/tmp and $TMPDIR stay writable" in BOUNDARY_BY_MODE[mode], mode

    def test_ask_tells_the_model_an_approval_costs_a_human(self) -> None:
        """The model is the only party that can keep the prompt count sane, and
        it cannot do that without being told what a prompt costs: in ask mode
        every approval stops the turn and the whole queue behind it until a
        person answers."""
        text = BOUNDARY_BY_MODE["ask"].format(cwd="/w")
        assert "put to a HUMAN at the worker's own terminal" in text
        assert "waits for an answer with no timeout" in text

    # ---------------------------------------------------------------- claims
    # Three review rounds found three false sentences here, each in a branch the
    # previous round had not looked at, because nothing executed the prose. One
    # test per retracted claim: the code is mode-blind and the templates are
    # mode-specific, so the only thing keeping them honest is a list of things
    # they are not allowed to say.

    def test_no_branch_claims_the_worker_declines_by_path(self) -> None:
        # FALSE in every mode. _decide_exec reads params["cwd"] and never the
        # command's arguments, so `rm -rf /elsewhere` launched from --cwd is
        # approved. Said in the DEFAULT mode for two rounds.
        for mode, template in BOUNDARY_BY_MODE.items():
            text = template.format(cwd="/w")
            assert "declines approvals for paths outside" not in text, mode
            assert "declined by the worker" not in text, mode

    def test_no_branch_claims_the_worker_declines_everything(self) -> None:
        # decide() takes no mode and approves in-cwd requests in every one,
        # so no branch may claim the worker declines everything.
        for mode, template in BOUNDARY_BY_MODE.items():
            assert "declines every approval" not in template.format(cwd="/w"), mode

    def test_no_branch_asserts_what_an_approval_is_worth(self) -> None:
        # UNMEASURED. The vendored schema describes approvals as the channel for
        # "sandbox escapes" and carries applyNetworkPolicyAmendment, so an
        # approval plausibly CAN lift a sandbox restriction. Nothing here has
        # been run against a real app-server, so no branch may claim either way.
        for mode, template in BOUNDARY_BY_MODE.items():
            assert "buys you nothing" not in template.format(cwd="/w"), mode

    def test_every_branch_describes_what_is_SENT_not_what_is_enforced(self) -> None:
        # The durable form of all three: these templates may say what the worker
        # asks Codex for, because that is observable here. They may not assert
        # what Codex then does.
        # Derived, NOT a literal. The review added a fourth mode with a newly
        # worded false sentence and this class reported 9 passed, because the
        # loop iterated a hand-written list and never saw it.
        for mode in CONFINED_MODES:
            text = BOUNDARY_BY_MODE[mode].format(cwd="/w")
            # Presence: it must describe what is sent.
            assert "asks Codex for" in text, mode
            # Absence: and must not ALSO assert enforcement. The review injected
            # a template containing both and this test passed on the first half
            # alone -- the same defect it is named for, inside the guard suite.
            for claim in ("turned away by the worker", "before Codex ever sees", "sealed off"):
                assert claim not in text, f"{mode}: enforcement claim {claim!r}"

    def test_every_mode_has_a_boundary_sentence(self) -> None:
        # A mode added without one would fall back to a KeyError at start(),
        # which is loud -- but this makes the omission visible at test time.
        assert set(BOUNDARY_BY_MODE) == set(MODES)

    def test_every_mode_says_who_answers_its_approvals(self) -> None:
        # The startup line names the answerer in words (rule 7): "the operator,
        # on this terminal", "the worker itself", "NOBODY". It is a third table
        # keyed by mode, and a mode missing from it is a KeyError at start() --
        # visible here instead.
        assert set(ANSWERED_BY) == set(MODES)

    def test_every_mode_has_a_sandbox_mode(self) -> None:
        # SANDBOX_MODES is indexed with the same KeyError-at-start shape as
        # BOUNDARY_BY_MODE and had no test anywhere. Its sibling got one in the
        # commit that introduced it; leaving this half pinned is how the next
        # mode gets added with only one of the two tables updated.
        assert set(SANDBOX_MODES) == set(MODES)


class TestApprovalReachesTheLogFile:
    """decide() returning a Decision is not the same as the log receiving it.

    The ValueError gap in contains() was exactly this distinction: the request
    was still answered (-32603 from the client's handler wrapper), so nothing
    hung and nothing was unconfined — but log_line() never ran, and the approval
    existed nowhere. Pinning it at the decide() level would have missed that,
    which is why this drives a real worker and reads the file.
    """

    def test_an_embedded_nul_is_written_to_the_approval_log(
        self, make_worker: MakeWorker, worker_cwd: Path
    ) -> None:
        _stub, worker = make_worker(app_server())
        reply = worker.handle_server_request(
            "execCommandApproval", {"command": ["ls"], "cwd": "/etc\x00/passwd"}
        )
        # Answered on the wire with a real ReviewDecision member...
        assert reply == {"decision": "abort"}
        # ...and, the part that was missing, recorded.
        log = log_of(worker)
        assert "DECLINE execCommandApproval" in log
        assert worker.log.failures == 0


class TestNoBoundaryClaimInAnyEmittedString:
    """The guard's generator is "prose the worker emits", not one dict.

    Four review rounds, four instances, each somewhere the previous round's
    guard did not reach: the danger template, a since-removed read-only
    template, the workspace template, and then the --cwd-is-gone refusal 400
    lines away -- emitted both to the operator's log AND onto the bus, where a
    peer agent reads it exactly as the model reads the preamble.

    So this walks the AST and checks every string the module can emit, skipping
    docstrings: a docstring SAYING a phrase was retracted is this codebase
    documenting its own history, while the same phrase in an emitted string is
    the defect. A raw text scan cannot tell those apart and flagged the
    explanation as the crime.

    **THIS IS A REGRESSION RATCHET OVER PHRASINGS ALREADY SHIPPED, NOT A
    DECISION PROCEDURE FOR THE CLAIM.** The generator is total -- every emitted
    string in every listed module is walked -- and the *predicate* is a
    substring blacklist (see FORBIDDEN), so a newly-worded sentence making the same
    claim passes. The review of #56 demonstrated exactly that: a fresh sentence
    in the DEFAULT mode's preamble, green across the whole suite. It also
    demonstrated the one-word hole: the blacklisted phrasing named THE worker,
    the sentence that shipped in cli.py named THIS worker, and one word was the
    whole difference.

    The docstring above argues completeness at length and all of it is about
    which *sites* are scanned. That is the half that was fixed. The predicate is
    the open half, and a structural close for it is recorded in
    docs/open-questions.md rather than half-built here.
    """

    # Defined in `retracted_claims.py`, with the prose blacklist, because the
    # repo-wide guard has to scan this file too and a blacklist is made of the
    # strings it forbids.
    FORBIDDEN = FORBIDDEN_IN_EMITTED_STRINGS

    @staticmethod
    def _emitted_strings(path: Path) -> list[str]:
        """Every string constant the module can emit, docstrings excluded."""
        tree = ast.parse(path.read_text())
        docstrings: set[int] = set()
        for node in ast.walk(tree):
            # Any string standing alone as a statement is documentation: a
            # module/class/function docstring, or a PEP 258 attribute docstring
            # following an assignment. The first version of this walk handled
            # only the first-statement kind and flagged _BUS_PREAMBLE's
            # attribute docstring -- which is where this codebase RECORDS the
            # retracted phrases -- as an emitted claim. The meta-test below
            # caught that, which is the only reason this comment exists.
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                docstrings.add(id(node.value))
        out: list[str] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
            ):
                out.append(node.value)
        return out

    def test_no_emitted_string_makes_a_KNOWN_retracted_claim(self) -> None:
        # Derived, not a literal -- the same critique CONFINED_MODES' docstring
        # makes. codex_doctor.py was missing from the hand-written list, and at
        # one point emitted a false claim through that hole.
        import spanreed

        package_dir = Path(spanreed.__file__ or "").parent
        paths = sorted(package_dir.glob("*.py"))
        assert len(paths) >= 8, f"the package walk found only {len(paths)} modules"
        for path in paths:
            for text in self._emitted_strings(path):
                for phrase in self.FORBIDDEN:
                    assert phrase not in text, f"{path.name}: {phrase!r} in {text[:70]!r}"

    def test_the_scan_sees_emitted_strings_and_not_docstrings(self) -> None:
        # A guard that scans nothing passes everything. Prove both halves on a
        # module whose shape is known.
        import spanreed.codex_worker as worker_mod

        found = self._emitted_strings(Path(worker_mod.__file__ or ""))
        assert len(found) > 50, "the walk found almost nothing; it is not reading the module"
        assert any("REFUSING THE TURN" in t for t in found), "missed a real emitted string"
        assert not any(t.lstrip().startswith("Sent as ``developerInstructions``") for t in found), (
            "a docstring leaked into the emitted set"
        )


def test_no_prose_states_the_size_of_the_blacklist() -> None:
    """A count written in prose is a fact that drifts.

    FORBIDDEN gained entries while the prose describing it went on stating the
    original size. That is the defect this whole guard exists to catch -- prose
    asserting something the code contradicts -- inside the guard's own
    description of itself, which is the one place nobody thinks to check.

    This paragraph used to say "two docstrings and an open-questions entry",
    which was three sites where there were two: one docstring and one doc entry.
    A miscounted claim about counts, in the commit whose purpose was to stop
    making unverified count claims, and invisible to the guard below because
    that guard checks claims about the blacklist's SIZE, not claims about how
    many places repeated them. The lesson generalises one level up and is
    applied here: do not state a count in prose. Not of the list, and not of the
    sites either.

    Note that this docstring does not quote the stale figure either. It could
    be defended as a citation rather than a claim, and a guard that accepts
    "quoted counts are fine" has a hole shaped exactly like the thing it
    forbids. Describing it costs nothing.

    The fix is not to correct the number. It is to stop stating it: the list is
    right there and can be counted.

    **DECLARED LIMIT: this refuses a CONSTRUCT, not a claim.** It cannot
    distinguish an assertion from a citation, so it will also refuse a
    legitimate quotation of the old wording, or a sentence explaining that the
    count used to be wrong. That is the same defect shape as the doctor's step 3
    passing on its own prompt -- a predicate that cannot tell who is speaking.

    Kept blunt deliberately: the scope is the three files that describe this
    guard, where a citation of the old count is exactly the thing that drifts
    back into being a claim. If a fourth file ever needs to quote one, narrow
    the scope rather than adding a quote exemption -- an exemption would be a
    hole shaped like the thing it forbids.
    """
    import re

    from spanreed import codex_worker

    sources = {
        "test_codex_worker.py": Path(__file__).read_text(),
        "codex_worker.py": Path(codex_worker.__file__ or "").read_text(),
        "open-questions.md": (Path(__file__).parents[2] / "docs" / "open-questions.md").read_text(),
    }
    # Match a COUNT only -- a digit or a number word. The first version matched
    # any word before "phrase" against an allowlist of innocent ones, and
    # immediately flagged "retracted phrase" in this very file: a guard whose
    # own first run was a false positive is not one to keep.
    numbers = r"\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    pattern = re.compile(rf"\b({numbers})[- ]phrase", re.I)
    for name, text in sources.items():
        match = pattern.search(text)
        assert match is None, (
            f"{name} states a blacklist size ({match.group(0)!r}); "
            f"FORBIDDEN has {len(TestNoBoundaryClaimInAnyEmittedString.FORBIDDEN)} "
            f"entries and can be counted"
        )


def _claim_bearing_files() -> list[Path]:
    """Every file in the repo that can carry a claim in prose, from `git ls-files`.

    Not a glob over the directories the last review named. Round 2 read
    `README.md` and `docs/architecture.md`, two of eight, and the retracted
    claim survived in `docs/open-questions.md`. Round 3 read `docs/*.md` plus
    two named files, eight of twelve -- and the claim survived in
    `tests/unit/test_codex_worker_faults.py`, in a class docstring, in a file
    the very commit titled "retract the boundary claim where it is still
    asserted" had edited fifty lines below. Twice the guard was widened to the
    population the last instance was found in, and twice the next instance was
    outside it.

    So the population is the repo. `.py` is included alongside `.md` because
    the src-side guard deliberately excludes docstrings and comments (it scans
    emitted strings), which is the exact gap the class docstring sat in, and
    because nothing scanned `tests/` at all.
    """
    root = Path(__file__).parents[2]
    listed = subprocess.run(
        ["git", "ls-files", "*.md", "*.py"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    # The blacklist's own file, and only it: see retracted_claims.__doc__.
    blacklist_file = Path(__file__).with_name("retracted_claims.py")
    return sorted(root / name for name in listed if (root / name) != blacklist_file)


# A phrase may legitimately appear where it is being DENIED -- the retraction in
# `codex_client.py` quotes the claim in order to reject it, and `codex_worker.py`
# quotes it followed by "was false". So both sides are checked: a denial can
# precede the phrase ("it is NOT the worker's...") or follow it ("...was false").
# The trailing window is deliberately much shorter, because a denial two
# sentences later is about something else.
_DENIAL = re.compile(
    r"\b(not|never|no longer|false|untrue|wrong|retract\w*|stop\w* (?:claim|describ)\w*)\b",
    re.I,
)
_DENIAL_BEFORE = 90
_DENIAL_AFTER = 40


def _hits(text: str) -> list[str]:
    """Case-insensitive, and blind to a phrase that is being retracted.

    Case-insensitive because "Security boundary" at the start of a sentence is
    the same claim; morphology ("boundaries") still slips, which is the same
    open half the src-side guard's docstring concedes.
    """
    found: list[str] = []
    low = text.lower()
    for phrase in RETRACTED_IN_PROSE:
        for i in _offsets(low, phrase.lower()):
            end = i + len(phrase)
            near = text[max(0, i - _DENIAL_BEFORE) : i] + " || " + text[end : end + _DENIAL_AFTER]
            if not _DENIAL.search(near):
                found.append(phrase)
                break
    return found


def _offsets(haystack: str, needle: str) -> list[int]:
    out: list[int] = []
    i = haystack.find(needle)
    while i != -1:
        out.append(i)
        i = haystack.find(needle, i + 1)
    return out


def test_the_design_docs_make_no_retracted_boundary_claim() -> None:
    """A false claim in prose is invisible to the `src/spanreed/*.py` guard.

    That is exactly where the review of #61 found one: a sentence saying every
    category routed to a client "should reach the operator", about
    `mcp_elicitations`, which are declined in every mode -- a newly-worded
    false claim in the document the PR existed to correct.

    The claims that matter live in prose, so prose gets the same blacklist the
    emitted strings do.
    """
    files = _claim_bearing_files()
    assert len(files) >= 35, f"the listing found only {len(files)} files"
    root = Path(__file__).parents[2]
    for doc in files:
        hits = _hits(doc.read_text(encoding="utf-8", errors="replace"))
        assert not hits, f"{doc.relative_to(root)}: {hits}"


def test_that_docs_guard_can_actually_fail() -> None:
    """A control for the PREDICATE, not just for the files loading.

    The previous version asserted that `architecture.md` was non-empty and
    mentioned `--cwd`. That proves the guard reads something; it does not prove
    any phrase in the blacklist is detectable, and a blacklist whose entries
    match nothing passes identically to a working one.
    """
    # Every phrase is individually detectable, so none is a typo that can never fire.
    for phrase in RETRACTED_IN_PROSE:
        assert _hits(f"prelude {phrase} coda") == [phrase], phrase
        # ...including capitalised, which a case-sensitive `in` missed.
        assert _hits(f"Prelude. {phrase.capitalize()} coda") == [phrase], phrase
    # ...and a clean document is clean, so the predicate is not matching everything.
    assert _hits("`--cwd` anchors the sandbox's writable roots. Nothing here is forbidden.") == []
    # The files really do load, which is the old control, kept.
    root = Path(__file__).parents[2]
    arch = (root / "docs" / "architecture.md").read_text()
    assert len(arch) > 5000, "architecture.md did not load; the guard above reads nothing"
    assert "--cwd" in arch, "the guard is reading a file that does not discuss the boundary"


def test_a_retracted_claim_is_exempt_only_where_it_is_being_denied() -> None:
    """The denial exemption is the guard's soft spot, so it gets its own control.

    Without it the guard flags its own retractions -- `codex_client.py` quotes
    the claim in order to reject it, and `codex_worker.py` quotes it followed by
    "was false". With it too loose, an assertion near an unrelated "not" walks
    free. Both directions are pinned here.

    Every case is built from `RETRACTED_IN_PROSE` rather than from a literal:
    the first draft wrote a phrase out in full, and the repo-wide guard --
    which reads this file -- flagged this test as an assertion of the claim.
    """
    for phrase in RETRACTED_IN_PROSE:
        # Denied before, and denied after: exempt.
        assert _hits(f"This is NOT the case: {phrase}.") == [], phrase
        assert _hits(f"Saying {phrase} was false.") == [], phrase
        # Asserted flatly: caught.
        assert _hits(f"The design says {phrase} and relies on it.") == [phrase], phrase
        # A denial two sentences later does not reach back and exempt it.
        far = f"The design says {phrase}. " + "Filler. " * 12 + "Elsewhere that is not so."
        assert _hits(far) == [phrase], phrase


def _slug(heading: str) -> str:
    """GitHub's anchor slug: lowercase, drop punctuation, EACH space to a hyphen.

    Each, not each run: GitHub does not collapse whitespace, so a heading whose
    punctuation sat between two spaces (`` `peers/<host>.json` — peer records ``)
    slugs with a double hyphen. Collapsing here made this checker's first run
    report a link in architecture.md as broken when the link was correct and the
    rule was wrong -- a link checker that is wrong about slugs is worse than
    none, because it teaches you to edit working links.
    """
    text = re.sub(r"`|\*|_", "", heading.strip())
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    return re.sub(r"\s", "-", text.strip()).lower()


def test_every_cross_document_anchor_resolves() -> None:
    """#61's F2: `architecture.md` cited a `findings.md` entry that did not exist.

    It was a bare link with no anchor, so nothing could notice — the file
    existed, and the run it pointed at was recorded nowhere. A reader following
    the citation for a measurement under a breaking change landed on a document
    that does not mention the date.

    This checks the whole docs tree rather than that one link: a citation to a
    heading that is not there is the same defect wherever it appears, and the
    reason the original survived review twice is that no test read the links.
    """
    root = Path(__file__).parents[2]
    # CHANGELOG.md was in neither the source nor the target set, and it cites
    # findings.md.
    files = {
        p.name: p for p in [*root.glob("docs/*.md"), root / "README.md", root / "CHANGELOG.md"]
    }
    headings = {
        name: {_slug(m) for m in re.findall(r"^#{1,6}\s+(.+)$", p.read_text(), re.M)}
        for name, p in files.items()
    }
    checked = 0
    for name, path in files.items():
        for target, anchor in re.findall(r"\]\(([\w./-]*\.md)#([\w-]+)\)", path.read_text()):
            target_name = Path(target).name
            if target_name not in headings:
                continue  # a link out of the checked tree
            checked += 1
            assert anchor in headings[target_name], (
                f"{name} links to {target_name}#{anchor}, which has no such heading. "
                f"Headings there: {sorted(headings[target_name])}"
            )
    # A link checker that found no links passes everything.
    assert checked >= 2, f"only {checked} cross-document anchors found; the regex is not matching"

    # Bare links carry no anchor to resolve, but the file has to exist -- and
    # they are the majority, so leaving them unchecked leaves most of the
    # linking unguarded.
    bare = 0
    for name, path in files.items():
        for target in re.findall(r"\]\(([\w./-]*\.md)\)", path.read_text()):
            resolved = (path.parent / target).resolve()
            bare += 1
            assert resolved.is_file(), f"{name} links to {target}, which does not exist"
    assert bare >= 5, f"only {bare} bare document links found; the regex is not matching"


def test_the_mode_help_points_at_the_renamed_flags(capsys: pytest.CaptureFixture[str]) -> None:
    """This branch removes `--mode workspace|danger`; argparse says "invalid choice".

    A breaking rename on a documented CLI surface whose error names the new
    values but never the old ones leaves the operator to guess which new mode
    their script meant. The mapping is not one an error message can infer, so
    the help text carries it.
    """
    parser = cli.build_parser()
    # `spanreed codex --help`, because the mapping lives on the subcommand --
    # reading the top-level help instead is how the first version of this test
    # failed for the wrong reason.
    with pytest.raises(SystemExit):
        parser.parse_args(["codex", "--help"])
    help_text = capsys.readouterr().out
    for old_name, new_name in (("workspace", "auto"), ("danger", "full")):
        assert old_name in help_text, f"the help does not mention the removed --mode {old_name}"
        assert new_name in help_text
    # NOT a version number. `pyproject.toml` is bumped in a dedicated release
    # commit, so any version named here ahead of that is a prediction -- and an
    # `assert "0.3.0" in help_text` passes whether or not the release lands as
    # 0.3.0, which is asserting the prediction rather than deriving the fact.
    assert "CHANGELOG" in help_text
