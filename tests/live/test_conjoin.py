"""Cross-host ``conjoin``, simulated on one machine (#157).

Two state roots stand in for two hosts, ``live-a`` and ``live-b``, joined by a
real ``spanreed conjoin`` over real ``ssh`` to an unprivileged ``sshd`` on
localhost. The far end runs through a wrapper that points it at host B's state
root and labels it ``live-b``, since both "hosts" share one hostname.

The first test needs no model. The second drives a Claude Code sleeper on B
with ``spanreed sleeper ... --host live-b`` from A, and needs Claude.
"""

from __future__ import annotations

import getpass
import os
import pty
import select
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.live import harness
from tests.live.harness import Bus, Tmux

LABEL_A = "live-a"
LABEL_B = "live-b"
SSH_HOST = "spanreed-live-b"


def _sshd() -> str:
    for candidate in (shutil.which("sshd"), "/usr/sbin/sshd", "/usr/bin/sshd"):
        if candidate and os.path.exists(candidate):
            return candidate
    harness.missing("sshd is not installed: the conjoin tests ssh to localhost")


@dataclass
class Hosts:
    a: Bus
    b: Bus
    conjoin: subprocess.Popen[bytes]
    log: Path


@pytest.fixture
def hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Hosts]:
    harness.require_cli("ssh")
    sshd = _sshd()
    keys = tmp_path / "ssh"
    keys.mkdir(mode=0o700)
    for name in ("host", "client"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(keys / name)], check=True
        )
    (keys / "authorized_keys").write_text((keys / "client.pub").read_text())
    port = harness.free_port()
    (keys / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {keys / 'host'}\n"
        f"PidFile {keys / 'sshd.pid'}\nAuthorizedKeysFile {keys / 'authorized_keys'}\n"
        "PasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\n"
        "StrictModes no\n"
    )
    server = subprocess.Popen(
        [sshd, "-D", "-e", "-f", str(keys / "sshd_config")],
        stdout=subprocess.DEVNULL,
        stderr=harness.output_file(tmp_path / "sshd.log"),
        env=harness.scrubbed_env(),
    )
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    (ssh_dir / "config").write_text(
        f"Host {SSH_HOST}\n  HostName 127.0.0.1\n  Port {port}\n  User {getpass.getuser()}\n"
        f"  IdentityFile {keys / 'client'}\n  IdentitiesOnly yes\n"
        f"  StrictHostKeyChecking no\n  UserKnownHostsFile {keys / 'known_hosts'}\n"
    )
    (ssh_dir / "config").chmod(0o600)

    a = Bus(tmp_path / "host-a")
    b = Bus(tmp_path / "host-b")
    monkeypatch.setenv("SPANREED_STATE_ROOT", str(a.root))
    # The far end: B's state root, B's label, and this process's PATH (sshd gives
    # the login a minimal one, and B's sleepers need claude and tmux on it).
    serve = tmp_path / "spanreed-on-b"
    serve.write_text(
        "#!/bin/sh\n"
        f"export SPANREED_STATE_ROOT='{b.root}' PATH='{os.environ['PATH']}'\n"
        f'exec spanreed "$@" --label {LABEL_B}\n'
    )
    serve.chmod(0o755)
    harness.wait_for("sshd to listen", lambda: _listening(port), 15, 0.2)
    log = tmp_path / "conjoin-a.log"
    conjoin = subprocess.Popen(
        ["spanreed", "conjoin", SSH_HOST, "--label", LABEL_A, "--remote-spanreed", str(serve)],
        env=a.env,
        stdout=harness.output_file(log),
        stderr=subprocess.STDOUT,
    )
    a.register_tester()
    b.register_tester()
    try:
        harness.wait_for(
            "the bridge to attach and sync",
            lambda: (
                any(link.host == LABEL_B for link in a.store.list_peer_links())
                and any(x.agent_id == f"{a.tester}@{LABEL_A}" for x in b.store.list_agents())
            ),
            60,
        )
        yield Hosts(a, b, conjoin, log)
    finally:
        conjoin.terminate()
        conjoin.wait(timeout=30)
        server.terminate()
        server.wait(timeout=10)
        harness.keep_file("conjoin-a.log", log)


def _listening(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def test_mail_crosses_the_bridge_both_ways(hosts: Hosts) -> None:
    """No model: B's agents appear on A as agent@live-b, mail from A reaches B's
    inbox, and a reply from B comes back to A, threaded."""
    a, b = hosts.a, hosts.b
    remote = f"{b.tester}@{LABEL_B}"
    harness.wait_for(
        f"{remote} to be listed on A",
        lambda: any(x.agent_id == remote for x in a.store.list_agents()),
        30,
    )
    msg_id = a.send(remote, "across")
    arrived = harness.wait_for(
        "A's message in B's inbox",
        lambda: next((m for m in b.inbox() if m.msg_id == msg_id), None),
        30,
    )
    assert arrived.from_agent == f"{a.tester}@{LABEL_A}"
    b.spanreed(
        "send",
        "--from",
        b.tester,
        "--to",
        arrived.from_agent,
        "--body",
        "back",
        "--in-reply-to",
        msg_id,
    )
    back = harness.wait_for(
        "B's reply in A's inbox",
        lambda: next((m for m in a.inbox() if m.in_reply_to == msg_id), None),
        30,
    )
    assert back.from_agent == remote and back.body == "back"


def remote_access_on(b: Bus) -> None:
    """``sleeper remote-access on`` on B, answered at a pseudo-terminal: it refuses
    anything but a terminal and asks for this machine's hostname to be typed."""
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        ["spanreed", "sleeper", "remote-access", "on"],
        env=b.env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
    )
    os.close(slave)
    out = b""
    deadline = time.monotonic() + 30
    while b"to turn it on:" not in out and time.monotonic() < deadline:
        if select.select([master], [], [], 1)[0]:
            out += os.read(master, 4096)
    os.write(master, f"{socket.gethostname()}\n".encode())
    assert proc.wait(timeout=30) == 0, out.decode(errors="replace")
    os.close(master)


@pytest.mark.usefixtures("claude_home")
def test_sleepers_on_a_peer_are_managed_with_host(hosts: Hosts, tmux: Tmux, tmp_path: Path) -> None:
    """From A: create, list, wake by mail, sleep, wake by hand and retire a sleeper
    on B, each with `--host live-b`; its reply to A's mail comes back over the bridge."""
    a, b = hosts.a, hosts.b
    remote_access_on(b)
    work = tmp_path / "remote-sleeper"
    work.mkdir()
    name = "live-remote"

    def host(*args: str) -> str:
        done = a.spanreed("sleeper", *args, "--host", LABEL_B, timeout=180)
        return done.stdout

    def state_on_b() -> str | None:
        record = b.store.sleepers.read(name)
        return None if record is None else record.state

    host(
        "create",
        "--name",
        name,
        "--cwd",
        str(work),
        "--permission-mode",
        "dontAsk",
        "--model",
        harness.CLAUDE_MODEL,
        "--trust",
        "--idle-timeout",
        "10m",
    )
    try:
        assert state_on_b() == "asleep"
        assert name in host("list")

        word = harness.token()
        msg_id = a.send(f"agent-{name}@{LABEL_B}", f"Live test: please reply with exactly {word}.")
        reply = a.reply_to(msg_id, 240, containing=word)
        assert reply.from_agent == f"agent-{name}@{LABEL_B}"

        host("sleep", name)
        harness.wait_for("it to sleep on B", lambda: state_on_b() == "asleep", 90)
        host("wake", name)
        harness.wait_for("it to wake on B", lambda: state_on_b() == "awake", 90)
        host("sleep", name)
        harness.wait_for("it to sleep on B again", lambda: state_on_b() == "asleep", 90)
    finally:
        a.spanreed("sleeper", "retire", name, "--host", LABEL_B, check=False, timeout=180)
    assert b.store.sleepers.read(name) is None
