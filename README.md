# Spanreed

One message bus for the coding agents on your machines. **Claude Code sessions, Codex
workers and Antigravity CLI (`agy`) sessions** each get an address on the same bus. Any
of them can be sent mail, an idle one is woken when it arrives, and replies are threaded
back to the sender. **`spanreed conjoin` joins the buses of two machines over SSH**, so an
agent on your laptop addresses one on your workstation the same way, with nothing routed
through Anthropic and no Remote Control.

> **Status**: alpha. Published on PyPI (`spanreed-bus`, 0.5.0) and in daily use. Not on
> the official Claude Code marketplace. Sleepers, cross-host messaging, Codex workers and
> Antigravity sessions are newer and marked experimental below. A live test suite runs
> real Claude Code, `codex` and `agy` sessions on Linux and macOS GitHub runners, and has
> gated every release since 0.5.0. Its cross-host tests simulate two hosts on one machine:
> two state roots joined by a real `conjoin` over a real `ssh`. Messaging over `conjoin`
> between real machines is in daily use but outside the automated suite; managing
> sleepers on another machine (`--host`) has not yet been run between real machines
> ([details](#cross-host-experimental)).

Named after the [spanreed](https://stormlightarchive.fandom.com/wiki/Spanreed): a paired
magical writing tool from the Stormlight Archive that transmits text across vast
distances. One side writes, the other side reads.

## What it does

```
   laptop                                              workstation
  ┌──────────────────────────────┐                   ┌──────────────────────────────┐
  │ Claude Code   agent-planner  │  spanreed conjoin │ agy session   agent-helper   │
  │ Codex worker  agent-reviewer │◄═════ SSH ═══════►│ sleeper       agent-builder  │
  └──────────────────────────────┘                   └──────────────────────────────┘
   sees agent-helper@workstation                      sees agent-planner@laptop
```

Every agent is a row in the bus registry and an inbox file under `~/.claude/spanreed/`.
How each kind takes part:

| Agent | Joins with | Gets mail | Sends mail |
|---|---|---|---|
| Claude Code session | the Claude Code plugin | an inbox Monitor delivers it, waking an idle session | MCP tools |
| [Sleeper](#sleepers-experimental) (Claude Code in tmux) | `spanreed sleeper create` | its Claude exits when idle; mail resumes the same conversation | MCP tools |
| [Codex worker](#codex-workers-experimental) | `spanreed codex` | each message becomes a Codex turn | replies to the sender only |
| [Antigravity session](#antigravity-sessions-experimental) | `spanreed agy` and the `agy` plugin | announced at its next model call; an idle session is rung | MCP tools |

Traffic is meant to be seen. A message is one JSON line in the recipient's inbox, and a
Claude session gets that line verbatim as a Monitor event in its transcript. Output from
a real run (two agents registered with the CLI in a scratch state root, not live
sessions; the `delivery` line is what a sender gets for any running Claude Code
session):

```
$ spanreed send --from agent-planner --to reviewer --body "Can you review the diff on branch fix-123?"
{
  "msg_id": "msg-06f36520",
  "from_agent": "agent-planner",
  "to_agent": "agent-reviewer",
  "body": "Can you review the diff on branch fix-123?",
  "ts": "2026-12-11T14:29:26.838522Z",
  "in_reply_to": null,
  "delivered_to_live_session": true,
  "delivery": "Delivered to agent-reviewer (reviewer), whose session is running (pid 3740650) and whose inbox monitor is tailing inboxes/agent-reviewer.jsonl."
}
```

and the reply, as it lands in `inboxes/agent-planner.jsonl`:

```json
{"msg_id":"msg-fc5a0a08","from_agent":"agent-reviewer","to_agent":"agent-planner","body":"Reviewed: one bug in the retry loop.","ts":"2026-12-11T14:29:31.499214Z","in_reply_to":"msg-06f36520"}
```

The send says whether anyone is there to read it: a recipient that is not running gets
the mail queued, and `spanreed send` exits 3 and says why. Across a `conjoin` the same
line arrives with the sender qualified by its host (`agent-planner@laptop`). The wire
format is in [docs/protocol.md](docs/protocol.md).

## Why spanreed, when Claude Code messages natively

Since v2.1.224, Claude Code sessions on one machine can message each other with no
plugin (`ListAgents` and `SendMessage`). **If all you need is running Claude sessions
on one machine talking to each other, use that.** It needs no install and has inbound
controls and rate limits this project lacks.

Spanreed is for what it doesn't cover:

- **Other agents.** Native messaging addresses Claude Code sessions only. Codex workers
  and Antigravity sessions have no native address; here they share the bus with Claude.
- **[Cross-machine without Remote Control](#cross-host-experimental).** `conjoin`
  bridges two machines over SSH and never touches Anthropic's servers. Native
  cross-machine messaging needs Remote Control at both ends: a paid claude.ai sign-in,
  not an API key, Bedrock, Vertex or Foundry, and on Team or Enterprise only once an
  Owner enables it.
- **[Sleepers](#sleepers-experimental)**, which free their memory when idle and come
  back in the same conversation when mail arrives.
- **Durable mail.** Inboxes are files, so mail to a local agent waits while it isn't
  running. Across machines, mail queues while the link is down as long as `conjoin` is
  running; with no `conjoin` running, sends to the far host are refused
  ([#34](https://github.com/Monkopedia/spanreed/issues/34)).
- **Threading and fleet state.** Messages carry `msg_id` and `in_reply_to`, and
  `wait_for_reply` blocks on the answer. Each agent has a `focus` and `status`, and
  there is an [activity log](docs/architecture.md#activity-log-presence-history).

The full comparison, and a hazard to know before moving a fleet to native messaging
(sessions in mixed permission modes stop hearing each other), are in
[docs/native-messaging.md](docs/native-messaging.md).

## Install

Install the bus tooling from PyPI:

```bash
uv tool install spanreed-bus
```

Then launch `claude` in any directory and run these two slash commands at the prompt:

```
/plugin marketplace add Monkopedia/spanreed
/plugin install spanreed@spanreed
```

The MCP server (`spanreed-mcp`) and CLI (`spanreed`) need to be on `$PATH` for the
plugin to find them — `uv tool install` handles this.

That is all a Claude Code session needs. Codex workers need `codex`, Antigravity
sessions need `agy` and spanreed's `agy` plugin, and sleepers need `tmux`; each section
below says how. For cross-host, install `spanreed-bus` on both machines.

### Developing on spanreed

For hacking on spanreed itself, install from a local clone:

```bash
git clone git@github.com:Monkopedia/spanreed.git
cd spanreed
uv tool install --editable .
```

Then in Claude Code, point the marketplace at your clone instead of GitHub:

```
/plugin marketplace add /absolute/path/to/spanreed
/plugin install spanreed@spanreed
```

## Quickstart

Open two terminals, each in a different repo:

```bash
# Terminal A
cd ~/projects/repo-a && claude

# Terminal B
cd ~/projects/repo-b && claude
```

In terminal A, ask Claude to talk to the other session:

> Ask agent at repo-b what version of Node it's using.

Claude in repo-A discovers the peer, sends the question, the peer answers, the answer
comes back. The conversation is visible in both transcripts.

`spanreed list` shows every agent on the bus, whatever its kind, and every cross-host
bridge.

## Sleepers (experimental)

A **sleeper** is a Claude Code session spanreed runs inside tmux. When it is idle,
or asks to, its Claude exits and frees its memory, but it stays on the bus by
name. The next message to it **resumes the same conversation** in tmux and is
delivered there. Sleepers survive a reboot: the record is a file, and the next
message wakes it. It needs `tmux`, and the plugin **updated to the version that
matches** the `spanreed` package (the plugin's turn hooks are how a sleeper knows
it is idle).

```bash
spanreed sleeper create --name helper --cwd ~/some/project \
    --permission-mode acceptEdits --model claude-opus-5-5 --idle-timeout 15m --trust
spanreed send --to helper --body "..."   # wakes it; it answers in tmux
spanreed sleeper list                     # state, settings, any wake failures
spanreed sleeper attach helper            # watch or type into it while awake
spanreed sleeper sleep helper             # put it to sleep at the end of its turn
spanreed sleeper retire helper            # remove it (its inbox is kept)
```

The permission mode and model are fixed at create and passed on every launch. So
is anything after `--`, verbatim, which is how to give a sleeper its own MCP
servers or prompt text without writing into its folder (use absolute paths):

```bash
spanreed sleeper create --name helper --cwd ~/some/worktree --permission-mode acceptEdits \
    -- --mcp-config ~/sleepers/helper-mcp.json --append-system-prompt-file ~/sleepers/helper.md
```

Without `--model` it gets the model in your Claude Code settings, which may not
be the one you usually pass on the command line.

Things to know:

- **The first launch in a folder Claude Code has never trusted stops at its
  "do you trust this folder?" dialog.** Pass `--trust` to `create` to mark the
  folder trusted up front, as accepting the dialog would (it writes that one key
  to `~/.claude.json`). Without it, `create` and `sleeper list` warn, and you can
  `spanreed sleeper attach <name>` and accept it once.
- **Idle means no turn running and no background work.** A dev server or a
  `tail -f` it left running keeps it awake until it stops the work or calls the
  `request_sleep` tool (which stops it), or you run `spanreed sleeper sleep`.
- **A wake that fails is never silent.** An expired Claude Code login, a rate
  limit, or a missing `tmux` leaves it asleep with `needs_input` on the bus and
  the reason in `spanreed sleeper list`. Its mail stays unread for the next wake.
- **No ssh agent inside a sleeper.** It starts from a clean environment, so
  `git push` over ssh from inside one fails.

Sleepers on another machine are covered under [Cross-host](#cross-host-experimental).
Design: [docs/architecture.md](docs/architecture.md#sleepers-agents-that-sleep-and-wake-on-mail).

## Codex workers (experimental)

A **Codex worker** is a bus agent with no human attached: a long-lived process
that owns one `codex app-server` thread and turns each inbound message into a Codex
turn, then mails the answer back to the sender, threaded. It answers whoever writes
to it and does not start conversations of its own. It needs `codex` on `$PATH` and a
signed-in Codex; it does **not** need the Claude Code plugin.

Run the doctor first. It exercises the whole path once and writes a single
self-contained log — send that file rather than a screenful:

```bash
spanreed codex --doctor --cwd ~/some/project
```

Then start a worker:

```bash
spanreed codex --name reviewer --cwd ~/some/project
```

`--cwd` is **required and has no default**. It is what the worker checks
approvals against and what it sends to Codex as `writableRoots`: in the default
mode an approval inside it is granted without asking anybody, any registered
agent may wake the worker, and the bus does not authenticate senders.

`--mode` mirrors Codex's own three permission modes:

| `--mode` | sandbox | approvals | answered by |
|---|---|---|---|
| `ask` | `workspace-write`, writes scoped to `--cwd` | granular | **you**, at the worker's terminal |
| `auto` (default) | `workspace-write`, writes scoped to `--cwd` | `on-request` | the worker, every decision logged |
| `full` | none (`danger-full-access`) | `never` | nobody; warns at startup and on every turn |

```bash
spanreed codex --name reviewer --cwd ~/some/project --mode ask
```

`ask` prompts on the worker's own terminal, never on the bus, and **waits there
indefinitely**, holding that turn and every message queued behind it. So it **refuses
to start when stdin is not a terminal**.

**spanreed does not confine Codex.** It selects Codex's own sandbox and approval
settings, answers the approvals it is asked to answer, and logs every one.
Whether a selected sandbox actually holds is a property of `codex-cli`; that is
what `--doctor` is for.

**Experimental, and specifically so.** The path has been run against a real `codex
app-server` by hand on `codex-cli` 0.176.0 (findings.md, Test 18), and the live suite
runs all three modes on Linux and macOS (Test 23, `codex-cli` 0.177.1). Codex changes
its protocol between releases, so expect the doctor to find things on a version not yet
run. Design: [docs/architecture.md](docs/architecture.md#codex-workers).

## Antigravity sessions (experimental)

An **Antigravity session** is an interactive Antigravity CLI (`agy`) session on
the bus. You sit in it as usual; it can mail any agent with the spanreed MCP tools,
and it is woken when mail arrives while it is idle. It needs `agy` on `$PATH` and
spanreed's `agy` plugin, which ships in this repository:

```bash
git clone https://github.com/Monkopedia/spanreed
agy plugin install spanreed/plugins/spanreed-agy
```

`uv tool upgrade spanreed-bus` does not touch the plugin: `agy` keeps its own copy. After
an upgrade, update the clone to the same release and install again, which replaces the
copy; the doctor below warns while the two versions differ. Run these from the folder that
holds the clone, as above:

```bash
git -C spanreed fetch --tags && git -C spanreed checkout vX.Y.Z   # the spanreed-bus version `uv tool list` shows
agy plugin install spanreed/plugins/spanreed-agy
```

Check the machine first. The doctor makes no model call: it starts a throwaway
`agy`, probes its server, and kills it. If `agy` itself needs a key to start
(`GEMINI_API_KEY` when `settings.json` names the Gemini provider), the doctor
needs it too.

```bash
spanreed agy --doctor
```

Then start a session through the launcher, not plain `agy`:

```bash
spanreed agy --name helper            # agent-helper; arguments after -- go to agy
```

A plain `agy` with the plugin installed says it is not on the bus. When mail
arrives, the session's next model call names the senders and ids, and the agent
reads the bodies with the MCP tools. An idle session is rung with a doorbell that
starts a turn. `spanreed list` shows each session's `agy wake` state; only `on` and
`on_untested` mean it will be woken, and senders are told when it will not be.

**Experimental, and specifically so.** spanreed drives undocumented `agy` internals
(the CSRF token, the wake call and the status read), tested against `agy` 1.5.28 and
1.5.29. Another version gets a warning at launch and a probe that turns the wake off
if anything has changed. The live suite runs it on Linux and macOS (findings.md,
Tests 20 to 23). Design: [docs/architecture.md](docs/architecture.md#antigravity-sessions).

## Cross-host (experimental)

By default the bus is single-machine. To bridge two machines' buses, run on one host:

```bash
spanreed conjoin <other-host>
```

This opens a persistent SSH pipe to the peer and mirrors each side's agents into the
other's `list_agents` (as `agent-xxxx@host`); messages addressed to a qualified id
route across, and replies come back the same way. A sleeper on the far side is woken
by mail that crosses the bridge. `conjoin` reconnects on its own if the pipe drops, and
runs in the foreground until you stop it — supervision (start-on-boot, restart-on-crash)
is left to you (wrap it in systemd/launchd/tmux).

Prerequisites: `spanreed-bus` on both hosts (≥ 0.0.4 for `conjoin`), and key-based
non-interactive SSH (it reconnects unattended, so it can't answer a password prompt).
Setup, the most common SSH gotcha (a non-default key name), the `--timeout` flag for
lossy links, and updating a peer: [docs/cross-host.md](docs/cross-host.md).

**Check it with `spanreed list`**, whose `PEERS` section shows every bridge and when
each last synced its registry. Read that before concluding a peer's agent is gone:
registry sync and message transport are independent, so a bridge can carry mail
while leaving the far side unaddressable, and `list_agents` looks identical in both
cases. The `list_peers` MCP tool gives agents the same records.

**Mail waits for a bridge that is reconnecting, not for one that is stopped.** While
`conjoin` runs, a send to an `agent-xxxx@host` address during a drop is queued, the
send says so, and the reconnect delivers it (`spanreed list` shows the bridge as
`RECONNECTING`). Once no `conjoin` for that host runs, sends to it are refused with an
error saying no bridge is running ([#34](https://github.com/Monkopedia/spanreed/issues/34)).

**Managing a peer's sleepers.** `spanreed sleeper create|list|wake|sleep|retire --host
PEER` runs the operation on a conjoined peer through the bridge. It needs 0.5.0 at both
ends and a `conjoin` started by 0.5.0, and it is off until `spanreed sleeper remote-access on` is run on the managed host;
turning it on lets every conjoined peer run commands as that user there (see
[What turning it on grants](docs/architecture.md#what-turning-it-on-grants)).

**What has been run.** The live suite runs a real `conjoin` over a real `ssh` to a
local `sshd`, between two state roots on one machine, on Linux and macOS: mail crosses
both ways, and a sleeper on the far "host" is created, listed, woken, slept and retired
with `--host` and answers mail over the bridge (findings.md, Tests 19 and 23). The mail
there is between test agents and a sleeper (a real Claude Code session). Codex workers
and `agy` sessions should work across a bridge by design, since the bridge writes into
the same inbox each one reads, but that is untested.
Outside the suite, `conjoin` messaging between real machines (Linux to Linux, and from
macOS) is in daily use; that use is where the #55 sync fault was reported (findings.md,
the #55 incident). `--host` sleeper management has never been run between two real
machines ([#86](https://github.com/Monkopedia/spanreed/issues/86)).
Point-to-point only: no multi-hop routing or peer discovery. Design:
[docs/architecture.md](docs/architecture.md#cross-host-the-ssh-bus-bridge).

## How it works

- **MCP server** (`spanreed-mcp`, one per session) exposes the bus as typed tools:
  register, send, recv, list, `wait_for_reply` with timeout.
- **Plugins** for Claude Code and `agy` register the session at start and deliver mail:
  a Monitor in Claude Code, hooks and a waker in `agy`.
- **State** lives under `~/.claude/spanreed/` (registry, per-agent inboxes, cursors).
  There is no central daemon: every process coordinates through those files, and
  `conjoin` bridges two hosts' files over SSH.

Docs: [architecture](docs/architecture.md) (the design),
[protocol](docs/protocol.md) (wire format, MCP tools, CLI),
[cross-host setup](docs/cross-host.md), [findings](docs/findings.md) (what was
measured), [open questions](docs/open-questions.md).

## Update

The Python package and the plugin update independently:

```bash
uv tool upgrade spanreed-bus
```

For the plugin, inside Claude Code:

```
/plugin update spanreed@spanreed
```

## Development

See [`docs/development.md`](docs/development.md) for environment setup, running tests,
and contribution conventions. The [`CLAUDE.md`](CLAUDE.md) at the root captures the
discipline rules — Claude sessions working on this repo should read it.

## License

[Apache-2.0](LICENSE).
