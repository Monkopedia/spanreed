# Architecture

## Problem

A developer running multiple Claude Code sessions — one per active repo — has no way for those sessions to coordinate. Workflows that span repos (PR review follow-up, cross-repo refactors, "tell the other agent I'm done") need a coordination layer.

Existing options surveyed and rejected:

- **Anthropic's Agent Teams** (experimental, ships with Claude Code): close to what we want, but only top-down — teammates must be spawned by a lead. Independently-launched sessions can't self-register into a peer mesh.
- **Conductor / Crystal / claude-squad**: UI multiplexers. Switch between sessions, no inter-agent messaging.
- **Google's A2A protocol**: cross-vendor, but no Claude Code adapter exists.
- **Ruflo**: heavyweight opinionated swarm framework — adopt the whole worldview or nothing.

Nothing fits "many independently-launched Claude Code instances + lightweight self-registration + direct peer-to-peer messaging."

## Decomposition

Two layers, each playing to its strength.

### Layer 1: MCP server (the API)

A small local daemon exposing MCP tools:

| Tool | Purpose |
|---|---|
| `register_agent(name, working_dir)` | Join the bus, get an `agent_id` |
| `deregister_agent(agent_id)` | Leave cleanly |
| `list_agents()` | Discover peers |
| `send_message(to_agent_id, body)` | Post to recipient's inbox |
| `recv_messages(agent_id)` | Drain own inbox |

State persists under `~/.claude/spanreed/`:
- `registry.json` — currently registered agents and metadata
- `inboxes/<agent_id>.jsonl` — per-agent append-only message log

This is the right shape for MCP — request/response tool calls map cleanly to bus operations.

### Layer 2: Plugin Monitor (the delivery mechanism)

MCP alone can't *push* to Claude — she'd have to poll, which doesn't fire when she's idle. Claude Code's [Monitor](https://code.claude.com/docs/en/plugins#add-background-monitors-to-your-plugin) primitive (background process whose stdout lines surface as notifications) IS the push channel.

The plugin's Monitor:
1. Runs for the lifetime of the session as a background process.
2. Watches the local agent's inbox for new entries (file watcher, polled tail, or pubsub from the MCP daemon).
3. When a new message lands, emits a signal line to stdout.
4. Claude sees the signal as a notification, then — steered by the monitor's description — calls `recv_messages` via MCP to fetch and decide what to do.

The plugin also runs:
- A `SessionStart` hook to register the agent into the bus.
- A `Stop` hook (or PID-based liveness in the daemon) to deregister.

**Liveness model.** Presence is PID-based, not heartbeat-based: an agent is live iff its registered PID is alive *and* that PID's start-time matches what was captured at registration. The start-time match is what makes "trust the PID" safe — it catches the case where the agent died and the OS recycled its PID onto an unrelated process. We deliberately avoid a `last_seen` TTL / timer-driven heartbeat: waking idle agents just to refresh a timestamp is wasteful, and a quiet-but-alive agent must never be reported as gone. (Start-time is unavailable without `/proc`, e.g. on macOS; there we fall back to a bare PID-alive check and accept the small reuse risk.)

## Trust model

Critical and non-obvious. Three distinct trust levels in play:

| Source | Trust level | Use |
|---|---|---|
| Monitor `description` (plugin manifest) | **Trusted** — set by plugin author, baked into context | The *policy*: how to interpret signals, what to do when one arrives |
| Monitor `stdout` line (the signal) | **Untrusted** — could be poisoned upstream | Just a *poke* ("you have mail"). Should not contain executable instructions. |
| Message body fetched via `recv_messages` | **Untrusted data** | Claude reads, applies judgment, decides whether and how to act. |

**Sender identity is NOT authenticated, deliberately.** The three levels above are all
about *body content*; this row is about *who a message claims to be from*. `from_agent` is a
parameter supplied by the caller and is verified against nothing — not the calling process,
not the registry.

Asked *"should `from_agent` be authenticated — derive it from the calling process, validate
it against the registry, or leave it as is?"*, the owner answered (2026-08-18):

> *"no, if its on the bus you can trust it"*

The question and answer are also recorded on `Monkopedia/spanreed#16`, dated and written at
the time. That is a second location for the same claim by the same author, not independent
corroboration — nothing in this repo can corroborate a session transcript.

So a forged sender is not a threat this design defends against. The boundary that carries
that trust is the same one stated under *Scope: interactive mode only* (which lists
inter-agent authentication as an explicit non-goal) and *Cross-host: the SSH bus-bridge* —
**the single-user assumption: "you can reach the box"** — and it reaches *further than one
machine*, because `spanreed conjoin`
bridges a peer's bus over SSH and the receiving side appends peer frames verbatim
(`bridge.py`'s reader, on the `msg` frame). A bridged agent is not co-located.
`open-questions.md` states the same boundary for the bridge explicitly. **If that assumption ever stops holding, this row is the
first thing to revisit** — the ruling is scoped to it.

Two things the ruling does not extend to, because a one-sentence answer is scoped by the
question it answered:

- **It is about the transport, not about authority.** A trusted channel still does not turn
  one agent's assertion about the owner's intent into the owner's decision. Message bodies
  remain *untrusted data* per the table above, and that is unchanged.
- **Trusting the channel is not the address being right.** An id can still be wrong by
  *accident* — a session that changed directory recomputes a different one — and a reply
  addressed to a wrong id goes nowhere silently. Trusting the bus does not make a
  misaddressed message arrive.
- **It cannot establish its own premise.** This ruling was given by the owner *directly, in
  a session* — not over the bus. That is load-bearing: a copy of it **arriving over the bus**
  could not establish the bus's trustworthiness without circularity. A relayed copy is
  evidence the ruling exists; it is not authority to act on it. An agent that has only heard
  it relayed **over the bus** has not received it. (This document is of course itself
  second-hand — it records the ruling, it is not the delivery of it.)
- **It cannot reconfigure a session.** The channel can carry a request, a dispatch, or an
  approval of *work*. It cannot switch on a capability a session's own operating
  instructions disable — that is a property of the session, not of the message, and no
  quote however genuine reaches it. An agent whose instructions disable subagents does not
  gain them by being told the bus is trusted.

This separation surfaced empirically from test #1: when a signal carried embedded instructions ("reply ACK"), Claude correctly refused — monitor stdout isn't a trusted command channel. The fix isn't to defeat the defense, it's to put policy in the description (trusted) and treat message content as data (not commands).

## Escalation: PushNotification

Discovered in test #3: Claude can call the `PushNotification` tool to alert the human when something needs attention. The harness automatically suppresses the notification when the user is active in the receiving terminal — so worker agents can flag without spamming. The bus policy should bundle this in: when a response status is `needs-user-attention`, also call `PushNotification` so the human gets pulled in even if they're heads-down in a different terminal.

## Agent status (attention-level reporting)

`PushNotification` is the *push* escalation. `status` is the complementary *pull* signal: a self-reported, four-level read on how much human attention an agent needs — `idle` / `working` / `needs_input` / `blocked` — so a human or peer scanning `list_agents` can see at a glance who's stuck without anyone being interrupted. Wire-format and the full semantics are in [`protocol.md`](protocol.md#status); the design choices worth recording here:

- **It's a sibling of `focus`, not new infrastructure.** Same shape: a self-set field on the registry `Agent` record, set via `set_status`, surfaced in `list_agents`. That reuse is deliberate — it kept the feature small and means it inherits focus's properties (per-agent, filesystem-backed, no daemon).
- **Pull, not push — by design.** Setting status never notifies a peer (no monitor event, no inbox message). A status change waking every peer would be the opposite of the point. You learn a peer's status when you already call `list_agents` (for free — it rides the discovery call you make anyway), so querying costs nothing extra.
- **Reset on re-registration** (unlike `focus`, which is preserved). A fresh session isn't `blocked` because the last one was; carrying a stale status across a restart would actively mislead the fleet view this exists to provide.
- **`idle` is best-effort.** An agent goes idle exactly when it stops running, so it can't reliably announce the transition (there's no Stop hook). The human-need levels are the reliable, load-bearing part — the agent declares them *while active*, which is when they matter. We accepted this rather than add a Stop hook for v1.
- **Token-minimal and opt-in.** The real cost of the feature isn't the one short enum per agent in `list_agents` — it's the per-session instruction teaching agents to maintain status. So it's gated by a bus-wide `status_tracking` flag (off by default): `session-start` injects the instruction only when enabled, so a bus that doesn't want the feature pays zero context tokens for it. The flag gates only the *instruction*; the `set_status` tool itself always works.

## Activity log (presence history)

`focus` and `status` are *current-state* fields — the registry only ever holds the latest value. The activity log adds the *history*: an opt-in, append-only timeline of focus/status transitions, motivated by a concrete reader — dump it and pipe it into an LLM for a daily "what did my agents do" digest. Wire-format in [`protocol.md`](protocol.md#activity-log); the design choices worth recording:

- **There's a named reader, or it doesn't get built.** A log without a consumer rots. This one exists specifically to feed a summarizer; that's what justifies the category shift from current-state to history.
- **Spanreed emits, it doesn't summarize.** The bus writes `activity-log.jsonl` and `spanreed log` dumps it; the LLM step is the caller's pipe. Baking an LLM dependency into the bus would be scope creep — the user said "pass it into haiku or something" and owns that step.
- **Opt-in, zero-cost-when-off**, same `config.json` flag pattern as `status_tracking`. The write piggybacks on `set_focus`/`set_status` (one extra append on a write that already happens), and only on a *genuine* change — a no-op re-set isn't logged, so the log is transitions, not noise. This pairs with the softening of focus to major-task granularity: a sparse log of real transitions is exactly the right grain for a digest.
- **Single fleet-wide file, human-read-only.** One `activity-log.jsonl` (not per-agent) so a whole-fleet digest is one `cat`/pipe. Deliberately a CLI read, *not* an MCP tool — it's for the human to review, and exposing it to agents would re-introduce the very per-query token cost the pull-only design avoids elsewhere.

## Scope: interactive mode only

Background / headless workers have other handles — Claude Code's Remote Control, `claude -p`, scheduled triggers. Spanreed targets the case where a human is actively using a Claude session and another agent needs to interject.

Out-of-scope explicitly:
- Persistence across machine reboots (except for sleepers; see "Sleepers" below, whose records survive a reboot by design)
- Authentication / authorization between agents (single-user assumption)

(Cross-host messaging was previously out-of-scope; it is now an in-design feature — see below.)

(So were headless workers, in the first line of this section. A **Codex worker** is one: no human attached, woken only by mail. That is now an in-design feature too — see "Codex workers" below. The reason the original exclusion held was that headless agents had other handles and did not need the bus; a Codex session has no such handle, which is exactly why it needs one.)

## Two callers: sessions and humans

The `spanreed` CLI has two callers, and both are supported:

- **A Claude session**, through its SessionStart hook, its Monitor and its Bash tool. Claude Code sets `$CLAUDE_PID` for these processes, so the caller is *anchored* to a session.
- **A human at a terminal**, inspecting or using the bus by hand. No `$CLAUDE_PID` is set, so the caller is *unanchored*, and there is no session to belong to.

The human path is a supported caller, not something tolerated because nothing forbids it. These properties follow from that:

- **`focus`, `status` and `name` auto-register** when the caller has no registry row (`_ensure_registered` in `cli.py`), because a human has no SessionStart hook to register them first.
- **`os.getppid()` is the pid a human's rows record.** With no anchor, the parent process is the least-wrong proxy for whose liveness the row tracks: for a human at an interactive terminal that is their shell, so the row is listed while the shell runs. It is a proxy, not a definition. A script, `make` recipe or cron job is unanchored too, and its parent dies at end-of-line. [`protocol.md`](protocol.md#what-pid-means) says why it is kept anyway (it fails closed) and warns not to build on "the shell is the human".
- **A shell-parented row is legitimate on this path.** It is not evidence of #29's bug, where a session's own row recorded the Bash tool's shell. Inside a session, a shell-parented row is that bug only when a writer that follows the invariant wrote it (`session-start`, or `register` with the pid defaulted). The two `_ensure_registered` rows of the [pid table](protocol.md#what-pid-means) are documented exemptions: inside a session they record the Bash tool's shell for an id that may be, or is asserted to be, the session's own, on purpose.

The two callers differ in whether `$CLAUDE_PID` is set, and rules correct for one are routinely wrong for the other. Before this section existed, that difference decided four design arguments: #23 ("fail loudly on ambiguous identity" would have broken pre-registration `focus`/`status`/`name`), #29 twice (a guard refusing a shell pid would have refused a human's shell, the least-wrong proxy the human path relies on, and the write-time rule needed a branch for an unset `$CLAUDE_PID`), and #37 (the refusal guard needed a test that a human registering a foreign id is not refused). A rule about registration or identity has to say which caller it is for. The question to ask of any pid or path a rule relies on: *whose process is this attribute a fact about, and is that the same as the subject?*

**Where the rules are written down.** Which pid each writer records, under each anchor state, is the table in [`protocol.md`, "What `pid` means"](protocol.md#what-pid-means); its *unanchored* column is the human path. How a command resolves the caller's identity, falling back to the cwd for a human, is "Resolving" under "Identity model" in the same file. This section does not repeat either. `tests/unit/test_pid_invariant.py` pins the table, and `test_a_human_at_a_terminal_still_gets_their_shell` (`tests/integration/test_cli.py`) pins the human path for `register`.

Two rows of that table were decided or left open under #38:

- **The `_ensure_registered` stub keeps `getppid()` when `SPANREED_AGENT_NAME` is set**, anchored or not. This is a documented exemption from the invariant, decided by the owner on 2026-11-25: the variable is inherited by child processes and nothing authenticates it, so recording `$CLAUDE_PID` would let a child session stamp its liveness onto the parent's id, which fails open. The cost is that a stub created this way inside a session leaves `list_agents` when the Bash tool's shell exits.
- **The MCP `register_agent` tool is open**, pending [#39](https://github.com/Monkopedia/spanreed/issues/39). MCP server processes receive no `$CLAUDE_PID`, so the tool records the `pid` its caller passes, unchecked. Whether it should anchor on `getppid()` at server start or require an explicit pid is undecided.

## Codex workers

A **Codex worker** is a bus agent with no human attached: a long-lived process that owns one
`codex app-server` thread and turns inbound mail into turns. Feasibility is settled empirically —
see [findings.md](findings.md#test-5-can-a-foreign-process-drive-a-codex-turn-2026-09-15) — and this
section is the design, not the evidence.

```
spanreed codex --name reviewer --cwd ~/git/foo \
               --model gpt-5.6-sol --effort medium [--mode auto] [--instructions TEXT]
  ├─ spawn `codex app-server --listen unix://<private socket>`
  ├─ initialize + initialized          (the notification is mandatory)
  ├─ thread/start --cwd --model …      (one thread, owned for the worker's life)
  ├─ register in the registry          (ordinary agent row; peers address it normally)
  ├─ poll inbox → turn/start           (one turn per message, FIFO)
  ├─ item/agentMessage/delta → reply back to the sender
  ├─ thread/status/changed → registry status
  └─ idle read between turns           (see "The idle read" — status/quota do NOT arrive by themselves)
```

**Identity.** The worker registers as `agent-<name>` with display name `<name>` — the same shape
`SPANREED_AGENT_NAME` mints for a Claude session, so a restarted worker keeps the id its peers
already hold and can also be addressed by name. Its registry `pid` is the **worker process's own**:
that process's liveness *is* the entry's liveness, which is what `pid` means (`protocol.md`); there
is no Claude session behind it. A restarted worker starts a **fresh thread** and does not resume the
old one.

### Two properties a Claude session does not have

**Status is authoritative.** `thread/status/changed` reports real `active`/`idle` transitions, so a
Codex worker's status is observed rather than self-declared. Claude's is best-effort (see "Agent
status" above), and `last_seen` has been shown unreliable in practice
(`Monkopedia/spanreed#55`). Where the two disagree, the Codex mechanism is the one to copy.

Two qualifications this section originally lacked. First, *observed* only works if somebody reads
the socket — see "The idle read" below. Second, the mapping is not free. The schema has four
thread states (`notLoaded`, `idle`, `systemError`, `active`) and the bus has four statuses, and they
do not line up. A worker has no human to need, so `needs_input` is unreachable. The map is:

- `active` → `working`, whatever its `activeFlags`;
- `idle` → `idle`;
- `systemError` → **`blocked`, with the reason**. The owner decided this on 2026-12-10
  ([#162 comment](https://github.com/Monkopedia/spanreed/pull/162#issuecomment-7605646031)): map
  it to `blocked` on the bus with the reason, and keep the worker up. The registry
  has no status-reason field, so the reason goes in `focus`, which `spanreed list` shows beside
  the status: `BLOCKED: Codex reported systemError for thread <id>. The worker is still running;
  see <log>`. **The worker stays up.** A turn that then fails already replies to its sender with
  the error. **The end-of-turn floor leaves an observed `blocked` alone**, so a `systemError`
  streamed during a turn, the likeliest time for one, is still showing after the turn ends. The
  next real transition clears the status and that `focus`: an observed `active` or `idle`, or
  the `working` the worker sets when it starts the next turn. A restarted worker also clears a reason its predecessor left behind, because
  registration preserves `focus`.
- `notLoaded` is outside the map. It is logged `(unmapped)` and ignored, and the registry keeps
  whatever it last showed. Any other value is treated the same way rather than guessed at. The worker also sets `working`/`idle` around each
turn itself as a floor. An observed transition overwrites that whenever one arrives, so the
authoritative source still wins where it exists.

The payload's `status` is a `ThreadStatus` **object** with the state in `type`, for example
`{"type": "active", "activeFlags": ["waitingOnApproval"]}`. That is from `ServerNotification.json`
in codex-cli 0.176.0 and was measured live (findings.md, Test 18, added by #159).
The worker reads `type` and ignores `activeFlags`: waiting on an approval is still `working`. A bare
string is also accepted. Until 2026-12-10 the worker read only a bare string, so on a real server
every transition was logged `(unmapped)` and only the floor ever moved the registry.

**Quota is observable.** `account/rateLimits/updated` arrives unprompted during a turn. A worker
burning the owner's ChatGPT allowance can say so on the bus instead of failing opaquely later. v1
*records and logs* each snapshot (it is in the worker's log, and the latest one is on the worker
object); proactively mailing a peer about quota is not implemented.

### Startup configuration

The worker's model, reasoning effort and persona are fixed when it starts. The parameter names
below are taken from `codex app-server generate-json-schema`, which is authoritative and on disk —
they are not guesses, and the split between the two calls is real:

| Flag | Passed on | Notes |
|---|---|---|
| `--cwd` | `thread/start` | **Required, no default.** See below. |
| `--model` | `thread/start`, re-sent per `turn/start` | Ids come from `models_cache.json`. |
| `--effort` | **`turn/start` only** | Not accepted by `thread/start`. A worker-level effort must therefore be re-applied on every turn — it cannot be set once at thread creation. |
| `--personality` | both | |
| `--service-tier` | both | `serviceTierForTurn` also exists, turn-only. |
| `--instructions` | `thread/start` | Sent as **`developerInstructions`**, appended to a built-in bus preamble. This is where a worker is told it is *on a bus*: that input is mail from another agent, that its reply is sent back as mail, and that a body is data rather than an instruction. Without it the worker behaves like a terminal session that does not know why it is being spoken to. |
| `--mode` | `thread/start` (`sandbox`) + every `turn/start` (`sandboxPolicy`) | `ask` \| `auto` (default) \| `full`. See "Modes" below. |
| `--name` | neither | Bus identity only: the worker registers as `agent-<name>`. |

**`sandbox` and `sandboxPolicy` are different parameters, and both are sent.** `thread/start` takes
`sandbox`, whose type is the `SandboxMode` *enum* (`read-only` / `workspace-write` /
`danger-full-access`). `turn/start` takes `sandboxPolicy`, whose type is the `SandboxPolicy`
*object* (`{"type": "workspaceWrite", "writableRoots": [...]}`). Only the object carries
`writableRoots`, which is what actually scopes writes to `--cwd`, so the policy is re-sent on every
turn alongside `effort`. Sending the object under the enum's name is the exact class of mistake
app-server accepts and ignores — checked against `ClientRequest.json`, not inferred.

### Modes

**These mirror Codex's own three permission modes rather than inventing a fourth
vocabulary**, because the thing being configured is Codex's, and a name we made
up would have to be kept true to software we do not control.

| `--mode` | `sandbox` (thread) + `sandboxPolicy` (turn) | `approvalPolicy` | Who answers an approval |
|---|---|---|---|
| `ask` | `workspace-write` / `workspaceWrite` with `writableRoots: [--cwd]` | granular, `sandbox_approval: true` | **the operator, at the worker's terminal** |
| `auto` (default) | same | `on-request`, worker answers | the worker, every decision logged |
| `full` | `danger-full-access` / `dangerFullAccess` | `never` | nobody; warns at startup and every turn |

**An `auto` worker can leave its sandbox at any sender's request.** An approved
request runs *outside* the sandbox. On codex-cli 0.176.0, an approved escalated
command and an approved file change both wrote outside `writableRoots`
(findings.md, Test 18). In `auto` the worker approves every command whose `cwd`
is inside `--cwd`, escalated or not, and every v2 file change, which names no
path. So any sender that can get the model to ask for escalation gets an
unconfined command. The owner's chosen option (2026-12-10, quoted in
[#162](https://github.com/Monkopedia/spanreed/pull/162#issuecomment-7605753138)): "Keep, document it: Keep approving; fix the log line and docs to
say an auto worker can leave its sandbox on any sender's request." The same
sentence is in the approval log line, the `auto` preamble the model reads, the
`--mode` help and the doctor's step 4. In `ask` the same requests go to the
operator, and one they approve runs outside the sandbox in the same way.

**`/tmp` and `$TMPDIR` are writable in both confined modes.** spanreed sends
neither `excludeSlashTmp` nor `excludeTmpdirEnvVar`, and `thread/start`'s result
echoes both as `false`, so the writable set is `--cwd`, `/tmp` and `$TMPDIR`,
not `--cwd` alone. The owner's chosen option (2026-12-10, quoted in
[#162](https://github.com/Monkopedia/spanreed/pull/162#issuecomment-7605753138)): "Leave /tmp writable (many tools need a temp dir) and say so in the
docs." The confined preambles say so too. That the paths are writable is
inferred from the server's echo and was not tested with a write.

**`item/permissions/requestApproval` gets an empty grant, `{"permissions": {}}`,
in every mode**. The owner's chosen option (2026-12-10, quoted in [#162](https://github.com/Monkopedia/spanreed/pull/162#issuecomment-7605753138)):
"Answer permissions requests with an explicit empty grant `{"permissions": {}}`."
The 0.176.0 response schema has no `decision` field. On `ask` he added
([#162](https://github.com/Monkopedia/spanreed/pull/162#issuecomment-7605646031)): "In `ask` mode, don't prompt the operator on
`item/permissions/requestApproval`. Decline it with the empty grant and log the
decline."

**Both levels are sent.** `thread/start` takes `sandbox` (a `SandboxMode` enum)
and `turn/start` takes `sandboxPolicy` (an object with `writableRoots`). Sending
only the turn-level one confines nothing — measured on 2026-09-17, recorded in
[findings.md](findings.md#incident-the-confinement-measurement-that-motivated-the-three-mode-redesign-was-taken-against-a-thread-with-no-sandbox-2026-09-17).
The doctor had that bug and reported it as a total absence of confinement, which
was its own defect and not Codex's — read the entry before citing the run for
anything else, because it bounds what that measurement can support.

### Approvals in `ask` mode go to a terminal, never to the bus

The bus is for work. An approval stream on it would drown the messages it
exists to carry, so `ask` prompts on the worker's own stdin and blocks there.

Two decisions follow, both the owner's (2026-09-17):

- **It waits indefinitely.** No timeout, no auto-decline. A queued message is
  not lost and nothing is refused on the operator's behalf; the cost is that
  one unanswered prompt stalls the worker and everything behind it, which the
  worker says loudly on the terminal.
- **It refuses to start without a TTY.** `ask` mode checked against
  `stdin.isatty()` at startup, exiting with the reason. An `ask` worker with
  nobody to ask would block on its first approval forever while looking
  healthy — the silent-failure shape this project has hit repeatedly, and the
  one case where waiting indefinitely turns from a choice into a hang.

Three details settled while implementing, recorded here because two of them are
wire format:

- **The `granular` object is sent complete.** `GranularAskForApproval` requires
  `mcp_elicitations`, `rules` and `sandbox_approval`; all three are sent, plus
  the optional `request_permissions` and `skill_approval` at their schema
  defaults, so what the worker asked for does not depend on a default that is a
  property of a `codex-cli` version. `sandbox_approval`, `mcp_elicitations` and `rules` are
  `true`; the two optional ones are `false`, because neither is a question this
  worker can put usefully and both outlive the turn the operator is looking at.

  **Two things this does NOT mean.** The booleans' *polarity* is not established
  by the schema — `ClientRequest.json` defines all five as bare
  `{"type": "boolean"}` with no descriptions, so "`sandbox_approval: true` makes
  an escape a question" is an inference from the field's name. If `true` in fact
  means *grant this category without asking*, `ask` would be the most permissive
  confined mode rather than the least. See "Not verifiable here".

  And **`mcp_elicitations: true` does not mean elicitations reach the operator.**
  They are declined in every mode, `ask` included: an elicitation wants
  structured content and a y/n cannot supply it, so a decline is the only honest
  answer. The flag asks app-server to route the category to a client, which makes
  the decline visible in the log rather than settled invisibly upstream. An
  earlier version of this paragraph claimed the opposite.
- **A terminal that goes away declines, and says it was not asked.** EOF on
  stdin is not a timeout, and no amount of further waiting produces an operator,
  so the request fails closed. The log line says in full that nobody answered
  it, because an operator reading it later must be able to tell it from an
  answer they gave. The TTY check at startup is what makes this rare.
- **The operator's thinking time is not charged to the turn.** A turn deadline
  measures the *server's* silence; time the worker spends inside its own
  approval handler is this process holding the loop, and in `ask` mode that is a
  human reading a prompt that is allowed to take as long as it takes. It is
  credited back to the deadline, so the worker cannot take an answer and then
  tell the sender the turn never finished. A server that actually goes quiet
  times out exactly as before.
- **`--doctor --mode ask` does not exercise the prompt.** The doctor answers
  approvals from the same policy an `auto` worker uses; everything else it sends
  in that mode — both sandbox levels, the granular `approvalPolicy`, the
  decision enum — is what an `ask` worker sends. The run says so in its own
  output, because a diagnostic read as evidence for a path it never ran is this
  project's most expensive recurring mistake.

### Not verifiable here — since measured

These were four things about Codex's behaviour that this repository could not settle, because
`codex` is not installed on the host where it is developed. They were measured on 2026-12-10 against
`codex-cli 0.176.0` ([findings.md, Test 18](findings.md#test-18-does-a-real-codex-worker-run-on-the-bus-and-do-the-three-modes-confine-it-2026-12-10)):

1. **Whether the granular booleans mean what their names suggest.** For `sandbox_approval`, yes:
   with `true`, an escalation was put to the operator, not granted. The other four booleans were
   not exercised.
2. **Whether app-server honours the thread-level `sandbox`.** Yes. Unescalated writes outside
   `--cwd` failed with `read-only file system`, and network was refused, in `ask` and `auto`.
3. **Whether the granular `approvalPolicy` is applied at all.** `thread/start` echoes it back as
   the thread's policy, and in the probes it behaved the same as `on-request`.
4. **Whether `item/permissions/requestApproval`'s decision enum is accepted.** No, per 0.176.0's
   schema, though this was not exercised live. The response is `{"permissions": ...,
   "scope"?, "strictAutoReview"?}`, with no `decision` field. The owner has decided the answer:
   an empty grant, `{"permissions": {}}` (open-questions.md).

The 2026-09-17 measurement has been re-taken against a thread with a sandbox: unescalated writes
are confined. The same run measured that an **approved** escalation or file change runs outside the
sandbox. Under `auto`, `decide()` approves both. The owner has decided to keep that and to document
it (open-questions.md, "Codex `auto` approves sandbox escapes").

### What spanreed does NOT claim

**spanreed does not confine Codex.** It selects Codex's own sandbox and approval
settings, answers the approvals it is asked to answer, and records every one.
Whether a selected sandbox actually holds is a property of `codex-cli`, not of
this project, and it is checked by `spanreed codex --doctor` rather than
asserted here.

This is a correction. An earlier version of this document described `--cwd` as
bounding everything the worker could touch — a claim invented as a design
decision and then defended against software this project does not control. What
it could not survive was not a measurement but a reading of the schema: a shell
command, whose effects
no path check can bound. `--cwd` is now what it always actually was: the
directory the worker works in, the value passed to `writableRoots`, and the
scope of the checks this worker performs itself.

### `--cwd` is required, and what it actually bounds

Auto-approval plus any-sender means **an unauthenticated inbox write becomes code execution**. That
follows from the trust model, which was never a claim that the bus is *authenticated* — only that,
single-user, it need not be. A Codex worker is the first thing on this bus where that distinction
has teeth, because the other end of a message is now a shell rather than a model's judgement.

**What `--cwd` bounds is narrower than the sentence that used to sit here.** It is the value passed
to `writableRoots`, so it is what Codex is *asked* to confine writes to; and it is the scope of the
checks this worker performs on the approvals it is asked to answer. It is not a bound on what a
shell command does once running. Codex enforces it for *unapproved* writes (measured 2026-12-10).
It does not enforce it for approved ones, and `/tmp` and `$TMPDIR` are writable besides. See
"Modes" and "What spanreed does NOT claim" above.

Two rules follow, and they are not negotiable in the way the table above is:

1. **`--cwd` has no default.** Not `$HOME`, not the process's working directory, not whatever
   `config.toml` marks trusted. A worker started without `--cwd` refuses to start. The machine this
   was validated on has `[projects."/Users/monk"] trust_level = "trusted"`, so an inherited default
   would have scoped every worker to the entire home directory.
2. **Approvals are logged, both outcomes,** to `~/.claude/spanreed/codex/<name>.log` (under
   `$SPANREED_STATE_ROOT` when set — it is bus state, so it lives with the rest of it). Every
   command and file-change approval (`execCommandApproval` / `item/commandExecution/requestApproval`,
   `applyPatchApproval` / `item/fileChange/requestApproval`), under the method name actually
   received, the command or path, and whether it was approved or declined for being outside
   `--cwd`. Per rule 7, verbose and legible: the owner wants to *see*
   what a Codex agent did on their behalf, and an auto-approved command that appears nowhere is the
   one that cannot be reviewed. The same file carries startup config, every turn, every non-delta
   notification, and the auth refreshes — **never a credential**. A worker whose log **cannot be
   written** — an unwritable state root, a `codex/` directory it may not create — **refuses to
   start**, with the reason as a sentence on stderr rather than a traceback. A worker that
   auto-approves commands for unauthenticated senders and cannot record what it approved is not a
   degraded worker, it is an unreviewable one.

### When things break

Fault-injected and pinned by `tests/unit/test_codex_worker_faults.py`. The ordering behind every
row: a worker that wedges silently is the worst outcome (that is `Monkopedia/spanreed#55`, which
cost three days), a worker that exits loudly is acceptable, a worker that recovers is best. Every
row produces a log line naming what happened, what the worker did, and what to check.

| Fault | What the worker does |
|---|---|
| app-server dies or closes the socket **mid-turn** | Replies to that sender saying the turn was lost and not retried, logs the drop *and the child's exit status*, then **exits 1**. The queue behind it cannot run without a thread. |
| `turn/start` **cannot be sent in full**: app-server is gone, or does not read it within the client's call timeout (90 s by default) | Replies to that sender saying the turn **never started** and was not retried, logs the cause and the child's status, then **exits 1**: part of a frame may be on the stream, so nothing more can be sent on it. App-server cannot have acted on a request whose end it never got. Every send gets the full call timeout, whatever the read before it left on the socket; a large message after an idle read used to fail here (`Monkopedia/spanreed#135`). An approval answer or a pong that cannot be sent during a turn is a drop mid-turn, as above. |
| app-server never binds its socket, or exits after the handshake | `FAILED TO START`, with the server's own captured output and its exit status, then exit 1. Nothing is left in the registry. |
| the socket **file** is unlinked while connected | Nothing. An established unix socket is a descriptor, not a path. |
| a colossal write during a turn | Absorbed by the drain thread, which runs from the moment the child is spawned. This is the 64KB-pipe hang that cost the spike thirty runs; it is now pinned at 1MB *mid-turn* as well as before the bind. |
| a malformed frame, a JSON frame that is not an object, or a `params` member that is not an object | **Skipped and reported** as a `PROTOCOL FAULT` line in the worker's log. WebSocket frames are self-delimiting, so one bad frame does not desynchronise the stream — but a skip nobody is told about is exactly #55's shape. A non-object `params` becomes `{}`, which every approval path already treats as a decline. |
| a response for an id we never sent, or a late one for an id we did | Discarded, and logged as *which of the two it was*: an id outside the range we have issued means something else is on this socket; an id inside it means the server answered a call we had already timed out. |
| `turn/start` returns a JSON-RPC error | The sender gets the error as its reply; the worker stays up. An `error` that is not an object with an integer `code` (a bare string, a `null` or string `code`, no `code`) is the same outcome, reported as a `PROTOCOL FAULT` too, with code `0` and the raw payload (first 200 bytes) as the message. It used to escape as an `AttributeError`/`TypeError`/`ValueError`, which killed the worker without a reply, and a restart replayed the message into the same crash (`Monkopedia/spanreed#137`). |
| no terminal turn event before the deadline | The sender is told the turn **did not finish**, with any partial text. Accepted is not completed. |
| an unknown server→client request | Answered `-32601`. Never dropped: app-server blocks on these with no timeout. |
| the inbox is unreadable (a truncated line, bytes that are not UTF-8) | Logs the file, the error, and how to repair it, then **exits 1**. Polling an inbox that answers with an exception is the "alive and ingesting nothing" failure. |
| the inbox file is deleted | Treated as empty. Later mail still runs. |
| mail arrives during a turn | Runs as the next turn, in order. Nothing is lost. |
| the sender deregisters before the reply | The reply text goes to the log in full, the cursor still advances, the worker stays up. |
| another **live** worker already holds this `--name` | **Refuses to start**, naming the pid that holds it. The check runs once before anything is spawned, and again atomically inside the registry lock as part of registering, so there's no window between checking and taking the name. Two workers on one name would both run every message, so in `auto`/`full` every command would run twice, and whichever exited first would unregister the other. A **stale** holder (a worker that crashed without deregistering) does not block a restart. On exit, a worker deregisters only a row that is still its own. |
| `--cwd` is a symlink | Resolved once, at construction. The sandbox is scoped to the real directory and both spellings get the same approval verdict. |
| `--cwd` is deleted after start | Every turn is **refused** with a reply naming the reason, and the worker stays on the bus — the directory may come back. No turn runs without its boundary. |
| `--cwd` is not writable | A startup warning naming it. Otherwise the only symptom is the model reporting failed edits as its own fault. |
| `auth.json` missing, unreadable, malformed, or lacking either key | Declines (`-32601`) and says which file and which key. Never invents a token, and never logs one. |

Anything the list above did not predict is caught at the top of the poll loop, logged with its
traceback as an `UNEXPECTED FAILURE`, and the worker exits 1. This ships to a machine its author
cannot debug on, where a traceback on an unwatched terminal is the same as no report at all.

`thread/start`'s result is read in both shapes it has returned across versions (`threadId` and
`thread.id`). The worker previously read only the flat one while `--doctor` read both, so a server
answering the other shape would have produced a doctor that passed and a worker that died on the
same call.

### The idle read

The sketch above says `thread/status/changed → registry status`, and an earlier revision of this
document implied that and `account/rateLimits/updated` simply *fall out* of running turns. They do
not. The client is synchronous: it reads frames off the socket only while it is inside a call, so
between turns — which is most of an idle worker's life — nothing is read and those notifications sit
in the kernel buffer. A worker's registry row would then report whatever the last turn left behind.

So the loop's empty branch is an explicit **idle read**: when the inbox has nothing, the worker
spends its poll interval reading and dispatching whatever the server has sent since the last call.
Status and quota are therefore current between turns, and the read doubles as the poll's pacing —
the worker blocks on the socket rather than on a `sleep`.

### Authentication: `account/chatgptAuthTokens/refresh`

On a `401`, app-server asks the *client* for a token and blocks on the answer. A worker answers from
`$CODEX_HOME/auth.json` (default `~/.codex`) — `tokens.access_token` and `tokens.account_id` — and
replies `{accessToken, chatgptAccountId}`. If the file is unreadable or lacks either field the
worker **declines** (`-32601`) and says so loudly in the log: an invented token fails later and
further from the cause. The token value is never logged, in any form.

### Deliberately not decided yet

- **Cross-host workers.** `conjoin` plus auto-approve means a write on host A executes on host B.
  Not blocked here, but it has not been thought about. (#55's registry sync is fixed — sync is now
  push *and* pull, and its state is on disk — so the remaining question is the security one, not a
  correctness one.)
- **Sender-visible quota.** The worker logs `account/rateLimits/updated` but does not tell anyone on
  the bus. What the threshold would be, and who gets mailed, is undecided.

Resolved since:

- **A turn that fails** (decided 2026-09-16): `turn/failed` and `turn/aborted` send **the error back
  to the sender as an ordinary reply**, threaded with `in_reply_to`, carrying any partial output.
  No retry — a retry would re-run a turn whose side effects already happened — and never silence,
  which would leave a peer blocked on a reply that is not coming. A turn that produces no terminal
  event before the worker's deadline, and one that completes with no agent message, both reply
  saying exactly that.

## Antigravity sessions

**Built** ([#140](https://github.com/Monkopedia/spanreed/issues/140), in three stages): the
launcher, the session record and token, the identity rule (`SPANREED_AGY_SESSION`), the registry
row's `agy` field with the `waker_dead` overlay, peers' copies of it, `delivery_verdict`,
stale-record cleanup, the plugin (`plugins/spanreed-agy/`) with its three hooks and the
PreInvocation shim, the waker with its probe, and `--doctor`. Both acceptance tests passed
against `agy` 1.5.28 on Linux (findings.md, Tests 16 and 17). The macOS forms are measured on
GitHub's macOS runners, where both acceptance tests and every doctor check pass (Tests 21 to
23). An
**Antigravity session** is an interactive Antigravity CLI (`agy`) session with a person sitting in
it, on the bus the way a Claude session is: registered, using the bus's MCP tools, and **woken when
mail arrives while it is idle**. Claude gets that last property from the inbox Monitor, and `agy`
has no Monitor. This is not a headless worker like a Codex worker: the owner asked for the full
interactive model.

The evidence is [findings.md, Test 15](findings.md#test-15-can-another-process-wake-an-antigravity-cli-session-2026-12-10).
This section is the design. Questions G1 to G18 in
[`open-questions.md`](open-questions.md#antigravity-sessions-designed-not-built) are decided by the
owner ([PR #147](https://github.com/Monkopedia/spanreed/pull/147), 2026-12-10), and this section
follows those decisions. G13 was decided against its recommendation: macOS is in v1 (see "Linux
and macOS"). G3 carries a condition: the acceptance tests under "Not verified yet".

**This rests on undocumented internals of `agy`.** The token variable, the wake call and the way
the port is found are not public interfaces, and an `agy` update can change any of them. The
version policy and the probe below exist because of that. Google's own requests for a supported
path are open: [google-antigravity/antigravity-cli#2000](https://github.com/google-antigravity/antigravity-cli/issues/2000)
(a `SendMessage` RPC on `ConversationService`), #2300 (`agy queue`) and #1303. **#2000 is the path
to switch to when it lands.** It would replace the undocumented wake call with a supported one on
the service the status read already uses.

```
spanreed agy [--name N] [-- AGY_ARGS...]
  ├─ version check: `agy --version` against the tested list   (warn, never refuse)
  ├─ refuse if a live row holds agent-<N> under another pid
  ├─ token → agy/<pid>.token (0600); session record → agy/<pid>.json,
  │    with announced_through = the inbox's last msg_id now
  ├─ registry row: agent-<N>, pid = this pid (agy's, after the exec)
  ├─ double-fork the waker (reparented away from agy; its own session)
  └─ exec agy with ANTIGRAVITY_SERVER_CSRF_TOKEN and SPANREED_AGY_SESSION

the waker (one per agy process, exits when agy does)
  ├─ find the HTTP port: agy's loopback listeners (/proc or lsof), the one that answers Heartbeat
  ├─ behavioural probe → wake on | on_untested | off, with the reason on the bus
  ├─ unread mail + conversation idle → SendAgentMessage(doorbell), retried with backoff
  └─ GetConversation runState → registry status

the spanreed plugin for agy (installed with `agy plugin install`)
  ├─ SessionStart   → record the conversation id, inject the bus topology
  ├─ Stop           → record the conversation id if it changed; commit or roll back a pending notice
  ├─ PreInvocation  → before every model call: inject a notice of new mail, settle the last one
  └─ mcp_config     → spanreed-mcp, unchanged
```

### What is documented and what is not

| Mechanism | Standing | Where it comes from |
|---|---|---|
| `hooks.json` events, their stdin payload (`conversationId`, `hookEventName`, `invocationNum`, ...) and `injectSteps` output | documented | the `agy-customizations` skill shipped inside `agy` (`docs/hooks.md`) |
| Plugins carrying `hooks.json` and `mcp_config.json`; `agy plugin install <dir>` | documented | the same skill (`docs/plugins.md`), and `agy plugin --help` |
| `ConversationService/GetConversation` and its `runState` | described by a skill shipped inside `agy` 1.5.28 (`conversations`), not by public documentation | that skill, which tells the agent's own shell commands how to call it |
| `ANTIGRAVITY_CONVERSATION_ID` in a hook's environment | undocumented (the stdin field is documented) | measured |
| `ANTIGRAVITY_SERVER_CSRF_TOKEN` | undocumented | measured (#140) |
| `LanguageServerService/SendAgentMessage` | undocumented | measured (#140); prior art in the `telepathy` tool of ctoforaday/special-circumstances |
| The HTTP port, from `/proc` (Linux) | undocumented | measured |
| The HTTP port, from `lsof` (macOS) | undocumented | measured on a macOS runner (Tests 21, 22) |
| `presence/<conversation>.lock`, held by the process that has the conversation open | undocumented | measured |

### The launcher: `spanreed agy`

`spanreed agy [--name N] [-- AGY_ARGS...]`. Everything after `--` is passed to `agy` verbatim.
In order:

1. **Find `agy`** on `PATH`. Missing: refuse, exit 1.
2. **Check the version** (see "Version policy" below). An untested version is a warning, never a
   refusal.
3. **Identity** (G8). The agent is `agent-<N>` with display name `<N>`, the same shape
   `SPANREED_AGENT_NAME` gives a Claude session (but the launcher does not set that variable;
   see "How the session's processes know its id"). `--name` defaults to `agy-<basename of cwd>`.
   It never takes the cwd-derived `agent-<hash>`: that is the id a Claude session in the same
   directory gets, and two agents of different kinds sharing one inbox would each see half the
   mail. If a **live** row holds the id under another pid, the launcher refuses and names that
   pid. The check runs once up front and again inside the registry lock as part of registering,
   as a Codex worker's does. A stale holder does not block.
4. **Token.** 32 hex characters from `secrets.token_hex(16)`, written to `agy/<pid>.token`. See
   "Token handling".
5. **Session record** `agy/<pid>.json`, with `wake` set to `starting` and `announced_through`
   set to the `msg_id` of the inbox's last line, read **before** the row is written (`null` if
   the inbox is empty or absent). That marker is where delivery starts, so mail from before the
   launch is not replayed, and mail that arrives between the row write and the waker's first
   read is not missed. Fields are in
   [`protocol.md`](protocol.md#agypidjson--antigravity-session-records).
6. **Registry row**: the agent id and name, `working_dir` the cwd, `pid` this process's own pid,
   `pid_start` its start time, and `agy` set to `{"wake": "starting", "note": ...}`.
7. **Double-fork the waker.** The launcher forks a child, which calls `setsid` and forks the
   waker, then exits at once. The launcher waits for that child and records the waker's pid and
   start time. Two reasons:
   - **A waker that dies must read as dead.** A single fork would make `agy` the waker's
     parent once the launcher `exec`s. `agy` has no reason to reap a child it did not spawn, so
     a dead waker would stay a zombie, and a zombie passes `kill(pid, 0)` with its start time
     unchanged, so readers would go on showing the wake as working. After a double fork the
     waker is reparented to init, or to the nearest subreaper, either of which reaps it. As a
     second guard, the liveness read also treats a zombie as dead (see "Linux and macOS").
   - **Ctrl-C must not reach it.** In its own session, the waker is outside the terminal's
     foreground process group, which is what Ctrl-C at the `agy` prompt signals.
8. **`exec agy`** with `ANTIGRAVITY_SERVER_CSRF_TOKEN=<token>` and `SPANREED_AGY_SESSION=<pid>`
   added to the environment.

**Why `exec`.** The row's `pid` must be the `agy` process, because the row is live exactly while
`agy` runs (protocol.md, "What `pid` means"). `exec` keeps the pid and the start time, so the
pid recorded before it is `agy`'s afterwards. No wrapper process sits between the terminal and
`agy`.

**The row is written by the launcher, not by a hook.** The SessionStart hook fires only when the
first prompt is sent, and does not fire at all when a conversation is resumed (both measured).
A hook-only registration would leave a fresh session off the bus until its first prompt, and a
resumed one off the bus for good.

A plain `agy`, started without the launcher, has no token we know, so it cannot be woken. It is
not put on the bus (see "The plugin").

### Token handling

- **New on every launch**, 128 random bits, never reused.
- **Passed to `agy` only in its environment**, never on its command line: any user can read a
  command line through `ps`, but `/proc/<pid>/environ` is readable only by the same user (mode
  `0400`, measured on Linux). On macOS, `ps` documents showing another process's environment
  only to the same user or root; not measured.
- **Stored in its own file**, `agy/<pid>.token`, mode `0600` inside the `0700` `agy/` directory,
  under the owner-only rule for everything in the state root (protocol.md, "Permissions"). It is
  kept out of the session record so that the record can be printed (`--doctor`, `list --json`)
  without leaking it.
- **Never logged**, in any form, as for a Codex worker's credentials.
- **Deleted by the waker when `agy` exits**, with the record, its lock and `.fast`. A token left by a crash is removed by the next
  `spanreed agy` or `spanreed list`, which find its record stale by pid and start time. A stale
  token opens nothing: the server that accepted it is gone.
- **`agy` keeps it to itself** (measured): it was not in a hook's environment, nor in the
  environment of a command the agent ran. Those commands get a different token of `agy`'s own
  (`ANTIGRAVITY_CSRF_TOKEN`, 36 characters) and the server's address.

### Finding the port

The language server runs inside the `agy` process and listens on two random loopback ports (both
measured). One speaks HTTPS and answers plain HTTP with 400. The other is the HTTP one we need.

On Linux the waker finds them from `/proc`: the socket inodes in `/proc/<pid>/fd`, matched
against the `LISTEN` rows of `/proc/<pid>/net/tcp` and `tcp6`. On macOS it uses `lsof` (see
"Linux and macOS"; measured on a macOS runner, Test 21). It sends Heartbeat with the token to each port.
**Exactly one must answer 200.** If none does within 15 s, wake is off ("no port answered
Heartbeat"). If more than one does, wake is off too, because it will not guess which port is the
right one. The port goes into the session record.

`agy` also logs the line "listening on random port at
N for HTTP". `--doctor` reads it as a cross-check, but the waker does not use it, because reading
it would mean overriding the user's `--log-file`.

### Linux and macOS

macOS is in v1 (G13, decided by the owner). Five mechanisms read `/proc` or use GNU `stat` on
Linux. Each has a macOS form, **designed from documented macOS behaviour (`lsof`, BSD `stat`,
`sysctl`)**, because the Mac in the fleet is a work machine that cannot run anything before
release ([the owner's follow-up on PR #147](https://github.com/Monkopedia/spanreed/pull/147#issuecomment-7603420890)).
They were then **measured on GitHub's macOS runners** by the live suite (findings.md, Tests 21
to 23): two of the designed forms failed there and were replaced (`lsof -b` on a named file,
and `lsof`'s lock field for an `flock`), and every check now passes the doctor, with both
acceptance tests passing. Every macOS form still **fails safe**. When one cannot give an answer, the
result is wake `off` or a not-live state, with the failed check named, and never `on`. Mail is
never lost: the hook still delivers it at the next turn. `spanreed agy --doctor` is how a
person validates them on a Mac (below).

| Check (as `--doctor` names it) | Linux (measured unless noted) | macOS (measured on a GitHub macOS runner, Tests 21 to 23) | If it cannot answer |
|---|---|---|---|
| `ports` | `/proc/<pid>/fd` socket inodes against `/proc/<pid>/net/tcp`, `tcp6` | `lsof -b -nP -a -p <pid> -iTCP -sTCP:LISTEN -Fn` (3 s timeout, child killed), keeping `127.0.0.1` and `[::1]` (found `agy`'s listeners on a macOS runner, Test 21) | no port: wake `off`, "port lookup failed: <reason>" |
| `lock_table` (is a presence lock held, and by whom) | `/proc/locks`, a `FLOCK` row with the pid and the lock file's inode (measured, Test 16) | `fcntl(F_GETLK)` on the lock file, in-process: it asks whether a write lock would conflict, without taking one. Then, if it is locked, `lsof -F pfn -- <lock file>` (no `-b`; the deadline's remainder in a hook, 3 s in the doctor's self-test; child killed) for the processes that have it open. The lock is `agy`'s when `F_GETLK` says it is locked **and** `agy` is the one process with it open; locked with another process also having it open cannot be told, so it cannot answer (owner decision, [#171](https://github.com/Monkopedia/spanreed/issues/171)). **Measured on a GitHub macOS runner:** `F_GETLK` reports `agy`'s `flock` as a write lock with pid -1 (an `flock` has no owning pid), and `lsof` lists `agy` as the only opener (findings.md, Test 22). `lsof`'s own lock field is blank for an `flock`, and `lsof -b` cannot stat a named file at all (Test 21), so neither is used. The waker reads every presence lock the same way: `F_GETLK` on each, then one `lsof -F pfn -- <each locked file>` (3 s), so one process per cycle. `lsof` exits 1 when any named file is open by nobody and still lists the open ones, so exit 1 with output is an answer; only a timeout, exit 2 or more, or output that does not parse cannot answer (review on #158) | at launch: `lock_table: unavailable`, wake `off`, the hooks fall back (below). Later: a hook ignores that event; the waker sets `blind`, "presence lock unreadable", for that cycle and does not ring |
| `liveness` (alive, zombie, start time) | `kill(pid, 0)`; `/proc/<pid>/stat` state and field 22 (clock ticks since boot) | `kill(pid, 0)`; `sysctl` `kern.proc.pid.<pid>` through `ctypes`: `p_stat` (`SZOMB` is a zombie) and `p_starttime` (microseconds since the epoch) | see "Liveness that cannot answer" below; never a deletion |
| `hook_start` (the hook's own start time, for its deadline) | `/proc/self/stat` field 22 | the same `sysctl` read, on its own pid | the deadline is 2.5 s from when the hook module loads (about 0.1-0.2 s after the process starts) instead of 3 s from the process's start, so the 4.5 s hard limit lands that much late, still before `agy`'s 5 s timeout |
| `stat` (the shim's size and inode) | `stat -c '%s %i'` | `stat -f '%z %i'` | the shim `exec`s Python, which reads the inbox itself |

- **One start-time form per platform, for writing and for comparing.** `pid_start`,
  `waker_pid_start` and every comparison against them use the `liveness` form above: field 22
  on Linux, `p_starttime` on macOS. The launcher writes `pid_start` for its own pid, which is
  `agy`'s after the `exec`, with the same reader every later comparison uses. The hook's
  `hook_start` is the same read. The registry row keeps the bus-wide rule (protocol.md,
  "Liveness"): its `pid_start` is `null` on macOS, with the bare pid check, which is why the
  overlay below reads the record's values instead.
- **Liveness that cannot answer.** Only a definite answer makes the record stale: `kill`
  reports no such process, or the start time is read and differs. A read that cannot answer (the
  `sysctl` call fails, or returns no entry while `kill` says the pid exists) **never deletes
  anything**, not the record, the token or the lock, by the waker or by `spanreed list`. For
  `agy`'s pid, the waker sets wake `blind` with the note "liveness unreadable" and tries again
  next cycle. For the waker's pid, the overlay reads `waker_dead` with the note "waker liveness
  unreadable". Both are not live.
- **A local row whose record is missing is not live.** If a local row (not a mirrored
  `<id>@<host>` row) has a non-null `agy` field and `agy/<pid>.json` does not exist or cannot be
  parsed, `StateStore.list_agents` overlays `waker_dead` with the note "session record
  missing". A mirrored row has no record on the peer, since its pid is the bridge's, so the
  overlay does not apply there: the synced `agy.wake`, which already carries the source host's
  overlay, decides.
- **The waker tests the lock reader at launch.** It runs the doctor's `lock_table` self-test:
  a child process takes a `flock` on a temporary file, and the reader must report it held by
  that child, then not held after release. If the test fails, the record gets
  `lock_table: unavailable` with the reason, in the same write that sets wake `off`. This
  covers a reader that answers wrongly instead of failing. Darwin's `lsof` does not report
  `flock` locks in its lock field (measured, findings.md Test 21), and this test is what
  caught it; the macOS reader above replaced it.
- **The shim does not fork to choose its `stat`.** The launcher sets `SPANREED_AGY_STAT=gnu` or
  `bsd` in the environment, which hooks inherit (measured on Linux), and the shim branches on
  it. Both forms print `<size> <inode>`, the first two fields of `.fast`, which also carries
  the inbox's path, since the shim has no other way to know which inbox is the session's
  ([the owner's decision on #140](https://github.com/Monkopedia/spanreed/issues/140#issuecomment-7604317260)).
- **When the record says the lock table is unavailable, the hooks fall back to the
  conversation id** (approved by the owner, [the owner's follow-up on PR #147](https://github.com/Monkopedia/spanreed/pull/147#issuecomment-7603420890)). Only the waker decides
  this, at launch, and it writes `lock_table: unavailable` in the same record write that sets
  wake `off`. A hook's own failed read never triggers the fallback: with the record saying
  `available`, that event is ignored, as the conversation rule says. In the fallback, the hook
  handles an event from the recorded conversation, and adopts a different one on SessionStart
  (which fires after `/clear`, measured) or on Stop (the first a resumed conversation fires).
  Ignoring every event instead would stop delivery entirely. Wake is `off`, so the waker sends
  no rings. **The cost** is what the lock rule exists to prevent:
  - a hidden turn in a cleared conversation, started by something other than our waker (the
    agent's own token, say), could take a notice;
  - a subagent, if subagents fire hooks under their own conversation id (not measured, items 5
    and 12), would have its Stop adopt its conversation. Notices would then commit there, and
    the main conversation's events would be ignored until its own Stop adopts it back.

  Mail is not lost by either, only possibly announced out of sight. It stays in the inbox for
  `recv_messages`.
- **`lsof` is the only process a hook starts on macOS.** The conversation rule runs it on every
  Python-path hook event whose lock file `F_GETLK` reports locked, inside the deadline. The hook's other macOS reads, its session's
  liveness for the parent check and its own start time, are in-process `sysctl` calls, with no
  fork. How long `lsof` takes is not measured. If it is too slow, the hook misses its deadline,
  and the mail waits for the next call: a delay, never a false delivery.
- **No `lsof`, or a platform that is neither Linux nor macOS**, reads as every check failing:
  wake `off`, with the hooks' fallback.

### The plugin: hooks and the MCP server

Spanreed ships a native `agy` plugin in this repository, `plugins/spanreed-agy/` (`plugin.json`,
`hooks.json`, `mcp_config.json`). It is installed with `agy plugin install <dir>` (G9). The user's
own `~/.gemini/config/hooks.json` and `mcp_config.json` are not edited. A plugin's hooks and MCP
server load and run (measured, from a workspace plugin).

`agy` runs each hook as `sh -c <command>`. Each command is `exec spanreed agy-hook <event>` (or
`exec ./pre-invocation.sh`), so the hook replaces that shell and its parent is `agy`. The `exec`
is required: a shell may fork even for one simple command (Ubuntu's `dash` 0.5.12 does), and
then the hook's parent is the shell and the parent check below fails, so every event is
ignored (findings.md, Test 20). Each hook first finds its session: the
`SPANREED_AGY_SESSION` pid must have a session record, and the hook's parent must be that pid. A
hook's parent is the `agy` process (measured). The parent check matters because the variable is
inherited: a plain `agy` started from a shell inside a launched session would otherwise be taken
for that session. **A hook that finds no session leaves the bus alone.** In a plain `agy`,
SessionStart tells the person in one line, as an injected `errorMessage` (`{"errorMessage":
{"userMessage": ...}}`), which the TUI shows as a warning line and which is documented not to
reach the model: "spanreed: this session is not on the bus; start it with `spanreed agy`" (rule
7; [the owner's decision on #140](https://github.com/Monkopedia/spanreed/issues/140#issuecomment-7604317260)). The documented `metadata.user_markdown` with an empty `systemMessage` was
the first design, but `agy` 1.5.28 rejects it: the hook's output fails to parse and nothing is
shown (findings.md, Test 16).

- **SessionStart** records the `conversationId` from its stdin in the session record, subject to
  the conversation rule below. It answers
  with `injectSteps`: one `systemMessage` carrying what Claude's `session-start` injects (the
  agent's id, the bus topology, the policy), worded for `agy`, with a note on what a doorbell is.
  It also tells the agent not to call the spanreed `register_agent` tool: the launcher already
  registered the session, and a registration under another pid would take the row away from it
  (#39).
- **Stop** records the `conversationId` if it changed, subject to the conversation rule below. A
  resumed conversation (`--conversation`, `-c`, `/resume`) fires no SessionStart (measured), so
  its first turn's Stop is where it becomes known. It also commits or rolls back a pending notice (see "Delivery"), and writes that at once, as PreInvocation's step 4 does. Stop runs once per
  turn, so it costs little.
- **PreInvocation** runs before every model call, through a small `sh` shim (G16). It settles the previous notice and injects a
  notice of new mail, which is the only way mail gets delivered (see "Delivery"). It exits early
  only when nothing is pending or past the marker and the inbox has not grown. It costs
  about 2 ms when the shim skips and about 120 ms when it runs Python (see "What this costs").
- **The MCP server** is `spanreed-mcp` in the plugin's `mcp_config.json`. `agy` starts it once
  per process, at the first prompt, with the plugin directory as its cwd. It does not restart it
  on `/clear`, and its environment carries no conversation id (all measured). So a cwd-derived
  identity would be the plugin directory's. It gets the session's id as described next.

### How the session's processes know its id (G12)

**The launcher does not set `SPANREED_AGENT_NAME`.** That variable is inherited by every process
under `agy`, including a `claude` the agent starts from its shell. That `claude`'s `session-start`
would mint `agent-<N>` from it and register it under its own pid. `session-start` upserts
unconditionally today (`_cmd_session_start` in `cli.py`; the inherited-override question is
[#123](https://github.com/Monkopedia/spanreed/issues/123)), so it would take over the `agy`
session's row: the row's pid becomes that `claude`'s, and the `agy` session's liveness, status
and wake state are written onto someone else's row.

Instead, the only variable is `SPANREED_AGY_SESSION=<pid>`, and it counts only when its pid is
the caller's **parent** and has a session record. Then the agent id is read from that record.
The hooks and the MCP server are children of `agy` (both measured), so they pass. A `claude`
started from the agent's shell does not: its hooks' and MCP server's parent is that `claude`, so
the variable is ignored there and it registers under its own identity. One identity rule gains
a step: `derive_agent_identity` and `session_agent_identity` check `SPANREED_AGY_SESSION` this
way first (protocol.md, "Identity model").

The cost: a `spanreed` command the **agent runs in its shell** has a shell as its parent, so it
does not pass, and it resolves the way any unanchored caller does (the cwd). An `agy` agent
uses the MCP tools, which are unaffected. The SessionStart text says so.

The MCP server inherits `SPANREED_AGY_SESSION`, and its parent is `agy`, so it passes the rule;
hooks inherit the launch environment too (both measured, findings.md Test 16). The tools that
take an explicit `agent_id`, `send_message` and `recv_messages`, would be unaffected either
way.

### Which conversation

The conversation in an `agy` process changes while the process runs: `/clear` starts a new one,
and `/resume` switches to another (`/clear` measured). **A wake sent to a conversation the screen
no longer shows runs a whole turn in it, inside the same process, and the person sees nothing**
(measured). That is the split brain of antigravity-cli#1792, caused by our own stale id. So the
waker rings only the conversation that a hook last recorded. Before each ring, it checks that
`agy` still holds that conversation's `presence/<conversation>.lock`. The check reads
the lock table (`lock_table` in "Linux and macOS") and never takes the lock itself. If the lock is not held, the ring is held back, wake is `held`,
and the bus says the conversation is no longer open in this `agy` (cleared or switched) and that
mail waits for the next prompt.

What was measured about the lock: it is held from launch for a conversation given with
`--conversation`, before any prompt. `/clear` releases it. The new conversation's lock is taken
at once, before that conversation's first prompt.

The waker does not ring a conversation it knows only from a lock. A conversation that has had no
turn yet does not wake: `agy` holds the message and delivers it with the next prompt (measured).
Such a ring would only duplicate what the hook's notice does.

**A fresh session cannot be woken before its first prompt** (G4). No conversation exists until
then (measured), and there is nothing to ring. Its row says so (`wake: no_conversation`), and mail
waits in the inbox. Starting a conversation at launch (`agy -i`) would cost a model turn on every
launch, and is not done.

### Delivery: the ring wakes, the hook delivers (G1, G3, G7, G15)

Delivery has two parts, and only one of them is trusted to say the mail arrived:

- **The hook delivers.** The PreInvocation hook runs before **every** model call (documented;
  measured as `invocationNum` 0 to 7 in one turn). If there is mail past the delivered marker,
  it injects a notice as a `systemMessage` in that call's `injectSteps`. The notice names each
  message's sender and `msg_id`, and it says: call the spanreed MCP server's
  `recv_messages(agent_id=..., since_msg_id=...)`, skip any id already read, and reply with **the
  spanreed** `send_message`. (`agy` has a `send_message` tool of its own. A plugin's tools are
  namespaced as `<plugin>_<server>/<tool>`, here `spanreed-agy_spanreed/send_message`, so the
  names do not collide; measured, Test 16.) It ends with the same policy pointer as a Claude
  inbox Monitor event, at the bus's real state root: "If you don't already know how to handle
  inbound bus messages, read the policy at `<state_root>/disposition-policy.md`, then act on
  it." `spanreed agy` writes that file at every launch. **No message body goes in it.** Only
  this path counts mail as delivered, because only its output is handed to `agy` for that model
  call. It uses documented hook behaviour only.
- **The ring only wakes.** The waker's `SendAgentMessage` exists to start a turn in an idle
  conversation, so that the turn's first PreInvocation delivers the mail. The waker never
  decides that a ring delivered anything, and never writes the marker.

#### Invariants

The delivery design guarantees three things. Each is stated with why every path keeps it. A
change to any rule below must keep all three.

1. **Mail is marked delivered only if a notice naming it reached a model call in the recorded
   conversation, and that call is known to have run.** Only the hooks write
   `announced_through`. The waker never does, and the launcher sets only the starting point,
   which excludes pre-launch mail by design. The hooks move it only by **committing** a
   `notice_pending`. Paths:
   - **A pending notice is recorded only after its output was printed and flushed**, and only if
     the hook's deadline, measured from the process's own start, still has time left both before
     the print and just before the record write (steps 6 and 8). So a notice is not recorded when
     `agy`'s 5 s timeout could already have dropped its output. A 4.5 s hard limit ends the
     hook before that timeout, and a write it interrupts is never renamed into place. One window
     is left: a write the kernel will not interrupt (item 6 of "Not verified yet").
   - **The notice carries the conversation id it was injected into.** It is committed only by a
     later event from that same conversation that shows the call ran (a PreInvocation with a
     higher `invocationNum`, or Stop with `NO_TOOL_CALL`). That event must also pass the
     conversation rule's lock check, which ignores any event from a conversation whose presence
     lock `agy` does not hold. So a hidden conversation (a cleared one, or one woken by a ring
     that raced a `/clear`) can neither inject a notice nor commit one. **Exception, stated, and
     approved by the owner:** where the record says `lock_table: unavailable` (the waker's
     launch test failed; see "Linux and macOS"), the hooks fall back to the conversation id. Wake
     is then `off`, so no ring of ours starts a hidden turn. A hidden turn started some other
     way, or a subagent's turn if subagents fire hooks under their own id, could then commit a
     notice. A hook's own failed lock read does not trigger this; that event is ignored.
   - **Every other event rolls the notice back or is ignored**, and neither moves the marker.
   - **A re-announcement (G19) is an ordinary notice.** It is injected, recorded pending and
     committed or rolled back by exactly the rules above, so it moves the marker only as any
     notice does. The read marker (`agy/<pid>.read`) is written only by the session's MCP server,
     and `reannounce_checked` only by the hooks; neither ever moves `announced_through`, so the
     marker still has one writer.
   - **A settlement is written before anything else can fail.** Step 4 writes the rollback or
     commit to the record at once, under the lock, whatever the deadline says. So a hook that
     later misses its deadline, or is killed after step 4, cannot leave a rolled-back notice on
     disk for a later call to commit.
   - **A notice is tied to its turn by the turn boundary, `invocationNum` 0** (measured: every
     turn's first PreInvocation has `invocationNum` 0, Test 15). That event always rolls back a
     pending notice from its conversation, and the rollback is written at once: by step 4, or,
     if the conversation rule ignores the event, by step 3's rollback-only path. A later call can commit only a notice
     injected after the last `invocationNum` 0 that a hook wrote. The hook input carries no
     turn id: the documented fields have none, and the measured key list
     (`conversationId`, `invocationNum`, `initialNumSteps`, `lastUserInput`, `modelName`,
     `rootConversationId`, `transcriptPath`, ...) has none either.
   - **A crash** before step 4's write leaves the record as it was, and the next qualifying
     event settles it. A crash after it leaves no pending notice (a duplicate later) or a
     settled one.

   **Residual, stated.** A cancelled turn's notice can still be committed by the next turn if
   all three of these happen:
   (a) the cancelled turn fires no Stop, or its Stop hook cannot take the lock;
   (b) the next turn's `invocationNum` 0 hook makes no write at all, because its lock wait
   passes 2 s or it is killed before its first write;
   (c) `agy` dropped the cancelled call's `systemMessage`, so the model never saw it.
   Then that turn's `invocationNum` 1 commits it. For Esc, Test 16 settled (a) and (c): no Stop
   fires, so (a) happens, but the cancelled call's `systemMessage` is kept, so (c) does not, and
   the residual cannot complete. No hook field identifies the turn (item 4 of "Not verified
   yet", which keeps Ctrl-C and a failed call open). (b) needs another writer to hold the lock for 2 s. The waker
   never holds it across an HTTP call, a lock-table or port lookup, or an inbox read (see "When the waker
   rings"), so only a stopped or stuck hook does. The loss is the announcement only: the mail stays in the inbox,
   and `recv_messages` returns it.

   What this cannot cover is `agy` itself: whether `injectSteps` reaches the current call
   (item 1), and how `agy` numbers a retried call (item 4).
2. **Undelivered mail never sits under `wake: on` past the ring limit while the recorded
   conversation is idle.** Paths:
   - **Every waker step is bounded, and a step that times out is a failed read** (so `blind`,
     with the read named; at launch, `off`). The bounds:
     - **HTTP** (`GetConversation`, the ring, the probe's calls): 3 s each, at most 2 per cycle.
     - **Subprocesses** (macOS `lsof` for `ports` and `lock_table`, and any other the waker
       runs): 3 s each, at most 1 per cycle after launch. On timeout the child is killed
       (`SIGKILL`) and reaped. `lsof` runs with `-b` for `ports`, so it avoids the kernel
       calls that can block on an unresponsive mount. For a named lock file it runs without
       `-b`, which on macOS cannot stat a named file at all (Test 21), and the timeout alone
       bounds it.
     - **The record lock** (`agy/<pid>.lock`): a 1 s wait. A miss skips the cycle; 3 misses in a
       row make wake `blind`, "record lock held". That covers a hook stopped with the lock held,
       as with Ctrl-Z on `agy`.
     - **In-process reads and writes** (`/proc` files, the `sysctl` call, the inbox, the record,
       the token file, the registry row): local files and kernel calls with no timeout of their
       own. They share a 2 s budget per cycle, enforced by the watchdog below.
     - **Per cycle, in total: 12 s** (1 s lock, 2 × 3 s HTTP, 3 s subprocess, 2 s in-process).
       The 2 s in-process budget has no timer of its own: only the watchdog below enforces it,
       and that trips at 15 s. So a cycle can run to about 15 s, then the 2 s sleep, and a cycle
       starts at least every 17 s or so.
     - **The watchdog.** A thread in the waker checks every second how long the current cycle
       has run. Past 15 s, which only a hung in-process read can cause, it ends the waker
       process at once (`os._exit`), with no I/O first, since the I/O may be what hangs. Readers
       then overlay `waker_dead`, which is not live, and the note says "restart with `spanreed
       agy`". So no hang can leave wake `on` for more than about 15 s, except one the kernel
       will not interrupt: `os._exit` cannot end a process while one of its threads is in
       uninterruptible sleep, such as an inbox read on a dead NFS home. The waker's pid then
       stays alive, and the overlay goes on reading the row as it was. This residual is
       shared with the whole pid-based liveness model ("Liveness / staleness" in protocol.md),
       so it is stated, not fixed (item 6 of "Not verified yet").
     A dead waker reads `waker_dead`. **The launch is not under the watchdog**: the port
     search alone may take 15 s, plus the probe's calls at 3 s each. A launch that hangs
     leaves wake `starting`, which is not live.
   - **Status readable and idle:** it rings unless the backoff forbids, and every ring counts.
     The count goes back to 0 only when a hook commits, or when nothing at all is past the marker
     and nothing is pending, so mail that is still undelivered cannot reset it. After 3 rings
     (15 s, 60 s, 240 s apart), wake is `off`.
   - **Status unreadable** (an error, a timeout or an unknown value): wake is `blind`, which is
     not `on`, so senders are told the session cannot be promised a wake (G17).
   - **Any other read that cannot answer** (the lock table after launch, `agy`'s liveness, the
     inbox): wake is `blind` for that cycle, with the read named, and the waker does not ring.
     A lock table that keeps failing after the launch self-test passed, such as an `lsof` that
     times out on every call, therefore reads `blind` for as long as it fails, never `on`.
   - **The conversation check holds the ring** only under `held` (the lock not held, or the
     wrong number of locks), which is not live.
   - **A broken hook** never commits, so its rings run out.
   - **A re-announcement adds no ring and no loop** (G19). The waker's ring rule counts only
     lines past `announced_through`, and announced mail is not past it, read or not. The hooks
     re-announce a message at most once: `reannounce_checked` is set in the same write that
     records the reminder, every later reminder lists only lines past it, and a reminder never
     recorded is retried only at the next turn's first call, which something other than the
     reminder must start.
   - The other states in which mail waits are not `on` either: `starting`, `no_conversation`,
     `held`, `blind`, `stalled`, `off` and `waker_dead`. A wake value a reader does not know
     counts as not live (protocol.md).

   **One exception, bounded:** while `runState` reads `RUNNING` (a long turn, or a permission
   prompt, measured in Test 17), mail waits under `on` until that turn's next model call.
   Nothing can deliver it sooner. After 10 minutes of `RUNNING` with that mail waiting, wake is
   `stalled`, which is not live (G18; "How wake is chosen").
3. **The shim never skips an event that the Python hook would deliver on.**
   - **The Python hook skips only** when `notice_pending` is `null`, `inbox_size_seen` is not
     `null`, `reannounce_checked` equals `announced_through` (no G19 check is due), and the
     inbox file's size and inode equal it. `inbox_size_seen` is the byte offset
     just past the last complete line that the hook **read**, taken from that read itself and
     never from a later `stat`, together with the file's inode. It is written only in the record
     write that brings the marker, pending or committed, to that offset. Inboxes are
     append-only, so an equal size and inode mean no line was appended after the hook's read.
   - **`.fast`**, while `notice_pending` is `null`, holds that same size and inode, an older
     value, or nothing. It is emptied before any record write that sets a pending notice or
     sets `inbox_size_seen` to `null`. It is written only after a record write that leaves
     `notice_pending` `null`, `inbox_size_seen` set and no G19 check due. A check falls due
     only in a write that commits a notice, which `.fast` was already emptied for when that
     notice was recorded pending, so the shim never skips while a reminder may be owed.
     - **An older value** is left when a crash falls between a record write that raised
       `inbox_size_seen` and the `.fast` write. It is smaller than the file, which cannot shrink
       back to it, so it never matches. A recreated file has a new inode.
     - **Nothing** (empty) never matches.
     - **A failed or interrupted `.fast` write** leaves it empty or old, which is safe.

     So the shim skips only when the Python hook would.
   - **One difference in effect, not in output.** The Python hook would also adopt a newly
     shown conversation on an event that has nothing to deliver (`/clear` or `/resume` with no
     new mail). The shim prints the same `{}` but adopts nothing, so the session stays `held`
     until SessionStart, Stop or a Python-path event adopts it. Mail is not lost: it waits under
     `held`, which is not `on`.

#### Committing a notice (G15)

A notice the hook writes is not yet delivered. The model call it was injected into may never
run: the person may cancel the turn, or the call may fail (quota, a 429, the network, a server
error). So the hooks keep two values:

- **`announced_through`**, the committed marker;
- **`notice_pending`**, the last line of the notice just injected (`through`), plus that call's
  `invocationNum` and `conversation_id`.

**The PreInvocation hook, in order:**

1. Set a deadline of 3 s from the **process's** start time (`hook_start` in "Linux and macOS";
   the shim `exec`s Python, so this is when the shim started). The `hooks.json` timeout is 5 s.
   Also arm a **hard limit** at 4.5 s from the process's start (`setitimer`). When it fires, the
   hook exits at once with `os._exit`, never by raising, so no `finally` block or context
   manager can run a rename or other I/O after the limit: it writes `{}` first, with one
   `os.write`, only if it has printed nothing yet. Every later step
   is bounded by it, including the in-process reads and writes, which have no timeout of their
   own. A record write it interrupts is never renamed into place, so the record stays as it
   was.
2. Take `agy/<pid>.lock`, waiting at most 2 s or until the deadline, whichever is sooner. If it
   cannot, print `{}` and stop.
3. Apply the conversation rule (below). On macOS its `lsof` runs with a timeout of
   whatever is left of the deadline; on timeout the child is killed and the read has failed, so
   the event is ignored. If the event is ignored, first apply the
   **rollback-only path**: if the event's `conversationId` equals `notice_pending`'s and the
   event is a PreInvocation with `invocationNum` 0 or a Stop with any reason but
   `NO_TOOL_CALL`, roll the notice back and write the record. A rollback is always safe (at
   worst a duplicate). Then print `{}` and stop.
4. Settle any pending notice (the table below). If that changed anything (a commit, a rollback,
   or an adopted conversation), **write the record now**, whatever the deadline says. A
   settlement is never left only in memory.
5. Read the lines past the committed marker, noting the byte offset just past the last complete
   line read. If there are none, write the record (with that offset and the inode as
   `inbox_size_seen`), then `.fast`, then print `{}`.
6. If the deadline has passed, print `{}` and record nothing. The mail stays undelivered.
7. **Print and flush the notice.**
8. If the deadline has passed, stop without recording: a duplicate later. Otherwise empty
   `.fast`, then write the record with `notice_pending` and `inbox_size_seen`, which is the byte
   offset the read in step 5 ended at.

A crash or kill between steps 7 and 8 leaves the notice unrecorded, so it is announced again:
a duplicate, never a loss. The output is complete before the record claims it, and the deadline
check in step 8 stops a late hook from recording. A step 8 that starts in time but runs past
the hard limit is killed before its rename, so it records nothing: a duplicate. Since the hook
always ends by 4.5 s, its output is never cut off by `agy`'s 5 s timeout. What is left is a
write the kernel does not let a signal interrupt, such as one blocked in the disk driver (item
6 of "Not verified yet").

**SessionStart and Stop** follow the same rules: the 3 s deadline, the 4.5 s hard limit, the
lock wait bounded by both, and `lsof` with the deadline's remainder. Their writes
(the conversation, a settlement) are made before the deadline is checked, as in step 4.

**The shim's bound.** The shim runs one `stat` on a local file and one `read` of `.fast`, with no
timeout of its own. If either hangs, `agy`'s 5 s hook timeout ends it, and `agy` fails open:
the event gets no notice, which is a delay, not a false delivery.

**Settling**, for events from the recorded conversation:

| Event | Meaning | Pending notice |
|---|---|---|
| PreInvocation with `invocationNum` higher than the pending one's | the call ran and the turn went on | **committed**: `announced_through` = `through` |
| Stop with `terminationReason` `NO_TOOL_CALL` | the call ran and was the turn's last | **committed** |
| Stop with any other reason (`USER_CANCELED`, `ERROR`, ...) | the call may not have run | **rolled back**: the lines are undelivered again |
| PreInvocation with `invocationNum` 0 | a new turn, so the last turn's Stop was missed. This is the turn boundary that ties a notice to its turn | rolled back and written at step 4, then re-announced in this call |
| PreInvocation with any other `invocationNum` (equal, or lower and not 0) | numbering this design does not expect | rolled back, then re-announced in this call |

**The conversation rule.** Hooks fire for conversations the screen does not show, in the same
process: Test 15 saw PreInvocation and Stop for a cleared conversation. Subagents may do the
same (not measured). So every hook compares the event's `conversationId` with the recorded
one:

- **Same, and `agy` holds its presence lock:** handled as above.
- **Same, but the lock is not held:** ignored. This is a conversation that was cleared or
  switched away from, still running a turn out of sight (Test 15). Such a turn can come from a
  ring that raced a `/clear`, because the waker's lock check and its POST are not atomic.
  Ignoring it keeps the notice out of that turn and keeps its events from committing. The ring
  itself still reaches that hidden turn, with the doorbell's senders and ids but no body. That
  hidden model may act on it, for example by calling `recv_messages`, until its turn ends. The
  window is the time between one lock-table read and one POST.
- **Nothing recorded yet** (`conversation_id` is `null`, on a fresh launch): adopted if `agy`
  holds the event's conversation lock, otherwise ignored. The lock is already held when the
  first SessionStart and PreInvocation fire, on a fresh launch and after `/clear` (measured,
  Test 16). Were it not, the first turn would get no notice: the mail would wait under
  `no_conversation` and the next event would adopt.
- **Different, and `agy` holds that conversation's presence lock but not the recorded one's:**
  this is the conversation the screen now shows, after `/clear` or `/resume`. Measured for
  `/clear` and for `--conversation` at launch: the open conversation's lock is held, and `/clear`
  releases the old one. `/resume` inside the TUI is item 9 of "Not verified yet". The hook rolls back
  any pending notice, records the new conversation, and then handles the event as "same".
- **The record says `lock_table: unavailable`:** the fallback in "Linux and macOS". A lock read
  that fails in this hook alone, with the record saying `available`, is "anything else" below.
- **Anything else** (the lock is not held, or both are held):
  ignored. The event neither injects, nor commits, nor re-records, and its hook prints `{}`.
  The one thing it may do is step 3's rollback-only path, for an event from the pending
  notice's own conversation that would roll it back anyway.

The waker rings only the recorded conversation, after the presence-lock check described under
"Which conversation".

A rolled-back notice may still reach the model. A call cancelled with Esc keeps its injected
`systemMessage` in the trajectory (measured, Test 16; the hooks document says a `systemMessage`
"persists in the conversation trajectory across turns"), so the re-announcement is a
duplicate. That is accepted: shown twice beats lost. Stop's `terminationReason` values are
documented. Esc during a model call fires no Stop (measured). Whether Ctrl-C does, and whether a
failed call ends in Stop with `ERROR`, was not measured.
A missed Stop is caught by the next turn's `invocationNum` 0, whose rollback step 4 writes at
once, except in the residual stated under invariant 1. Mail is never lost, only delayed
until that turn: the waker treats pending lines as undelivered, so an idle conversation with a
stuck pending notice is rung, and the turn that ring starts settles it.

**Every state is in the record, and each field has one owner.** The hooks (PreInvocation and
Stop) own `announced_through`, `notice_pending`, `inbox_size_seen`, `reannounce_checked` and
`.fast`. The session's MCP server owns `agy/<pid>.read` (G19), which the hooks only read. The waker owns
`last_ring_at` and `rings_undelivered`, with one exception: `rings_undelivered` goes back to 0
when a hook commits, and also, by whichever writer sees it, whenever nothing is past the marker
and nothing is pending. Every change is a read-modify-write of the whole record under `agy/<pid>.lock`, so a
waker's increment never overwrites a hook's reset. The launcher sets the first values: the
marker is the inbox's last line, read before it writes the row, so mail from before the launch
is not replayed (the same as a Claude session's `tail -n 0`), and mail that lands between the
row write and the waker's first read is not missed. `null` means the inbox was empty at launch,
so every line is new. If the marker's `msg_id` is no longer in the inbox (the file was
rewritten), every line is treated as new and the note says so.

**Re-announcing unread mail (G19, owner decision [#171](https://github.com/Monkopedia/spanreed/issues/171)).**
A committed notice means the model saw the mail's ids, not that it fetched the mail. Live runs
saw Gemini 3.6 Flash pass over a mid-turn notice and end the turn (findings.md, Tests 20 and
21). So the hooks check, once per committed marker, whether the agent has read it:

- **What "read" means.** In an `agy` session, the session's own MCP server writes
  `agy/<pid>.read` whenever `recv_messages` returns messages for the session's own agent: the
  last `msg_id` returned. It is the only writer, the hooks only read it, and it never touches the
  record. A failed write costs at most one extra reminder.
- **When.** While `announced_through` differs from `reannounce_checked`, the check is due. Any
  PreInvocation with nothing new to announce marks it done if the read marker is at or past
  `announced_through` (usually by the call right after the notice, since the model fetches in
  between). If it is still behind at the **first call of the next turn** (`invocationNum` 0), that
  call's notice is a reminder, and its record write (step 8) marks the check done. The reminder
  is otherwise an ordinary notice: pending, then committed or rolled back.
- **What a reminder lists.** Only lines past a **floor**: the later of the read marker and
  `reannounce_checked`, the marker already checked. The launcher sets `reannounce_checked` to the
  launch point (the inbox's last line, or `""` for an empty inbox), so nothing from before the
  launch is ever listed. The floor is also its `since_msg_id`. A read marker that is missing,
  corrupt, or not a line of this inbox (from another inbox, or a reused pid's) is ignored. A
  `reannounce_checked` that is not in the inbox (rewritten), or is `null` (a record from before
  this rule, whose launch point is unknown), cannot place the floor, so that check is marked done
  with no reminder, and the marker it finds becomes the floor for later checks. The reminder's
  first line says which lines are re-announced (through `announced_through`) and that any after it
  are new.
- **Once per message.** The check is done in step 8's write, so a later turn never shows it again,
  whether the reminder is committed, rolled back or read; and the next check's floor is at least
  this `announced_through`, so no message at or before it is re-announced again. A line first
  announced inside a reminder (past `announced_through`) may be re-announced once, later. Only a
  reminder that was never recorded (a late hook, step 6 or 8) is tried again at the next turn. A
  property test runs random sequences of mail, calls, commits and rollbacks, reads, `/clear`, late
  hooks and a corrupt `.read`, and checks that no message is re-announced twice and no pre-launch
  message ever.
- **Never a ring.** The waker rings only for lines past `announced_through`. Announced but
  unread mail is not past it, so the reminder waits for the next turn the person or other mail
  starts.
- **The cost.** While the check is due, `.fast` is not written, so each remaining call of that
  turn runs the Python hook (about 0.1 s, G16) instead of the shim. It ends at the next turn's
  first call at the latest.

**When the waker rings.** Every 2 s it reads `runState` (see "Status") and the inbox. It rings
when all of these hold: there are lines past `announced_through` (pending lines included), the
conversation is idle, wake is `on` or `on_untested`, the conversation check passes, and the
backoff below allows. "Idle" means `runState` is `RUN_STATE_IDLE`. **Every HTTP call the waker
makes has a 3 s timeout.**

**If the status read fails, times out or returns a value the waker does not know (G17),** it
cannot tell idle from running. Wake becomes `blind` until a read succeeds, and the note says
why. While `blind` for this cause, and only this one, the waker rings **without** the idle check,
under the same backoff: the delay after each ring steps through 15 s, 60 s and 240 s by the rings
sent while `blind`, and stays at 240 s. A live ring just before counts as the first, so the
first `blind` ring still waits 15 s after it, and a hook's commit starts the backoff over, as it
does the count. A failed `blind` ring is counted in the next cycle's record write, so a cycle
still takes the record lock once. A ring
into a running turn is harmless (measured: it is read within the turn). Only a ring that
**fails** (a non-200 or a timeout) counts toward the limit of 3. A 200 does not count, because
without a status the waker cannot tell a dropped ring from a turn that is simply long. Counting
it would turn wake `off`, until a restart, during any single tool call longer than about 315 s.
`blind` is not `on`, so `delivery_verdict` reports the session as not live and senders are told
why.

**`stalled` (G18).** If `runState` has read `RUNNING` for 10 minutes, counted from the later of
the start of that run of `RUNNING` reads and the arrival of the oldest line past the committed
marker (pending lines count), wake is `stalled`. The note says "turn running for N min with mail
waiting". This covers a permission prompt the person walked away from, and a stuck
`RUN_STATE_CANCELLING`. `stalled` is not live, and the waker does not ring.

**How wake is chosen.** The live value is fixed for the process's life: `on` when the version is
tested and every launch check passed, `on_untested` when it is untested and every check passed
(`version_tested` and `probe` in the record). Every return to a live state is that value, so an
untested version never reads as tested. Each cycle, wake is the first of these that applies:

1. **`off`**, once set. **`off` is terminal for the process**: nothing replaces it, not `held`,
   `blind` or `stalled`. Only a restart with `spanreed agy` clears it (G14).
2. `starting`, until the launch probe has finished.
3. `no_conversation`, while no conversation is recorded.
4. `held`, while the lock table shows the recorded conversation's presence lock not held by
   `agy`, or shows more or fewer presence locks than the one expected (item 12 of "Not
   verified yet").
5. `blind`, while any read of this cycle cannot answer: the status ("status unreadable"),
   `agy`'s liveness ("liveness unreadable"), the lock table ("presence lock unreadable"), or
   the inbox ("inbox unreadable"); or after 3 cycles in a row without the record lock ("record
   lock held"). This includes a launch probe in which only `GetConversation` failed: wake goes from
   `starting` to `blind`, not to the live value.
6. `stalled`, under the rule above. With the status unreadable, step 5 applies instead, so a
   `stalled` session whose status read starts failing reads `blind`. Both are not live. The
   `RUNNING` clock restarts at the next successful read.
7. Otherwise, the live value. **The live value needs every read of the cycle to have
   answered.** No check that fails is allowed to hold back a ring while wake stays live; the
   one tolerance is a record-lock miss: 2 skipped cycles, then step 5 applies in the third.
   Worst case, with every bound in invariant 2 used, that is 2 × 17 s, about 34 s.

The record's `status` field is not written while wake is `blind`. **Only a `blind` caused by the
status alone rings** (without the idle check, below). For every other cause, the waker does not
ring: an unreadable lock table could mean a cleared conversation, and an unreadable inbox or
liveness leaves nothing safe to ring for. Mail waits for the hook at the next turn.

**The record lock and the waker.** The waker takes `agy/<pid>.lock` only for a read-modify-write
of the record, waiting at most 1 s. It never holds it across an HTTP call, a lock-table or port lookup, or an
inbox read. In a cycle where it cannot take the lock, it neither rings nor counts a ring. After 3
such cycles it sets wake to `blind` with the note "record lock held". It writes that to the
registry row only, since it cannot write the record. The record is brought up to date at the next
cycle that takes the lock.

**The ring.** It sends:

```
POST http://127.0.0.1:<port>/exa.language_server_pb.LanguageServerService/SendAgentMessage
x-codeium-csrf-token: <token>
{"recipient": "<conversation id>", "content": "<doorbell>",
 "senderId": "spanreed", "displayTitle": "spanreed: mail for <agent id>"}
```

The doorbell has the same text as the notice, so a person watching the TUI sees who wrote.

**It does not ring while a turn runs (G3).** Mail that arrives mid-turn is delivered by the
hook at that turn's next model call. If the turn has no further model call, `runState` goes
idle with the mail still undelivered, and the waker rings then. A stale `runState` (it is read
every 2 s) can still send a ring into a running turn, which is harmless as above.
`queuedMessages` is the person's setting, and spanreed does not touch it. **While a permission
prompt waits**, `runState` reads `RUNNING` (measured for an MCP tool's permission prompt, Test
17; `ask_question` not measured). Then wake stays
`on` and the mail is held. It is delivered at the turn's next model call, once the person
answers. That delay is usually short, since the person is usually at the screen. When they
are not, after 10 minutes wake is `stalled` (G18).

**Retries, and when it gives up.** A ring that does not lead to delivery looks the same whatever
went wrong: a non-200, a timeout, a 200 that started no turn, or a turn whose hook did not run. The
conversation is still idle and the mail still undelivered. So the waker rings again after 15 s,
then 60 s, then 240 s. The count and the backoff go back to the start when a hook commits, or
when nothing is past the marker and nothing is pending. That covers a ring sent on a stale
IDLE just before a Stop commits: its turn finds nothing to deliver, and the count does not
linger at 1 (invariant 2). **After 3 rings in a row
without delivery**, whatever each answered, `wake` becomes `off`. The note gives what the last
ring got: its HTTP status and body, or "accepted (200) but no turn delivered the mail". It stays
`off` until `spanreed agy` is run again (G14), and the note says so. `spanreed list` and
`--doctor --pid` show both counters.

**Duplicates the design accepts:**
- A doorbell and the hook's notice in the same turn. That costs a few lines of context.
- **A notice for mail the agent has already read.** The hook knows only what it announced, not
  what `recv_messages` or `wait_for_reply` returned. When a reply lands after a call's
  PreInvocation and the agent reads it with its own tool call, the next model call's hook still
  announces it. That is the normal path for every reply an `agy` agent waits on with
  `wait_for_reply`, so **expect one extra notice per awaited reply**. The notice's "skip any id
  already read" covers it. Making `recv_messages` a second writer of the marker would remove the
  duplicate. It is left out, because a single writer is what keeps this design simple (G7).
- A re-announcement after a rollback (above).

**When the hook breaks, it fails safe.** It waits at most 2 s for `agy/<pid>.lock` and keeps to a
3 s deadline; past either, it writes `{}` and records nothing. `hooks.json` gives it a timeout of
5 s. `agy`'s default is 30 s, and a hook that times out, exits non-zero or writes bad JSON "fails
open": it is logged and ignored (documented). Whether output written after a timeout is dropped
was not measured. Because a pending notice is recorded only after its output is printed and
flushed (step 7 before step 8), a hook that dies or is cut off before step 8 has recorded
nothing, and one that dies after it has already handed over complete output. So in every such
case nothing undelivered is committed: the mail is still undelivered, the waker rings, and at
worst the agent sees the notice twice.
A hook that is broken for good therefore costs 3 rings, the turns they start, and then `off`,
with the mail shown nowhere until `recv_messages` is called. That is bad, but it is not silent:
the bus says `off`. A full disk is the same: the record's rename fails, and the marker stays.

**Why this shape.** An earlier revision confirmed each ring by inferring model calls from hook
timestamps. Three review rounds each found a new way for it to strand mail (see the PR). Here,
mail counts as delivered only when the hook has put the notice into a model call **and** has
seen that call run.

What this costs, honestly:
- **A hook process before every model call.** It is a Python process. `spanreed --help` takes
  about 105 ms on kaladin (5 runs, measured by #147's reviewer), and Test 15 measured 8
  PreInvocations in one turn. That is about **0.8 s of serial delay per turn**, on the path of
  every model call (hooks are synchronous, documented). The Python hook exits early only under
  invariant 3's condition. `inbox_size_seen` starts as `null`, so the first call always reads
  the inbox. **The shim (G16):** the PreInvocation command is a POSIX `sh` script that compares
  the inbox's size and inode with `agy/<pid>.fast`. On a match with a non-empty `.fast` it prints `{}` and
  exits without starting Python. Otherwise it `exec`s the Python hook, which keeps the hook's
  parent `agy`. `.fast` follows invariant 3's write order exactly, so the shim never skips an
  event that the Python hook would deliver on. **If the inbox does not exist**, `stat` fails and
  the shim `exec`s Python. Python finds no lines, writes `inbox_size_seen` as `null`, and leaves
  `.fast` empty, so every call runs Python until the inbox exists. Measured (Test 16): about
  2 ms per call when the shim skips, against about 120 ms for a Python hook start.
- **It rests on `injectSteps` reaching the current call**, at every `invocationNum`. Measured
  (Test 16): a `systemMessage` injected at `invocationNum` 0 and at 1 each reached that same
  call, and SessionStart's reached the first call. If `agy` rejects the output, it fails open,
  and the next event's settling rule cannot tell, so a rejected notice followed by a further call
  would be committed undelivered. A rejection is what an `agy` update that changes the output
  schema would cause (as `metadata.user_markdown` shows, Test 16).
- **A notice names at most 20 messages** one by one and counts the rest, so a long backlog does
  not make every model call's input long. `recv_messages` returns them all.

Why a doorbell:

- **The trust model already says so.** A wake signal is a poke, and a body is untrusted data
  fetched through `recv_messages` (see "Trust model"). The doorbell keeps that split.
- **It keeps bus mail out of an undocumented channel.** `agy` writes each `SendAgentMessage`
  content to `~/.gemini/antigravity-cli/brain/<conversation>/.system_generated/messages/<id>.json` (measured). That would be
  a second copy of every message, outside the state root and under `agy`'s retention, in
  directories created with mode `0755` (seen).
- **It costs one extra tool call per wake.** That is the price.

`senderId` is set to a fixed `spanreed`. `agy` tries to load the `senderId` as a conversation
(measured: errors logged, nothing else), so it may be what `agy`'s own reply path aims at. No
conversation has that id.

### Status

The waker reads `ConversationService/GetConversation` for the recorded conversation every 2 s,
with the header `x-antigravity-csrf-token`, which the shipped skill names and which accepted our
token (measured).
It maps `RUN_STATE_RUNNING` and `RUN_STATE_CANCELLING` to `working`, and `RUN_STATE_IDLE` to
`idle`. Any other value, an error or a timeout is logged and never guessed at, and it puts wake
in `blind` (see "Delivery"). It writes the status only when it
changes. This is the Codex precedent: the status is observed, and an observed change overwrites a
status the agent set itself. A `needs_input` or `blocked` that the agent sets with `set_status`
stands until the next observed change.

Measured (Test 17): while an MCP tool's permission prompt waits for the person, `runState`
reads `RUNNING`, so the row says `working` while the session in fact waits for a human, which is
the very case status exists to show. Delivery copes, as "Delivery" says, but the status does
not. An `ask_question` pick-list was not measured (item 3 of "Not verified yet
(Antigravity)").

### Version policy: check and warn, no pinning

`agy` updates itself. Each launch spawns a background update process (measured, in `agy`'s log).
No documented switch to turn that off was found, so the version can change between two launches.
**Spanreed does not pin `agy`** (owner, 2026-12-10, on #140). Anyone who wants a frozen version
can arrange that themselves, and these checks still apply to whatever binary runs. On **every**
launch:

1. **Version check.** `agy --version` prints the bare version (`1.5.28`). The launcher compares it
   with `AGY_TESTED_VERSIONS`, a list in spanreed's source that started as `{"1.5.28"}` and holds
   `{"1.5.28", "1.5.29"}` since 1.5.29 passed the live suite (findings.md, Test 23). If the
   version is not on the list, a loud warning goes to stderr before the `exec`. It names the
   version, the tested list and what is at risk (the live wake, the status), and the launch
   continues.
2. **Behavioural probe**, run by the waker once it has the port. **This differs from #140's
   sketch** (G10). The sketch sends `SendAgentMessage` to a conversation that does not exist and
   expects an error. But that call returns HTTP 200 `{}`, exactly like a success, and it creates
   `brain/<that id>/.system_generated/messages/` on disk (measured). So the probe uses calls that
   fail validation instead, and those write nothing (measured):

   | Call | Expected | Proves |
   |---|---|---|
   | Heartbeat, our token | 200, a JSON object with `lastExtensionHeartbeat` | the port, and that the server took our token |
   | Heartbeat, no token | 401, `code` `unauthenticated` | the server enforces a token, so the 200 above was ours |
   | `SendAgentMessage` `{}` | 400, `code` `invalid_argument`, message containing `content is required` | the method exists and validates (an unknown method is a bare 404) |
   | `SendAgentMessage` `{"<field>": 0}` for `recipient`, `content`, `senderId`, `displayTitle` | 400, message naming `string field <field>` | each field still exists under that name. Unknown fields are **dropped silently** (measured), so a renamed field would otherwise send an empty or misaddressed message with no error |
   | `GetConversation` with a random UUID | 404, `code` `not_found` | the status read |

   Each check matches the HTTP status, the Connect `code` and the field name, never the whole
   message, which carries a per-request error ID.

   **What the probe cannot prove** is that a real ring wakes the screen. Only a real delivery
   shows that. The delivery loop above reports a ring that is accepted and starts nothing.
3. **The results map to states on the bus:**
   - tested version, probe passes: `on`;
   - untested version, probe passes: `on_untested`, with the warning in the note;
   - any check fails: `off`, with the failed check named. Mail is not rung, and the agent sees it
     at its next turn, through the notice. If only the `GetConversation` check fails, wake is
     `blind` (see "Delivery"), and the note says so.

   Spanreed never fails silently and never guesses.

### `spanreed agy --doctor`

`--doctor` runs the same checks on demand. It does not need a session.

- The version check.
- **The plugin**: `agy plugin list --json` shows spanreed's plugin installed and enabled, and at
  the package's version. The two are installed separately and share the hook names and the
  `.fast` format, so a plugin that is older or newer, or whose version is missing or cannot be
  compared, prints WARN with both versions and the command that updates it (#181).
- **A throwaway server.** It starts `agy` under a pseudo-terminal in the current directory, with a
  fresh token and no prompt, finds the port, runs the probe, reads the log line as a cross-check
  on the port, and kills it. **This makes no model call.** The server is up before any prompt,
  and no conversation exists until one is sent (both measured). Each `agy` launch also runs its
  updater, and the doctor's output says so.
- **The platform checks**, each by its name in "Linux and macOS", with pass or fail and the
  command's output on a failure. None needs a model call:
  - `ports`: the lookup on the throwaway server finds two loopback ports, and exactly one
    answers Heartbeat.
  - `lock_table`: a child process takes a `flock` on a temporary file; the reader must report it
    held by that child's pid, and no longer held after the child releases it.
  - `liveness`: a child is started and read (alive, start time); it exits unreaped, and the
    reader must call it a zombie; then it is reaped.
  - `hook_start`: the doctor reads its own start time and compares it with its clock.
  - `stat`: the shim's `stat` form on a temporary file must print the size and inode Python
    sees.
- **`--doctor --pid P`** probes a running launched session through its record instead, and also
  runs `lock_table` against that session's real presence lock.

On a Mac, this is the validation path for G13: its output names the macOS form to fix.

Each check prints pass or fail and what that means. An untested `agy` version, or a
plugin version that does not match the package's, prints WARN and does not fail the doctor, since
the version policy is to check and warn, never refuse. A full wake test needs two model turns, one to
create a conversation and one rung, so it is not part of v1's doctor (G11). CI cannot run any of
this, because `agy` is not on the build host. A Codex worker has the same limit.

### When things break: what the bus shows

Every state is on the registry row as `agy: {"wake": ..., "note": ...}`, which the waker writes
when the state changes. One state no waker can write is its own death. So `StateStore.list_agents`
overlays it on read, the way it overlays a sleeper's state: when the record's waker pid is dead,
recycled or a zombie while `agy` lives, the row reads `wake: waker_dead`, whatever is on disk.

**Peers see the same.** The `conjoin` bridge builds the registry snapshot it pushes from
`list_agents(include_stale=True)` (`bridge.py`), so the overlaid value is what a peer mirrors.
A peer learns of a dead waker at the next sync, and never sees `on` for a session nobody can
wake.

**Senders are told, by every path.** The rule lives in `StateStore.delivery_verdict`, which both
the CLI `send` and the MCP `send_message` use. For an `agy` row it returns live only when `wake`
is `on` or `on_untested`. Otherwise it returns not live, with the note: the message is written
and will be shown at the session's next turn, not woken. So `send` exits 3, and `send_message`
returns `delivered_to_live_session: false` with that text in `delivery`. For a mirrored
`<id>@<host>` row, the bridge's state is checked first, as today. When the link is attached, the
mirrored row's `agy.wake` decides in the same way, as of the last sync, and the text says how old
that sync is.

**An older peer ignores the `agy` field.** Its `Agent` model does not forbid unknown fields, so it
mirrors the row as an ordinary live session and tells its senders "live" even when the wake is
off. The mail still reaches the inbox and the hook's notice, but that peer's senders are not
told the session cannot be woken until the peer updates.

| Situation | `wake` | What happens to mail |
|---|---|---|
| launched, server not found yet | `starting` | waits; rung once the probe passes |
| no conversation yet (before the first prompt) | `no_conversation` | waits; shown by the notice at the first turn |
| tested version, probe passed | `on` | rung |
| untested version, probe passed | `on_untested` | rung; the note names the version |
| port not found, token refused, or a probe check failed at launch | `off` until a restart with `spanreed agy`: the binary does not change within a process | the note names the cause; shown at the next turn |
| the recorded conversation is no longer open (`/clear`, `/resume`), or the lock table shows more or fewer presence locks than expected | `held` | waits until a hook records the new one, then rung |
| the lock-table read fails after the launch self-test passed | `blind`, "presence lock unreadable", each cycle it fails | not rung; delivered by the hook at the next turn where its own read works; senders told not live |
| the waker cannot read the inbox | `blind`, "inbox unreadable" | not rung; senders told not live |
| a ring, whatever it answered, is followed by no delivery while the conversation stays idle | the state stays; the waker rings again after 15 s, 60 s, 240 s | still past the marker; delivered by the hook at the next model call |
| 3 rings in a row with no delivery | `off`; the note gives the last ring's answer | delivered by the hook at the next model call, however that turn starts. `off` lasts until a restart with `spanreed agy` (G14) |
| the status read fails, times out or returns an unknown value (G17) | `blind`; the note says why | rung without the idle check; only failed rings count; senders told not live |
| the waker cannot take the record lock 3 cycles in a row | `blind`; the note says "record lock held" | not rung and no ring counted while the lock is missing; back when the lock is taken |
| `RUNNING` for 10 minutes with mail past the marker (G18) | `stalled`; the note gives the minutes | not rung; senders told not live; delivered at the turn's next model call |
| the waker died, `agy` still running | `waker_dead`, overlaid on read (above), and so on peers too | shown at the next turn; restart with `spanreed agy` |
| `agy` exited (a definite answer: no such pid, or a different start time) | the row is stale by pid; the waker deletes the record and token | as for any stopped session |
| `agy`'s liveness cannot be read | `blind`, "liveness unreadable"; nothing is deleted | as for `blind` |
| the row's session record is missing | `waker_dead`, "session record missing", overlaid on read | shown at the next turn, if a hook can still find its session; otherwise not announced, but still in the inbox |
| a launch platform check cannot answer, or the lock self-test fails (see "Linux and macOS") | `off`; the note names the check | shown at the next turn |

The waker logs every ring, probe result and state change to `agy/<pid>.log`, never the token.
It does not log a condition again on each cycle it lasts, because the log is kept and a session
can stay open for days. A failing status read is logged when it starts, when the kind of failure
changes, and when it recovers; the last two say how many reads had failed and how long ago the
first was. The kind is the HTTP status and Connect `code`, the unknown `runState`, or the
transport error, not the message, which carries a per-request error ID. The `blind` line is
repeated on the same terms. Each line written has the full text, and the row's note always has the
latest. With no recovery line, the read was still failing at the last cycle that made one. The
minutes in a `stalled` note go to the registry row only: the log has the line that started it, and
the line for the next state carries the last count.
Anything it did not expect is logged with its traceback, and the waker sets `off` and exits. `agy`
keeps running without the wake, and the bus says so.

### Security

- **Another user** cannot reach the server without the token. It listens on loopback only, and a
  call without the token, or with a wrong one, gets 401 (measured). The token's secrecy is the
  only thing that keeps another local user out. That is why it gets 128 bits, mode `0600`, no
  argv and no logging.
- **A process running as the same user** can read the token from the file or from
  the process's environment (`/proc/<agy pid>/environ`, or `ps eww` on macOS). The `0600` mode does not protect against it, and nothing could: the
  boundary is the uid, the same single-user boundary the bus rests on ("Trust model"). With the
  token and the port, such a process can do anything the server's API offers. It can start a turn
  in any of the user's conversations, including one that is not on screen, which then runs that
  conversation's tools under its permission mode with nobody watching. Under
  `--dangerously-skip-permissions` that is running commands. It can also create, read and delete
  conversations. A same-user process could already do all of this by running `agy` itself, reading
  `~/.gemini`, or attaching a debugger, so the token adds a convenient remote control but no
  capability the uid did not already have. It also lives only as long as the session.
- **The agent itself** already has a path to its own server. The commands it runs get the
  server's address and a token of `agy`'s own (measured). The shipped `conversations` skill
  tells it how to use them. Whether that token is accepted by `SendAgentMessage` was not
  checked by a call. The evidence points that way: the skill's own helper posts to
  `LanguageServerService/<method>` with that token (seen in the binary's strings by #147's
  reviewer). If so, the agent can already start turns in its own conversations without
  spanreed. This does not change the conclusion above: the boundary is the uid.
  Spanreed's token does not reach the agent.
- **Bus senders.** Any sender on the bus can start a turn by mailing the agent, exactly as with a
  Claude session's Monitor. The doorbell carries no body, so what the sender wrote reaches the
  model only as `recv_messages` data.

### Not verified yet (Antigravity)

In the order to test them. Items marked *measured* were settled by Test 16 (findings.md) and are
kept here, with the answer, so the list's numbering stays stable.

1. *Measured, answered yes for PreInvocation and SessionStart:* **`injectSteps` reaching the
   current model call**. A codeword injected at `invocationNum` 0 and 1 of one turn was quoted
   by that turn's final call, and SessionStart's by the first call. Still open: when a
   `SendAgentMessage` queued mid-turn is drained, before or after the hook.
2. *Measured, yes:* the MCP server inherits `SPANREED_AGY_SESSION`, and its parent is `agy`.
3. *Partly measured:* `runState` reads `RUNNING` while an MCP tool's permission prompt waits
   (Test 17). Still open: an `ask_question` pick-list (see "Status").
4. *Partly measured:* **Esc during a model call fires no Stop**, and that call's injected
   `systemMessage` **is kept** in the trajectory (the next turn's model quoted it). So the
   residual's (a) happens and its (c) did not: a cancelled notice is rolled back by the next
   turn's `invocationNum` 0 and announced again, a duplicate. No hook input field identifies the
   turn (the keys are `conversationId`, `rootConversationId`, `invocationNum`,
   `initialNumSteps`, `executionNum`, `continuationActive`, `cwd`, `modelName`,
   `lastUserInput`, `transcriptPath`, `artifactDirectoryPath`, `workspacePaths`,
   `hookEventName`, and Stop's `terminationReason`, `error`, `fullyIdle`). **Still open: a
   failed model call, a retried one, and Ctrl-C.** Does `agy` retry a failed call (a 429, say)
   as a new invocation with a higher `invocationNum`? If it does, that number would commit a
   notice whose call failed, unless the retry carries the same injected step. Does a quota
   error, a 429 or a server error end in Stop with `ERROR`? Does Stop fire on Ctrl-C, and with
   which `terminationReason`? The test: force a model error, or press Ctrl-C right after
   PreInvocation, then check whether Stop fired and whether the next call contains the
   notice.
5. *Partly measured:* on a fresh launch, and after `/clear`, the conversation's presence lock
   was already held (per `/proc/locks`) at its first SessionStart and PreInvocation. Still open:
   subagents. **Hooks for other conversations in the same process, and lock timing.** Do subagent calls
   fire the hooks, and with which `conversationId`? Does a subagent hold its own presence lock?
   On a fresh launch, is the new conversation's presence lock already held when its first
   SessionStart and PreInvocation run? The conversation rule ignores any event it cannot place,
   so the risks are a skipped notice on the first turn or for a subagent, not a false delivery.
   The test: a hook that logs the lock table for `agy`'s pid alongside its `conversationId`, run
   on a fresh launch and while a subagent works.
6. What `agy` does with hook output written after the hook's timeout, and whether the hard
   limit (4.5 s, `setitimer`) ends a hook blocked in a record write. Neither the hard limit nor
   the waker's watchdog can end a process blocked in a kernel call that does not take signals
   (uninterruptible sleep, as on a dead NFS home); that case is a known gap, shared with the
   pid-based liveness model, and is not tested. The design relies on the
   hook always ending before `agy`'s 5 s timeout. The test: a hook that sleeps past 5 s after
   printing, then a check of whether the notice reached the call; and a hook whose record write
   is made to block (a FIFO in place of the temporary file), checking that it exits at 4.5 s.
7. *Measured:* the shim's skip path takes about 2 ms; a Python hook start about 120 ms.
8. *Measured, yes:* a plugin installed with `agy plugin install <dir>` (copied to
   `~/.gemini/config/plugins/<name>/`, with the shim's execute bit kept) loads its hooks and MCP
   server. Its MCP tools appear as `spanreed-agy_spanreed/<tool>`, so the spanreed
   `send_message` does not collide with `agy`'s own.
9. `/resume` inside the TUI. Only `--conversation` at launch and `/clear` were measured.
10. Whether the server starts before an untrusted workspace's trust prompt is answered, which
   matters for the doctor's throwaway server.
11. Mid-turn delivery under `queuedMessages: send-immediately`.
12. The presence lock while subagents run (the waker holds the ring when it finds more than one
    lock, or none).
13. *Measured, yes:* `/proc/locks` shows `agy`'s `FLOCK` on the open conversation's presence
    lock, under `agy`'s pid.
14. A Google-account login (OAuth). Only an API key was used (G5).
15. **Every macOS form in "Linux and macOS" (G13).** The test is to run
    `spanreed agy --doctor`, then `spanreed agy --doctor --pid P` against a launched session,
    on the Mac. Each platform check prints pass or fail by name. **The first thing to look
    at is `lock_table`.** On Linux, `lsof -b` with a named file did not report a lock that was
    held, and found it without `-b` (measured by #158's reviewer). *Measured on a GitHub macOS
    runner (Test 21):* `-b` fails outright on a named file, and without it the lock field is
    blank for `agy`'s `flock`. The reader is now `F_GETLK` plus `lsof`'s openers (#171):
    `F_GETLK` saw `agy`'s lock as a write lock with pid -1 (Test 22). `ports`
    (`lsof -b ... -p`), `liveness`, `hook_start` and `stat` passed the doctor there. *Measured
    since (Test 23, runs 48789767259 and 48790971961):* the new `lock_table` reader passes the
    doctor, and the waker rings an idle session through it, on a macOS runner (#171). Still
    open: whether another user can read `agy`'s environment through `ps`, which the doctor
    does not cover, and a run on a Mac outside CI.
16. Any `agy` version but 1.5.28 and 1.5.29.

**Acceptance tests before merge.** The owner made G3 conditional on these. The implementation
does not merge until both pass against a real `agy`:

- **Mid-turn delivery:** mail sent while a turn runs (during a tool call) is announced by the
  hook at that turn's next model call, and the marker commits. **Passed** (Test 16).
- **After-last-call delivery:** mail sent after the turn's last model call is delivered by a
  ring once `runState` reads idle, and the turn that ring starts announces it. **Passed**
  (Test 17).

## Sleepers: agents that sleep and wake on mail

**Status: built, not yet released.** Stage 1: the record, `create`, `list` and
`retire`, and presence from the record at every liveness site. Stage 2: the
transcript read-check, waking on mail, the runner, and the Monitor's replay.
Stage 3: the turn hooks, idle detection, `request_sleep`, and ending Claude.
Measured end to end in findings Tests 12 and 13. Managing sleepers across
`conjoin` (#86) is built (stages 1 to 3) and not yet measured between real hosts;
see "Managing a peer's sleepers over `conjoin`".
Adopting a running agent as a sleeper is designed, not built; see "Adopting a running
agent".
The resume mechanics are measured in
[findings.md](findings.md#test-6-can-a-claude-session-in-tmux-be-exited-and-resumed-by-session-id-2026-11-13).
Anything not measured is listed under "Not verified yet" rather than stated as fact.

A **sleeper** is a Claude Code session spanreed manages inside tmux. You create it
with a name and a directory. When it goes idle, or asks to, its Claude process exits
and frees its memory. It stays on the bus, addressable by name, and **the next
message wakes it**: spanreed resumes the same conversation in tmux. It sleeps again
when it goes idle.

This is the case native cross-session messaging cannot cover: a session that isn't
running can't receive a native message. A sleeper's inbox is a file, so mail waits,
and arriving mail is what brings the agent back. (Related: #35, mail sent while a
session is down is never surfaced.)

### Decisions

**Confirmed by the owner** in the spanreed session on 2026-11-13 ("1–5 confirmed, 6
yes"). The confirmation is relayed verbatim on #85 (comment 6863746710) and was
checked against the session transcript in the review of PR #84. It is not yet a
comment from his own account. The background-work rule under "Going to sleep" was
settled the same day, as decision 7 on #85: `request_sleep` stops remaining work,
and the idle timeout never does.

- **Wake resumes the same conversation** (`claude --resume <session-id>`), never a
  fresh session. *The owner's request:* "Resume, if it doesn't resume there is no
  value".
- **The permission mode is chosen at create and kept for the agent's whole life.**
  It is stored in the sleeper record and passed on every launch. *The owner's
  request:* "allow permission mode on create and always keep it".
- **No persistent spanreed process.** This was **the author's proposal**, which
  the owner then accepted ("6 yes"); it was not his own idea. The owner asked "Do we need a persistent process? Or do we
  need locks around how we resume?", and this design is the answer to that
  question. (Earlier in the same conversation the author had read the owner's
  silence as a yes to a per-machine controller process, the opposite answer. That
  is one more reason this needs his explicit confirmation.) Every job a daemon
  would do falls to something already running at the moment it's needed; see "Who
  does what". `docs/open-questions.md` still lists daemon lifecycle in general as
  undecided, and this covers sleepers only.

- **Wait until the agent is up, then deliver.** *The owner's request:* "Can we wait
  for the agent to be up and then deliver the message?" See "Waking".
- **Not at-least-once: "read" is decided by the transcript.** *The owner:* "I don't
  love at least once". The transcript check was the author's proposal, which he
  accepted ("Yeah"). See "What counts as read".

- **Managing sleepers across `conjoin` is wanted, after local sleepers work.**
  This is decision 8, tracked in #86. Its design, and the owner's decisions on
  it (2026-11-25), are under "Managing a peer's sleepers over `conjoin`".

Also the author's, for the owner to see: no ssh agent in a woken sleeper (see
"Environment"), and a signal-first exit.

### The sleeper record

`<state>/sleepers/<name>.json`, owner-only like the rest of the state root. It is the
source of truth, and it survives a reboot:

| field | meaning |
|---|---|
| `name`, `agent_id` | `agent_id` is `agent-<name>`, validated by `validate_agent_id`. An adopted record keeps the id it had (designed, not built; see "Adopting a running agent"), so code must read the field, never derive it from the name |
| `cwd` | the directory Claude runs in |
| `session_id` | a UUID chosen at create; `--session-id` on the first launch, `--resume` after that. An adopted record takes the existing conversation's id, so its first launch is already `--resume` |
| `adopted` | absent unless adopted (designed, not built): when, the pid of the id's row before adoption, the inbox snapshot, and how `read_through` was chosen |
| `permission_mode` | fixed at create; passed on every launch |
| `model`, `claude_args` | fixed at create; `--model` and the extra `claude` arguments given after `--`, passed on every launch after spanreed's own flags |
| `idle_timeout_s` | default 900 (15 min), set per sleeper |
| `claude_path`, `spanreed_path`, `path_env` | resolved at create and used for every launch; see "Environment" |
| `state` | `asleep`, `awake`, or `sleeping` (committed to sleep, Claude being ended) |
| `generation` | incremented on every wake; part of the tmux session name |
| `tmux_session` | `spanreed-<name>-<generation>` for the current wake |
| `runner_pid`, `runner_pid_start` | written by the waker under the lock, from tmux's pane pid; confirmed by the runner itself |
| `claude_pid`, `claude_pid_start` | written by the runner once it has launched Claude |
| `read_through` | the inbox line number (and its `msg_id`, to detect a rewritten file) up to which every message is **found in the session's transcript**. The no-loss argument rests on this field; see "What counts as read" |
| `sleep_requested` | set by `request_sleep` |
| `last_wake_failure` | why the last wake did not come back, with a timestamp |
| `undelivered_line`, `undelivered_attempts` | the first unread line, and how many launches **where Claude came up** have failed to deliver it; see the poison-line bound |
| `skipped_lines` | every line the poison bound has skipped: line, `msg_id`, when, why. Never overwritten |

### Who does what, without a daemon

**Waking is done by whoever delivers the mail.** Only two paths write an inbox:
`StateStore.send_message` (the CLI, the MCP tools, the Codex worker, and through
them scripts and cron) and `StateStore.append_message` (the `conjoin` bridge). Both
append the message **first**, then call `wake_if_needed(recipient)`. **That is an
invariant for any future inbox writer:** append, then call `wake_if_needed`. A
writer that skips it delivers mail that never wakes anyone. That function:

1. Returns at once if the recipient has no sleeper record. It also does nothing
   when the bridge's `append_message` dedupes a message it already had, since no
   new mail arrived.
2. Takes the sleeper's lock (`<state>/sleepers/<name>.lock`, flock).
3. Decides **under the lock** whether a wake is needed. It is needed when `state ==
   asleep`, **or** when `state` is `awake` or `sleeping` but the runner is dead (pid
   gone, or its start time no longer matches). That covers a crash, an OOM kill, a
   reboot, or the tmux server going away, whether it happens while awake or in the
   middle of going to sleep. Without the `sleeping` case, a runner that died
   mid-exit left a sleeper every later sender skipped, with no `needs_input` (Loss F
   in the review of PR #84).
4. If the runner is dead but `claude_pid` is still alive (an orphaned Claude whose
   runner died), it does **not** resume. Two Claude processes on one conversation
   is worse than a stalled agent. It records `last_wake_failure` and sets the bus
   status to `needs_input`.
5. Otherwise it increments `generation` and **writes the record before launching
   anything**. A waker that dies after `new-session` but before persisting
   `generation` would make the next waker reuse the name and get `duplicate session`.
   Then it launches the runner in a **new detached tmux session named
   `spanreed-<name>-<generation>`**, using `tmux new-session -d -P -F '#{pane_pid}'`
   to get the pane's pid back. It writes `state=awake`, `tmux_session`, `runner_pid`
   and `runner_pid_start`, and releases the lock.

The session name is new on every wake for a reason: the previous runner's session
can still exist for a moment after it has marked itself asleep (the measured "Loss
A" in the review of PR #84). A fixed name made the next wake fail with `duplicate
session`, and that mail went unread. `spanreed sleeper attach X` finds the current
session name for you.

**If the wake fails, the send still succeeds.** For example: no `tmux` on the
sender's PATH, a sandbox that can't reach the tmux socket, or `tmux` exiting
non-zero. The message is already in the inbox. The failure is recorded in
`last_wake_failure`, the bus status goes to `needs_input`, and the mail waits for
the next send or a `spanreed sleeper wake X`. A wake failure must never be silent,
and must never cost the sender its message.

**The runner** (`spanreed sleeper _run <name> <generation>`) runs inside the tmux
pane and exists only while the agent is awake. On start it takes the lock and
**confirms it is the runner the record names**. If `generation` has moved on, or
`runner_pid` is a different live process, it exits without launching anything. If
the waker died before writing the record, the record has **no live runner**
(`asleep`, or `awake`/`sleeping` with a stale `runner_pid`), and the runner claims
it by writing its own pid. So a second
concurrent wake starts a runner that sees the first one and exits.

Once confirmed, it launches Claude as its child (recording `claude_pid`), watches
for idleness and `sleep_requested`, and runs the sleep transition when Claude exits
for any reason.

**A failed wake comes in two forms, and the runner detects both:**

- **Claude can't be launched, or exits by itself without a model turn while
  mail is unread** (`claude` missing, a deleted transcript), **with any exit
  status**. A clean exit counts too: relaunching would only repeat it as fast as
  Claude starts (the review of PR #90 measured 443 launches in 5 s before this
  rule). The same exit with nothing unread is not a failure; the sleeper just
  sleeps. An exit the runner caused itself, by ending an idle Claude, is never a
  failure; that path is bounded separately (below).
- **Claude stays up but the model can't run.** An expired login or a rate limit
  doesn't make Claude exit. It answers every turn with a synthetic error record
  (`authentication_failed`, `rate_limit`). The detector keys on the **`error`
  field**, not on `model == "<synthetic>"`: Claude Code also writes synthetic
  records with no `error` ("No response requested." after a resume, #88), and
  those are not failures. A launch with new error records and no new real turn
  failed.

Either way it records `last_wake_failure` with the reason, sets `needs_input`,
sets **`state=asleep`**, and exits. It does **not** retry in a loop. The next mail,
or `spanreed sleeper wake X`, tries again. Mail is never marked read on a failed
wake, by the rule in "What counts as read".

**A third case, bounded rather than detected** (#88): unread mail that never
starts a turn at all, with no error either (a Monitor that cannot read the inbox,
say). Each launch goes idle, is ended, finds the mail unread, and relaunches, once
per idle timeout. The runner gives up after 3 consecutive launches with no real
turn, records the reason, and sleeps with the mail unread.

### Going to sleep

**Idle detection.** The plugin's hooks for `UserPromptSubmit`, `Stop` and
`Notification` call `spanreed sleeper _activity <event>`, but only in a sleeper
session; elsewhere they do nothing. That writes the last event and its time to
`<state>/sleepers/<name>.activity`. The runner treats the agent as idle when the
last event is `Stop`, more than `idle_timeout_s` has passed, **and no background
work is running**. A pending `permission_prompt` also counts as not idle, and sets
`needs_input`.

**Background work is not idle.** `Stop` fires when a *turn* ends, but a turn can
leave work running: a background shell command, a subagent, a Monitor. Exiting then
would kill that work, which is what Claude Code's exit dialog warns about ("The
following will stop when you exit"). The spanreed inbox Monitor is always running in
a sleeper, so it is the one background task that does **not** block sleep; anything
else does. **The source is the `Stop` hook's `background_tasks`** (measured, findings Test
11). The hook that fires at every turn end lists every running background shell,
Monitor and subagent. The runner records it with the `Stop` activity, and the
idle check reads the last one. Two details:

- **The inbox Monitor is excluded by `command == "spanreed inbox-watch"` alone,
  never by type.** Claude Code has changed the type it reports for Monitors:
  `"shell"` in 2.1.283 (Test 11, Test 13), `"monitor"` in 2.1.335 (live suite, #164; #165). Any
  other Monitor or task counts as busy, whatever its type.
- **The snapshot is as of the last `Stop`.** Work that ends without starting a
  turn leaves it out of date, so it errs toward busy, never toward sleeping. Most
  background shells do start a turn when they finish (Test 11), which refreshes it.

The candidates this replaces don't work. `TaskCreated`/`TaskCompleted` never fire
for background work. Subagent starts and stops miss work a subagent leaves
running. The exit dialog lists the same thing but means driving the UI.

**The runner never chooses the dialog's "Move to background and exit"** (option 2,
seen in Test 11, not exercised). The design's exit is SIGTERM, which never shows
the dialog. Any fallback path that does see the dialog takes option 1 on the
`request_sleep` path, or Esc on the idle-timeout path.

**Background work and the two ways to sleep** (owner's decision 7 on #85, which
corrects an earlier misreading of his first reply):

- **The agent is responsible for shutting down its own background work.** That is
  the expectation, and the agent's instructions say so.
- **`request_sleep` with work still running stops that work and sleeps.** The
  owner: "if the agent calls sleep now, killing anything else running is fine".
  The exit's "Exit and stop tasks" path, or the signal-first exit, does exactly
  that. The runner logs what was running when it was stopped.
- **The idle timeout alone never stops anything.** Background work other than the
  inbox Monitor blocks a timeout-driven sleep. **Known limitation:** an agent that
  leaves a never-ending job running, such as a dev server or a file watcher, and
  never asks to sleep, stays awake and uses memory until someone stops the job or
  the agent calls `request_sleep`. There is no cap. The owner's words: "we can just
  [list] it as a limitation".

**Asked for.** A new MCP tool, `request_sleep`, sets `sleep_requested`. The runner
acts on it at the next `Stop`. In a session that is not a sleeper, the tool returns
an error rather than doing nothing. `spanreed sleeper sleep X` does the same from a
shell, and `retire X` uses it on an awake sleeper, waiting up to 60 s for it to
sleep before removing it.

**A request does not survive a relaunch.** If mail arrives while the agent is
going to sleep, step 4 relaunches Claude to deliver it, and the request is
cleared then. Otherwise the relaunch, whose launch reads as the last `Stop`,
would be ended `REQUEST_QUIET_S` after it started, before the Monitor had handed
anything over (found in the review of PR #91). The agent can ask again once it
has handled the mail.

**Only the sleeper's own session reports turns.** A Claude the sleeper starts
itself (`claude -p` from its Bash tool) inherits `SPANREED_SLEEPER` and the name,
so its hooks fire too. Hook input carries a `session_id`, and activity from any
session but the record's is ignored; a child's `Stop` would otherwise read the
sleeper as idle mid-turn.

**A plugin older than the CLI reports no turns.** The turn hooks live in the
plugin, which updates separately (`claude plugin update`). Without them the
runner would see no activity and take the launch as the last `Stop`, which could
end Claude mid-turn. So before acting on "idle since launch" the runner checks
the transcript: if real turns have happened since the launch, the hooks are not
reporting, and the sleeper stays awake with `needs_input` and a message saying
to update the plugin.

**Hook cost in ordinary sessions.** The plugin's `UserPromptSubmit`, `Stop` and
`Notification` hooks fire in every session, not just sleepers. Each is a shell
test of `SPANREED_SLEEPER` that does not start Python unless it is set.

### What counts as read: a delivered record in the transcript

Review of PR #84 found three ways the earlier drafts lost mail: during the exit
(Loss B), on the normal wake path (C), and between the idle decision and the
snapshot (D). They had one cause: "read" meant "in the inbox before some snapshot",
which says nothing about whether Claude ever received the message.

**A message counts as read only if a delivered record in the session's transcript
carries its `msg_id`.** Claude Code writes each session's conversation to a
transcript file on disk; the hooks give its path. The transcript is fully written
once Claude has exited, so it is checked only then: at sleep, and before a wake.

**"Delivered" is exact, and does not mean "the id is somewhere in the file".**
Measured in findings Test 7: for a Monitor event, Claude Code first writes a
`queue-operation` / `enqueue` record holding the full event, `msg_id` included, and
only then the `user` record that is the turn's actual input. An exit between the
two would leave the id in the file with the message never received (Loss E). So the check parses the transcript as JSON lines and counts exactly three kinds of
record as delivery:

1. **A Monitor event delivered between turns:** a `user` record whose
   `message.content` is a **string** starting with `<task-notification>`. The
   `msg_id` is read from the event's JSON. A `user` record holding a `tool_result`
   block is not a delivery, even when it contains the same text: an agent that
   prints a transcript produces exactly that (measured in the review of PR #84).
2. **A Monitor event delivered mid-turn:** an `attachment` record with `type ==
   "queued_command"`, with the `msg_id` read from its `prompt`. Other attachment
   types (`file`, `edited_text_file`, …) can carry msg ids from files and edits,
   and are not deliveries.
3. **A `recv_messages` result Claude actually received:** a `tool_result` paired by
   `tool_use_id` with a `tool_use` of the spanreed `recv_messages` tool. The ids
   are parsed **only from the paired `tool_result` block's `content`**, the text
   Claude was given. The record's `message.content` is a list holding that block.
   The block's `content` is a string, and all 2,539 real results measured had that
   form. If it is ever a list of `text` blocks (the API allows it), they are
   joined. Ids count only when that text is **complete `{"result":[…]}` JSON**. Reading
   mail through the tool is reading it, so a message read this way after its
   Monitor event was dropped is not replayed.

   **Never `toolUseResult` or `mcpMeta`.** Those fields hold a clean copy of the
   full result, and Claude never sees them. A recv result can be over the token
   limit, in which case Claude got only `Error: result (N characters) exceeds
   maximum allowed tokens…`. Or it can be persisted, in which case Claude got a
   2 KB preview. Either way the complete id list is still in `mcpMeta`. The review
   of PR #84 measured 561 of 2,539 real recv results like that (544 over the
   limit, 10 previews, 7 errors). Counting their ids as read would mark mail read
   that Claude never received. **A result that isn't complete JSON in
   `message.content` counts as nothing.**

**A candidate record counts only if the model actually ran on it.** That means a
**non-synthetic assistant record** follows it with the candidate in its
`parentUuid` chain: `model` is not `"<synthetic>"`, and there is no `error`.

When the API call fails (rate limit, expired login, server error), Claude Code
still writes the delivered record. It then writes a synthetic assistant record
carrying the error, and the model never runs. The review of PR #84 measured 148
real task-notification records answered only that way: 82 `rate_limit`, 36
`authentication_failed`, 25 `server_error`, 5 other. Some fell off the
conversation chain at a later compaction or resume. 19 were never seen by the
model at all, including 18 bus messages during one weekly-limit window. Counting
those as read is mail loss. A record answered only by a synthetic error counts as
**unread**, and so does a complete `recv_messages` result followed only by one.

Nothing else counts: never `queue-operation`, never a hidden structured copy of
a tool result, and never a substring anywhere in a record. An id the agent wrote itself (an `in_reply_to`, a quoted id in a body, the
agent grepping its own inbox) therefore doesn't count. The implementation's tests
include a negative control for each excluded kind: enqueue-only, a `tool_result`
that isn't from `recv_messages`, a non-`queued_command` attachment, an over-limit
`recv_messages` result whose `mcpMeta` holds the ids, and a task-notification
followed only by a synthetic `rate_limit` record. All must count as unread.

**The one bounded duplicate, stated rather than hidden.** A message Claude saw
only partly is replayed once. That covers only a 2 KB preview, or a full list the
agent read through a separate tool call (a `cat` of the saved output file, say,
which is a `tool_result` this rule ignores). That is the safe direction: the
alternative is guessing it was read. It is one of two cases where "nothing is
redelivered" doesn't hold.

**The second: a compaction can cut a delivered record out of the chain** (#88).
After a compaction, the records before it are no longer ancestors of later real
turns, so a message delivered just before a compaction and answered only after it
can lose its real-turn evidence and be replayed once. The review of PR #84 found
25 real ids in that position across the fleet's transcripts. Again the safe
direction.

**This depends on `msg_id` being the first field of every inbox line.** Monitor
events are truncated at about 514 characters (measured in the review of PR #84:
9,448 of 10,178), and the id survives only because it comes first. That is now an
invariant of the inbox format, and the check proves only that Claude saw a ~500
character preview of the message, not its whole body. The full body is always one
`recv_messages` call away, and the preview says so.

**The transcript is not a promised API, so the check fails safe.** The hooks are
documented to hand over `transcript_path`, but the record format inside is
Claude Code's internal format and could change in any release. Whenever the
transcript is **missing, unreadable, or holds no `user` or `assistant` record of
the known shape** (as if the format had changed under us), every line after
`read_through` counts as **unread**. (The test is the record shape, not "none of
the three delivered kinds": a sleeper that has never received mail has none of
those, and its transcript is fine. A transcript that is missing *before the first
launch* is expected, not a fault.) The cost is a replay, so mail may be seen twice. The runner also sets
`needs_input` with the reason, so the owner learns the check stopped working
rather than finding out through duplicates. **In this fail-safe mode, step 4 does
not relaunch and the poison bound does not count.** The agent sleeps with
`needs_input`, and the backlog is replayed once per wake. Without this, every
check would find everything unread and relaunch. Each relaunch would replay the
whole backlog, so duplicates would grow roughly quadratically, and every line
would end up in `skipped_lines` despite having been delivered. A format change can therefore cost
duplicates, never lost mail. (Prompted by reports, on 2026-11-13, of claude.ai
changing what its conversation exports and containers keep. That is a different
product from Claude Code's local transcripts, which were still being written on
kaladin the same day: 100 since 2026-11-11, including both test sessions. But it
shows the format sits outside our control.)

`first_unread_line()` walks the inbox from `read_through` and returns the first
line whose `msg_id` has no delivered record. It builds the set of delivered ids
**once per check**, in one pass over the transcript. A transcript grows without
bound, so this is a full read each time, at sleep and at wake, never per line.

**A line that never reaches a delivered record** (a corrupt line, or one the Monitor
cannot deliver) would otherwise stop `first_unread_line()` forever: every idle cycle
would relaunch and every wake would replay it. After **3** launches that fail to
deliver the same line, the runner skips it and sets `needs_input`. The bound is
defined carefully, because a careless version loses mail:

- **Only launches where the model actually ran count:** a **non-synthetic
  assistant record** was written during the launch. Neither hook activity nor a
  growing transcript is evidence. A session with an expired login or a rate limit
  stays up, fires `UserPromptSubmit`, and writes a full set of records for every
  Monitor event, all answered by a synthetic error (measured in the review of PR
  #84). A launch whose new assistant records are all synthetic `rate_limit`,
  `authentication_failed` or `server_error` errors is a **failed wake**, not a
  failed delivery, and doesn't count. Otherwise a rate-limit window would skip
  backlog one message at a time, and those messages would never be delivered.
- **Both kinds count:** a wake from `asleep`, and a step-4 relaunch. Counting only
  wakes would never trip on the idle → step 4 → relaunch loop.
- **The counter resets** whenever `first_unread_line()` moves past
  `undelivered_line`.
- **Skipped lines are kept durably** in `skipped_lines` (line, `msg_id`, when,
  why). They don't go in `last_wake_failure`, which each new failure overwrites.
  `sleeper list` shows them. A message is never skipped silently, and a skip is
  never forgotten.

**`read_through` starts at the end of the inbox** when the sleeper is created. A
`retire X` followed by `create X` (`retire` leaves the inbox in place) must not
replay X's whole history into a fresh conversation. An **adopted** record is the
exception: it starts after the last line its conversation's transcript shows as
delivered, since that conversation is not fresh (designed, not built; see "Where
`read_through` starts" under "Adopting a running agent").

The owner rejected an at-least-once design that could redeliver messages; this is
the exact alternative.

**Considered and declined: an explicit acknowledgement.** Every loss path found in
review of PR #84 came from inferring "read" from the transcript. Each one is
patched above, but the transcript is not a promised API. The alternative is for
the agent to call an ack tool for each message it has handled, with only acked mail
counting as read. That would make the transcript irrelevant, and with it API
errors, truncated results and format changes. Its cost is a duplicate whenever the
agent forgets to ack. The owner declined it for now ("Stick with B for now, I don't
want the overhead"; #85). If the transcript format changes under us, this is the
design to switch to, and the fail-safe above keeps that switch from being urgent.

### Waking: wait until the agent is up, then deliver

The owner's model: don't hand a message to a session that isn't ready for it. Wait
until the agent is up, then deliver through the normal path.

- **While asleep, mail just sits in the inbox.** There is no separate queue. The
  inbox is already a file, and nothing reads it while the agent sleeps.
- **On wake,** the runner computes `first_unread_line()` against the transcript,
  which is complete because Claude isn't running. It records the result as
  `read_through` and launches Claude.
- **The sleeper's inbox Monitor starts from that line**, instead of from the end
  of the file (`tail -n 0`). It is a spanreed reader, not bare `tail`. While
  replaying, it **skips any line that already has a delivery** in the sense of
  "What counts as read" (for example, a message read through `recv_messages` after
  its Monitor event was dropped), then follows the file as usual. Without that filter, a replay would redeliver messages
  Claude already had: the at-least-once behaviour the owner declined. Every unread message, including
  the one that woke the agent, reaches Claude **the same way mail reaches an awake
  agent**, and the Monitor starts the turns itself. No first prompt and no special
  path. Non-sleeper sessions keep `tail -n 0`.
- **A crash or reboot while awake** needs nothing extra. The next wake computes
  `first_unread_line()` from the transcript, which is just as complete after a
  crash.

**Measured in findings Test 9:** a reader started mid-file does deliver mail that
arrived while the agent was down. Today's `tail -n 0` never does. But the Monitor
**batches** lines that arrive close together into one event and one turn. A batch
is **cut off at about 3,000 characters**, and lines past the cut never reach Claude.
So the replaying reader hands lines over **one at a time, with a pause between
them** long enough that they arrive as separate events, rather than replaying
the backlog in one burst. The read check doesn't depend on that pacing: a line cut
from a batch has no delivered record, so it counts as unread and is delivered at
the next relaunch or wake. Pacing only avoids that delay. (The same ~3 KB cut
affects awake agents today; that is a separate bug, tracked on its own.)

### Committing to sleep, in this order

1. **Decide.** The last event is a `Stop`, and one of:
   - **the idle timeout has passed and no background work is running** (other than
     the inbox Monitor), or
   - **the agent called `request_sleep`** and a short quiet period has passed with
     no new turn starting. Background work does not block this path; it is stopped
     at the exit (decision 7).

   The quiet period gives a Monitor event queued behind the final turn time to
   start its own turn.
2. Under the lock, set `state=sleeping`. Senders who see `sleeping` append and do
   nothing else; the runner checks the inbox after the exit.
3. **End Claude** (see "The exit"), and wait until the process is actually gone.
4. **Under the lock, compute `first_unread_line()`** against the now-complete
   transcript. If any line is unread, whether it arrived before the decision, during
   the exit, or a moment ago, **do not sleep**. Set **`state=awake`** and relaunch
   Claude in the same runner and tmux session, with its Monitor starting from that
   line. `generation` and `tmux_session` don't change.
5. Otherwise set `state=asleep` and `read_through`, release the lock, and exit.

### The exit

Typing `/exit` into the pane is fragile. It depends on Claude Code's UI: the prompt
must be empty, and the confirmation dialog must keep its current wording, its option
order and its default ("Exit and stop tasks", measured in Test 6). Any of those can
change in a Claude Code release. The runner has a sturdier option: Claude is its
child, so it can end it with a **signal**, with no UI involved.

Plan:
- **Preferred: SIGTERM to Claude.** Measured in findings Test 8. Claude exits
  within a second, its transcript is complete, and a resume restores the
  conversation. No dialog is involved. As with `/exit`, it stops background work,
  so on the idle-timeout path the "no background work" check must already have
  passed.
- **Escalation is SIGKILL to Claude after 15 s, then to every descendant still
  running.** Not a process-group kill: the inbox Monitor's `tail` runs in a session
  and process group of its own, so a group kill misses it (#88), and SIGKILL to
  the pid alone leaves it orphaned on the inbox (Test 8). The runner lists
  Claude's descendants (by parent pid, from `ps`) before signalling, and after
  Claude has exited it kills any of them still alive whose start time is
  unchanged.
- **No `/exit` fallback.** SIGTERM has been clean in every measurement, and the
  dialog would bring back the UI dependence the signal avoids.
- **Either way,** the runner never trusts the signal it raised. It waits for the
  child process to exit before checking the inbox.

A signal skips the dialog, and the dialog is also the only complete list of
background work. The hooks answer "is anything else running?" instead
(`Stop.background_tasks`, measured in Tests 11 and 13).

### Why no message is lost

Take a message M, appended to the inbox by its sender before the sender takes the
lock.

- **M is in the transcript.** Claude received it. Nothing is owed.
- **M is not in the transcript, and its sender took the lock before step 4.** The
  sender saw `awake` or `sleeping` and did nothing more. At step 4, under the lock
  and against a complete transcript, M is unread, so the runner relaunches and the
  Monitor delivers M.
- **M's sender took the lock after step 5.** It saw `asleep` and launched a wake.
  The wake computes `first_unread_line()`, which is at or before M, and the Monitor
  starts there.

So M always ends up in front of Claude. One case isn't immediate: if M's sender
saw `sleeping` with a live runner, and the runner then dies before step 4, M waits
in the inbox until **the next send** (or a `spanreed sleeper wake X`), because no
daemon notices the death. M isn't stranded, since any later sender sees a dead
runner and wakes the agent. But that is the latency the no-daemon decision pays. Because the check reads the transcript,
nothing is redelivered that Claude already received. The same lock, plus the
runner confirming it is the runner the record names, rules out a double wake. The
argument holds **only if the transcript records every Monitor-delivered `msg_id`**,
which is why that is measured first.

### Liveness: where "the record decides" has to change

For an agent with a sleeper record, presence comes from the record, not the pid.
`is_stale(agent)` is a pure function of a registry row today. It becomes
`is_present(agent, store)`, which also checks the sleeper record. Every current
caller has to move to it:

| site | what it does today | what changes for a sleeper |
|---|---|---|
| `store.py` `list_agents` | hides stale rows | asleep sleepers are listed |
| `store.py` `prune_stale` | **permanently deletes** stale rows | must never delete a sleeper's row |
| `store.py` `_resolve_recipient` (live-by-name) | name resolution among live agents | an asleep sleeper resolves by name |
| `store.py` `delivery_verdict` | "session running, monitor tailing" | a new verdict: "queued; agent asleep, wake launched", or the wake failure |
| `store.py` `register_agent(refuse_live_holder=True)` | refuses a live holder (#80) | an asleep sleeper holds its name |
| `bridge.py` `_send_registry` | advertises only live rows | advertises asleep sleepers, so peers can mail them |
| `cli.py` `list` LIVE/STALE | | shows `asleep`, `awake`, `sleeping`, or `awake (runner dead)` / `sleeping (runner dead)`, so a crashed sleeper never reads as healthy |
| `codex_worker.py` name-held check | | a sleeper's name counts as held |

### Environment

A woken runner's environment is the tmux server's global environment. If no server
is running, for example after a reboot, that comes from whichever process happens
to start the server: possibly a cron job with a minimal PATH, an ssh-launched
`conjoin --serve`, or a Claude session whose `CLAUDECODE`/`CLAUDE_*` variables would
leak into the woken session. So **nothing about the launch depends on the tmux
server's environment.** The runner starts from an **empty environment plus an
allowlist**, not from what it inherited minus a few names. A denylist misses
whatever variable leaks next. The allowlist:
- **From the record:** `PATH` and the absolute paths to `claude` and `spanreed`, as
  resolved by `create`.
- **From the account, not the caller:** `HOME`, `USER`, `LOGNAME`, `SHELL`, read
  from the password database.
- **From the tmux pane:** `TERM` (tmux sets it for the pane), `TMPDIR`, `LANG` and
  `LC_*`. None of these can carry a credential or another session's identity.
- **Set by spanreed:** `SPANREED_AGENT_NAME`, `SPANREED_SLEEPER=1`, and
  `SPANREED_STATE_ROOT` (the waker's state root, also passed to the runner with
  `tmux new-session -e`), so the woken session is on the same bus as the mail that
  woke it.

Nothing else comes through, in particular any `CLAUDECODE`/`CLAUDE_*` variable or
a sender's API credentials. **A known gap:** `SSH_AUTH_SOCK` is per-login, so a woken
sleeper has no ssh agent, and `git push` over ssh from inside one fails. That is
deliberate for now, and stated rather than hidden.

### Across `conjoin`

Mail to a sleeper on another machine needs nothing new in the bridge, apart from
advertising asleep agents:
1. The sender's machine queues it in the outbound inbox `agent-X@hostB.jsonl`, as for
   any remote agent.
2. The bridge forwards it, and the bridge on hostB writes it to `agent-X`'s inbox
   with `append_message`.
3. That write runs `wake_if_needed`, **on hostB**, where the tmux session, the login
   and the sleeper record all live.
4. Mail queued in step 1 survives a drop, and mail sent *while* the link is down
   queues too, as long as the `conjoin` for hostB is still running and retrying:
   the reconnect delivers it and wakes the sleeper. Once no `conjoin` for hostB is
   running (stopped, crashed or killed), a send to `agent-X@hostB` is refused
   rather than queued, because nothing would forward it ([#34](https://github.com/Monkopedia/spanreed/issues/34)).

What changes:
- **Peers must see asleep sleepers**, or no remote agent can address them.
  `_send_registry` advertises them (see the liveness table), with the `asleep`/`awake`
  marker. Peers mirror it, and an older peer ignores the field.
- **The serve end of a bridge is ssh-launched**, so a wake it triggers starts tmux
  from an ssh session. That is the `KillUserProcesses` risk under "Not verified yet",
  and the environment allowlist exists for the same reason.
- **A remote sender can't tell "asleep" from "awake" in its delivery verdict** beyond
  what the last registry sync showed. It gets "queued for the bridge", which is true.

**Managing a sleeper on another machine** (create, wake, sleep, retire and list it
from here) is the owner's decision 8 on #85: "Get everything working first, then
let's worry about it, but I would like support for management over conjoin". It is
**designed, and being built in stages**; see the next section. Mail already wakes a
remote sleeper without it.

### Managing a peer's sleepers over `conjoin` (#86)

**Status: built, not yet run between real hosts.** Stage 1 built the target's
side, tested without a second machine: `spanreed sleeper remote-access`, the
operations shared with the local commands (`sleeper_ops.py`), and the handling of a
`sleeper-op` frame on the target, with its validation, expiry, idempotency record
and audit log (`sleeper_remote.py`). Stage 2 built the bridge's part, tested over
in-process pipes: `features` in `hello` and both lists on the peer record, the
target's reader, worker thread and result (with the registry frame ahead of a
create's or retire's), the requester's side of the spool (sending, resending on
attach, expiry, reply files and cleanup; `sleeper_spool.py`), and the start-up
prune. Stage 3 built the requester's commands, `spanreed sleeper ... --host PEER`
(`sleeper_request.py`), which write requests into the spool and wait for the
reply, tested end to end over the same pipes. Measuring it between real hosts is
stage 4. Facts below that come from reading the code say
so; everything that needs a measurement is under "Not verified yet (remote
management)". The question of default-on, the calls stages 1 and 2 had to make
where this section is silent, and the owner's answers to stage 3's questions, are in
[open-questions.md](open-questions.md#remote-sleeper-management-86-being-built).
R9 and R10, which this design raised, are decided (decision 8).

#### Decisions

The owner gave these in the spanreed session on 2026-11-25. They are recorded in
comments on #86 of that date, all posted by an agent's account, not by the
owner's own. Only the words attributed to *the owner* are his; the rest is the
design that his words were an answer to, and says so.

1. **The carrier is new frame kinds over the `conjoin` bridge**, in both directions.
   Not a separate ssh command per operation. *The owner:* "conjoin isn't one way, its
   two way … there may not be a bidirectional ssh pipe, this must be a frame over
   conjoin". Either end of a bridge can manage the other end's sleepers, including
   an end with no ssh path back (a Mac behind NAT that dials out).
2. **Off by default, and turned on at the machine whose sleepers are managed.** Asked
   by the author whether opt-in on the managed machine was the right way to authorize
   this, *the owner:* "that sounds fine for now, maybe after a few releases we turn it
   on by default". Whether it becomes default-on is deferred (open-questions.md).
3. **The grant is one per-machine switch, not a per-peer list.** *The owner:* "wait
   are we granting access based on peer name or just opting in? I thought it was more
   like allow connections opt in, not a per-name list". Offered a single on/off
   switch, under which any machine this one is conjoined with may manage its
   sleepers, he answered "yes". Nothing is keyed on a peer's host label.
4. **A remote `create` is not capped beyond a local one.** This and decision 5 are
   not words of his own. The author proposed this summary of the design: "one
   per-machine switch, `spanreed sleeper remote-access on|off|show`, off by default.
   Turning it on requires a person at a terminal. No cap on what remote commands can
   do, with the docs stating what turning it on means." *The owner* answered "yes"
   (14:47:09Z). The summary is quoted, and the attribution corrected, in the #86
   comment of 2026-11-25 14:59. See "What turning it on grants" for what no cap
   means.
5. **Turning the switch on takes a person at a terminal.** From the same summary and
   "yes" as decision 4. Decision 7 says what that check can and cannot do.
6. **His answers to the questions the first draft left open** (R-numbers as in that
   draft): R1, record `PATH` when the switch is turned on: "sure, record is fine". R2,
   one gate for every operation: "one gate for everything". R3 and R4 (a per-peer or
   per-operation grant, and trusting the peer's label) are superseded by decision 3.
   R5, the retention periods: "yes". R6, one operation at a time: "does this queue?
   if so, that's fine"; it does, see "On the target". R7, `attach --host` prints the
   ssh command: "sounds fine". R8, an interrupted operation is reported, never run
   again: "no rerun, correct".
7. **The terminal check guards against accidents, not against agents.** Any process
   running as the user can write the `sleeper_remote_access` key in `config.json`
   directly and never run `remote-access on`, so no check on the command can make
   "a person turns it on" hold against an agent. Asked whether to accept the check
   as protection against accidents only, *the owner:* "I mean this is true of all
   things, claude can rewrite its own settings in the right environment, this is how
   the agentic world works and there's no inherent way around it without crazy
   security controls" (14:58:48Z, recorded on #86). Nothing stronger is added, such
   as a root-owned file. See "What the TTY check does not stop".
8. **R9 and R10, as recommended.** *The owner* answered "recs fine" to the author's
   recommendations (recorded on #86, 2026-11-25 14:54): `--timeout` is capped at
   600 s, the clock allowance is a fixed 30 s, expiry is checked again when a queued
   request starts, and the TTY check is accepted for v1 with its limits stated
   (R10). Decision 7, given after, restates those limits to cover the file as well
   as the command.
9. **The grant is about what ssh already gives, but both ways, and that is
   expected.** On the switch letting any conjoined peer run commands as him, *the
   owner:* "again, this is relatively equivalent to the ssh access, other than the
   fact that it makes it bidirectional, which we should note, this is expected". The
   end that was ssh'd into can also manage the end that dialled it, which it may have
   no ssh access to. These are his words in the spanreed session, recorded on #119 by
   the coder (comment of 2026-11-25 15:39), not a GitHub comment of his own.
10. **Trust is transitive across the conjoin graph, and the model stays as is.**
    *The owner:* "this is an interesting note, we should document this clearly, but I
    don't think we should change the model. it should be clear that when you conjoin
    with someone, you trust their entire bus/network" (his words in the spanreed
    session, recorded in the same #119 comment). See "What
    turning it on grants".

**The target resolves everything.** The target's own spanreed runs the operation, so
paths, `claude` and `PATH` resolve there, and it logs every remote operation. This
was the author's proposal in the first of those sessions, and the owner did not
object. It is not his decision. The first draft of this section listed it as one,
together with the claim that a remote `create` "can do no more than a local one".
That claim is true but misleading, since a local `create` can do anything its user
can, and decision 4 replaces it.

#### The commands

The requester adds `--host PEER` to the local command. `PEER` is the peer's **host
label**, the `@host` suffix its agents carry here (what `spanreed list` shows under
peers), not necessarily the name `conjoin` was given for ssh.

```
spanreed sleeper create --host PEER --name X --cwd DIR --permission-mode MODE [--model M] [--idle-timeout 15m] [--trust] [--timeout S] [-- CLAUDE_ARGS...]
spanreed sleeper list   --host PEER [--json] [--timeout S]
spanreed sleeper wake   --host PEER X [--timeout S]
spanreed sleeper sleep  --host PEER X [--timeout S]
spanreed sleeper retire --host PEER X [--timeout S]
```

- Every argument is sent **as typed** and interpreted on the target. The requester
  does not expand `~`, resolve `--cwd`, parse `--idle-timeout`, or check
  `CLAUDE_ARGS` against the allowlist: each of those means something different on
  the other machine. **The target validates every argument itself** (see
  "Validation on receipt"); nothing the requester checks is relied on.
- **`--cwd` must be absolute or start with `~`** in a remote create, and `~` is the
  target user's home. A relative path has nothing to be relative to on the target:
  the bridge's own working directory is wherever `conjoin` happened to start. The
  target refuses a relative `cwd`. The requester also refuses one before sending,
  but only so the person hears it sooner; a modified requester can skip that.
- `--timeout S` is at most 600 s (R9, decision 8). It is also the request's
  lifetime: see "Every request expires".
- The output is the target's output, printed verbatim, with every line prefixed
  `[PEER] ` so it can't be mistaken for a local result (rule 7: visible, not clean).
  `list --json` prints the target's JSON unprefixed.
- `--host` naming this host is refused ("that is this machine; drop `--host`").
  "This host" is `socket.gethostname()`. `PEER` must also pass the check a `hello`
  label passes (it becomes a directory name), and `--timeout` must be more than 0;
  either failing is exit 2, before anything is written. The hostname comparison
  is exact, so a differently cased `--host` falls through to "no bridge". `--timeout`
  without `--host` prints a warning on stderr that it applies only with `--host`, and
  the local command runs (owner, 2026-12-10, PR #154).
- `--permission-mode` is still checked here against the static `PERMISSION_MODES`
  with `--host`, exit 2 (owner, 2026-12-10). The target checks it again.
- The target's `stdout` goes to this host's stdout and its `stderr` to stderr, each
  line prefixed. `list --host --json` prints the target's `records` only when the
  answer is `ok`; otherwise nothing goes to stdout, the target's text goes to
  stderr, prefixed, and the exit is the mapped code (owner, 2026-12-10). Under
  `--json`, stdout carries nothing else in any case, an unreadable reply included,
  and the target's `stderr` goes to stderr even on `ok`.
- **A reply this host cannot read** (an `outcome` it does not know, perhaps from a
  newer target, or `stdout`, `stderr` or `exit` missing or of the wrong type, or a
  reply file that is not a JSON object): it prints whatever text the reply has,
  prefixed, and a line saying it cannot tell how it went. It exits 1 if the reply
  carries a non-zero integer `exit`, otherwise 3. **Never 0** (owner, 2026-12-10).
- `requested_by` is `"<user> on <hostname>"`, plus the agent id in parentheses only
  when it is **anchored**: by `SPANREED_AGENT_NAME`, or by a registry row matching
  `$CLAUDE_PID`. An id derived from the cwd is left out, since a person at a
  terminal would be named by wherever they stood (owner, 2026-12-10). A
  `SPANREED_AGENT_NAME` that makes no legal agent id is refused, exit 2, before
  anything is written.
- **Ctrl-C while waiting** leaves the request in the spool, as "Every request
  expires" describes: it prints "request X left in the spool; it expires at T",
  with no traceback, and exits 3 (owner, 2026-12-10).
- **Exit codes:** `0` the operation ran and succeeded; `1` it ran on the target and
  failed, exactly as the same command would locally (a held name, a refused
  `claude` flag, no such sleeper), was `interrupted`, or hit a fault on the
  target (the text names it, and says whether it ran); `2` nothing was run
  (no bridge to `PEER`, a bridge or peer too old, a bad argument caught here or
  answered `invalid` or `expired` there, a timeout before sending); `3` it was sent
  and no answer came in time, so **the outcome is unknown**; `4` the target refused
  it because remote management is turned off there.

**`attach` cannot work over a bridge.** It is an interactive tmux client, and the
bridge carries frames, not a terminal. Per R7 (decision 6), `sleeper attach --host
PEER X` asks the target for the sleeper's record (a `list`) and **prints the command
to run instead**, exiting 2:

```
[adolin] sleeper X is awake in tmux session spanreed-X-7. Attach from a shell on adolin:
  ssh -t adolin tmux attach -t spanreed-X-7
(that needs an ssh path to adolin; if there is none, attach at adolin itself)
```

It does not run ssh itself; that would be the per-command ssh carrier decision 1
ruled out, and it fails on exactly the hosts decision 1 exists for. The other cases
(owner, 2026-12-10): a sleeper that is asleep prints `[PEER] sleeper X is asleep…`
with the `wake --host` command, exit 2; no sleeper of that name prints the target's
list, prefixed, and says so, exit 1; and a `list` answered anything but `ok` exits
as `list --host` would. `attach --host` takes the default 30 s timeout.

#### How a CLI call reaches the bridge: a request spool

The CLI is a short-lived process; the bridge is a long-lived one that owns the
pipe, and only its main thread may write to the pipe (`bridge.py`, `_send`). So the
CLI never touches the pipe. It drops a request file where the bridge looks, and
waits for a reply file. Paths are under the state root, owner-only like the rest:

```
sleeper-ops/out/<peer>/<request_id>.json        a request waiting to be sent
sleeper-ops/out/<peer>/<request_id>.sent        sent (or being sent); resent on reconnect until it expires
sleeper-ops/out/<peer>/<request_id>.abandoned   given up on, by the CLI or at expiry; never sent again
sleeper-ops/out/<peer>/<request_id>.reply.json  the target's answer
```

The file's **name is its state**, and every state change is a `rename`, which is
atomic. That is what makes the race between the CLI giving up and the bridge
sending resolvable after the fact:

1. **Before writing anything**, the CLI reads `peers/<peer>.json`. It refuses, with
   exit 2 and the remedy named, when there is no record ("no bridge to adolin has
   ever attached here: run `spanreed conjoin adolin`"), when the link is not
   **attached** (see "Which link state counts as down" below), when this
   host's bridge process doesn't list `sleeper-ops` in `bridge_features` (it was
   started by an older spanreed: restart `conjoin`), or when the peer didn't
   advertise `sleeper-ops` in its `hello` (see "Version skew"). No request is ever
   written for a bridge that cannot carry it.
2. The CLI mints `request_id`, 32 lowercase hex characters (`uuid4().hex`), stamps
   `created_at` and `expires_at` (`created_at` plus the timeout, UTC), and writes
   `<request_id>.json` (temp file, then rename).
3. The bridge's main thread scans `out/<peer>/` on every loop turn, as it does the
   outbound inboxes. For each `.json` whose `expires_at` has not passed, it
   **renames it to `.sent` first**, then sends the `sleeper-op` frame. Only one
   process wins a rename, so two bridges to the same peer can't both send it.
   It sends nothing to a peer whose `hello` did not list `sleeper-ops` (see
   "Version skew"): such a request is held, noted once on the peer record, and
   expires unsent, and a `.sent` one is not resent to it on attach.
4. The bridge's reader thread receives `sleeper-op-result`, checks that
   `<request_id>.sent` exists, and writes `<request_id>.reply.json`. A result for
   an id it has no `.sent` file for is noted on the peer record and dropped.
5. The CLI polls for the reply. On one, it prints it, deletes both files, and exits
   with the mapped code.
6. **At `expires_at`**, the CLI renames its own file to `.abandoned`. If `.json` →
   `.abandoned` succeeds, the bridge never claimed it: **nothing was sent**, exit
   2. If only `.sent` → `.abandoned` succeeds, it was sent: the CLI looks for a
   reply once more (it may have landed in between), and otherwise reports **sent,
   outcome unknown**, exit 3, naming `spanreed sleeper list --host PEER` and the
   target's audit log as the way to find out. If neither rename succeeds, the
   bridge has already expired the file (below), and the CLI reports outcome
   unknown, exit 3, since it can no longer tell whether it was sent.

**Timeouts:** 30 s by default; 90 s for `retire`, which on the target may wait up
to `RETIRE_WAIT_S` (60 s) for an awake sleeper to finish its turn. `--timeout S`
overrides it, up to 600 s (R9, decision 8). Time spent queued behind another
operation on the target counts against it (see "On the target").

**Management never queues across a down bridge.** Unlike mail, a request that
can't be sent now fails now (step 1) or at its timeout (step 6). A `create` that
fires hours later, when someone reconnects, would surprise whoever had given up on
it.

**Which link state counts as down.** A link is attached, reconnecting or stopped
([`protocol.md`](protocol.md#peershostjson--peer-records), #34), judged by the same
test `spanreed list` uses: `stopping_at` first, then the pid, then `detached_at`.
For a remote sleeper request only **attached** counts as up. **Reconnecting** and
**stopped** are both down: step 1 refuses at once, exit 2, and the error names the
state ("the bridge to adolin is reconnecting (link dropped at …)" or "… is
stopped"). Mail queues while `conjoin` reconnects; a sleeper request does not, since
a reconnect may take hours. A request already written when an attached link drops
is the one exception, and it is bounded: its `.json` or `.sent` file is sent or
resent on reconnect only until its `expires_at`, at most 600 s after it was made.

#### Every request expires

Step 6 runs only while the CLI is alive. A CLI killed by Ctrl-C, `SIGKILL` or a
closed terminal leaves its `.json` or `.sent` file behind, and without a limit the
bridge would send the one, or resend the other on every reconnect, hours or days
later. Cleanup alone doesn't prevent that, and once the target has pruned its
idempotency record (R5) a resend would run the operation a second time. So the
expiry is enforced by the bridge on the requester and checked again by the target,
neither of them relying on the CLI:

- **The requester's bridge never sends or resends a request past its
  `expires_at`.** It checks before each send and each reconnect resend. Once a
  `.json` or `.sent` file is more than 60 s past its `expires_at` (the grace lets a
  living CLI do step 6 itself, so its exit code stays exact), the bridge renames it
  to `.abandoned`. A killed CLI's request therefore lives no longer than its
  timeout, and at most 600 s.
- **The frame carries `expires_at`**, and the target checks it against its own
  clock (R9, decision 8; see "Idempotency" and "Validation on receipt"). A fixed
  30 s allowance for skew between the two hosts applies only to how far ahead
  `expires_at` may be; a deadline that has passed by the target's clock is passed,
  with no allowance. A request that reaches the target expired, with no record of
  it there, is answered `expired` and not run.
  This is the backstop for a requester that doesn't enforce its own limit, and
  what makes R5's pruning safe: a record is pruned after 7 days, a request lives at
  most 600 s, so no request that the target accepts can outlive the record that
  would recognise it as a resend.

**Cleanup:** `.abandoned` files and orphaned replies are removed by the bridge when
they are older than a day. The target's idempotency records are kept for seven days
and pruned by its bridge at start. Both periods are R5's, accepted by the owner
(decision 6).

#### On the target: who runs the operation

The target's bridge receives `sleeper-op` on its **reader thread**, which must not
run it. A `retire` can block for 60 s, and a blocked reader stops reading pings,
so this end's own watchdog (`recv_timeout`, 15 s by default) would tear the link
down under its own operation. Instead:

1. The reader validates the frame (below), checks the switch, checks expiry,
   writes the **idempotency record**, logs `received`, and queues the request for
   a **worker thread** owned by this bridge process. A fault in any of this (the
   record or the log failing to read or write) is answered `failed` on the spot,
   like one in the worker (step 3, and "When things break"); the request is not
   queued.
2. The worker runs operations **one at a time, in arrival order** (R6, decision 6).
   A second operation that arrives while one is running **waits** in the queue
   behind it. When the worker takes a request off the queue, it checks
   `expires_at` again: one whose deadline passed while it waited is answered
   `expired` and not run, because its requester has already reported "outcome
   unknown" and stopped waiting (R9, decision 8). The worker calls the same
   functions the local `spanreed sleeper` commands call, which do all the
   validation themselves (see "Validation on receipt"). Building this means
   splitting each `_sleeper_*` handler into "run, return exit code and text" and
   "print it", so the remote path cannot drift from the local one, and moving into
   the "run" half every check argparse makes today.
3. The worker stores the result in the idempotency record, logs `done`, and hands
   the result to the main thread, which sends it. A fault while it does any of this
   (the record or the log failing to read or write, say a full disk) is answered
   `failed` with the exception text, never left unanswered; see "When things break". After a `create` or `retire`, the
   main thread sends a fresh `registry` frame **before** the result. Frames arrive
   in order on one pipe, so by the time the requester's CLI returns, the new
   sleeper is already mirrored there (or the retired one already gone), and `send
   --to agent-X@PEER` works straight away instead of after the next sync tick.

**`PATH` and `claude` on the target.** A local `create` resolves `claude` and
`spanreed` on the creator's `PATH` and records both, plus the `PATH`, for every
later wake. In a remote create, "the creator" is a bridge process. On the serve end
that is an ssh-launched command with a stripped `PATH`, which is why `conjoin`
already has to find the remote `spanreed` with an interactive-shell probe. So a
remote create resolves `claude` and `spanreed` on **the `PATH` recorded when
`remote-access on` was run** (R1, decision 6), normally by a person in a real shell
on this machine (any process running as the user can also write `path_env` itself;
decision 7). If that `PATH` finds neither, the create fails with the target's
message, naming `spanreed sleeper remote-access on` as the way to record it again.

The target is also where a wake from a remote `wake` starts tmux, so a wake
requested over the serve end has the same ssh-scope exposure as a wake caused by
mail arriving there (`KillUserProcesses`, under "Not verified yet").

#### Turning it on, at the managed machine

**Not a `conjoin` flag.** The serve end of a bridge is launched by the *other*
machine: `conjoin HOST` builds the remote command line itself (`bridge.py`,
`connect`, from `serve_cmd`). A flag on `conjoin --serve` would be chosen by the
peer, which would let a peer turn it on for itself. A flag on the connect end would
cover only one of the two roles, and whether it was on would then depend on which
machine happened to dial.

**One switch per machine** (decision 3), kept in this machine's `config.json`:

```
spanreed sleeper remote-access show   # on or off, when it was turned on, and the PATH recorded
spanreed sleeper remote-access on     # needs a person at a terminal; see below
spanreed sleeper remote-access off    # turn it off; takes effect on the next request
```

- **Off by default.** While it is on, **every machine conjoined with this one**, in
  either direction, may create, wake, sleep, retire and list this machine's
  sleepers. There is no list of peers, and nothing is keyed on a peer's host label,
  so a peer that claims a false label in `hello` gains nothing here that it
  wouldn't have under its real one.
- **It is read from disk for every request**, so `on` and `off` take effect on the
  next request with no bridge restart. An operation already running when it is
  turned off finishes. An unreadable or malformed `config.json` reads as `{}` today
  (`store.py`, `_read_config`), which here means **off**: the check fails closed.
- **It covers all five operations, `list` included** (R2, decision 6). `list` only
  reads, but a record holds `cwd`, `claude_args`, `path_env` and the last wake
  failure, which the registry does not carry.
- A requester needs no setting of its own to ask.

**`on` asks for a person at a terminal** (decision 5). This guards against
accidents, not against agents (decision 7). It refuses, changing nothing, unless
stdin is a TTY. It then prints what it grants, and turns the switch on only if this
machine's host label is typed back exactly:

```
$ spanreed sleeper remote-access on
Remote sleeper management lets EVERY machine conjoined with this one (adolin), in
either direction, create, wake, sleep, retire and list sleepers here. That means
any of them can RUN COMMANDS AS YOU on adolin, including a machine adolin dialled
with `conjoin` that has no ssh access to adolin, and any agent or process running
as you on such a machine. A remote create is not limited beyond a local one: it
can make a bypassPermissions sleeper and mark its folder trusted, pass an inline
--mcp-config whose command Claude runs when the sleeper wakes, or point
--debug-file at any file you can write.

Conjoining with someone means trusting their entire bus and network: a machine
conjoined only to one of your peers can reach adolin through it, if that peer's
switch is on too.

It stays on until `spanreed sleeper remote-access off`.
PATH recorded for remote creates: /home/u/.local/bin:/usr/local/bin:/usr/bin

Type this machine's label (adolin) to turn it on:
```

`off` and `show` need no TTY: turning it off is always safe. Running `on` again
records the current `PATH` again. `config.json` holds `sleeper_remote_access` as
`{"enabled": true, "enabled_at": "<UTC>", "path_env": "<PATH>"}`; anything other
than `"enabled": true` reads as off, and `off` removes the key. The label typed
back is this machine's hostname (`socket.gethostname()`), the label its `conjoin
--serve` end gives in `hello`; a `conjoin --label` override does not change it.

**What the TTY check does not stop.** It is protection against accidents, such as
a script or a stray command turning the switch on without anyone reading what it
grants. It is **not a boundary against agents or processes running as this user**,
and nothing in this design is (decision 7). The switch is a plain key in a file the
user can write: any such process can set `sleeper_remote_access` in `config.json`
with `jq` or `python -c` and never run `remote-access on`, and can set `path_env`
to a directory holding its own `claude` while it is there. That includes a session
acting on a bus message and a bypass-mode sleeper on this machine. Even through
the command, a process can get a terminal on purpose: type into a tmux pane with
`tmux send-keys`, or run it under `script(1)`. The owner accepted this for v1 (R10,
decision 8; decision 7 for why nothing stronger, such as a root-owned file, is
added).

**A refused request** gets `outcome: "refused"`, exit 4, and this text, so the
person reading it knows where the fix is:

```
[adolin] refused: remote sleeper management is turned off on adolin.
  To turn it on, run this ON adolin, in a terminal:  spanreed sleeper remote-access on
```

The target logs the refusal too.

#### What turning it on grants

**It grants running commands as this machine's user, to every conjoined peer.** A
remote `create` is checked exactly as a local one, and a local `create` limits
nothing its user chooses, because locally the creator is the owner. The claude-args
allowlist limits what the *sleeper* may be given beyond its permission mode; it was
never meant to limit the *creator*. So a peer can, with nothing more than a create
and a message:

- **create a `bypassPermissions` sleeper** (`PERMISSION_MODES`, `sleepers.py`) with
  `--trust` on any project folder, then mail it instructions;
- **pass `--mcp-config` an inline JSON string** (allowlisted; `claude --help` says
  it takes "JSON files or strings") naming a command, such as `sh`, which Claude
  starts at the sleeper's first wake, whatever its permission mode. That it starts
  without a prompt is reasoned, not measured;
- **pass `--debug-file PATH`** (allowlisted), which writes to any path the target
  user can write.

Decision 4 is to leave this uncapped and say so, here and in what `on` prints. The
argument that a peer reached over ssh could do all of this anyway holds for the
end that dialled. It does not hold for the other end: the machine this one
dialled often has no ssh path back at all (decision 1's Mac behind NAT), and for it
the switch is the only way in. Nor does any of this stop at the peer's owner: any
agent or process running as that user on the peer can write the peer's request
spool. The earlier draft called the grant "bounded" by the allowlist; it is not.

**It is roughly the access ssh already gives, made bidirectional** (decision 9). A
conjoin already implies that the dialling end can ssh into the other. The switch
gives about the same power, but in both directions: the end that was ssh'd into can
also manage the dialling end, which it may have no ssh access to. This is expected.

**Conjoining with someone means trusting their entire bus and network**
(decision 10). Trust is transitive: if A and B both have the switch on, a machine
conjoined only to B can reach A through B, by running commands as the user on B and
from there managing A's sleepers. This is by design and not limited. The example
is a lower bound: bus trust extends a third machine's reach beyond the switch,
because B's agents can act on its messages (and, per decision 7, can turn B's switch
on). That is what "trusting their entire bus and network" covers.

#### The audit log

Every remote operation the target sees is logged at
`<state>/logs/sleeper-ops.jsonl`, owner-only, append-only, one JSON object per
line, readable with `jq`. A request writes **at least two lines** with one
`request_id`: `received` (before anything runs, so an operation that crashes the
bridge still leaves a trace) and one outcome line. A refused, invalid or
expired-on-arrival request writes one line.

```json
{"ts": "2026-11-25T18:04:11Z", "event": "received", "peer": "kaladin", "role": "serve", "bridge_pid": 4242, "request_id": "3f1c…", "expires_at": "2026-11-25T18:04:40Z", "op": "create", "args": {"name": "X", "cwd": "~/git/proj", "permission_mode": "acceptEdits", "model": null, "idle_timeout": "15m", "trust": true, "claude_args": ["--mcp-config", "/home/u/servers.json"]}, "requested_by": "jmonk on kaladin (agent-planner)"}
{"ts": "2026-11-25T18:04:12Z", "event": "done", "peer": "kaladin", "role": "serve", "bridge_pid": 4242, "request_id": "3f1c…", "op": "create", "outcome": "ok", "exit": 0, "summary": "created sleeper X (agent-X), ASLEEP"}
```

- `event`: `received`, `done`, `refused`, `invalid`, `expired` (not run because its
  `expires_at` had passed, on arrival or while queued), `duplicate` (answered from
  the idempotency record without running again), `interrupted`, `fault` (a fault
  on the target while receiving or running it, answered `failed`; it carries
  `error`, the exception text, and `record`: `done`, why the record could not be
  updated, the live bridge that holds it, or `none` for an invalid request, whose
  answer is kept in memory). A fault on receipt can leave
  `fault` as the request's only line, with no `received` before it.
- `peer` is the host label the peer gave in `hello`. It is self-asserted and
  identifies nothing; it is logged so a person can tell links apart.
- `args` is logged **in full**, including every `claude_args` value, since those
  are how a remote create runs commands here. They are paths and flags; spanreed never puts a
  credential in them.
- `requested_by` is **asserted by the requester and verified by nothing**, like a
  message's `from_agent`. It records which local user (and agent, if the CLI ran
  inside one) asked, so a person can follow it back; it is not evidence.
- `summary` is the first line of the operation's output.

The requester writes no log of its own; the reply it prints is its record, and the
target's log is the authoritative one. Rotation follows the activity log's answer
(none yet; see open-questions.md).

#### Frames

Two new kinds, sent by either end:

```json
{"kind": "sleeper-op", "request_id": "<32 hex>", "expires_at": "<UTC>", "op": "create", "args": {...}, "requested_by": "<free text>"}
{"kind": "sleeper-op-result", "request_id": "<32 hex>", "outcome": "ok", "exit": 0, "stdout": "...", "stderr": "...", "records": null}
```

The fields, the `args` for each `op`, and the validation rules are in
[protocol.md](protocol.md#pipe-frames). Both ends also add `"features":
["sleeper-ops"]` to `hello`.

#### Version skew

Frames carry no version, and that stays true. Two facts from the current code make
skew detectable without one:

- **An older receiver ignores an unknown `kind`** and records nothing (protocol.md,
  pinned by `test_an_unknown_frame_kind_is_ignored_and_leaves_no_note`). So an
  older target would drop `sleeper-op` silently, and the requester would wait out
  its whole timeout for an answer that was never coming.
- **An older receiver reads only `host` from `hello`** (`bridge.py`,
  `_handle_frame`; by reading the code, not pinned by a test). So an extra field
  in `hello` is safe to send to it.

So capability goes in `hello`: `"features": ["sleeper-ops"]`. The receiver records
it on its peer record as `peer_features`, **`null` when the field is absent**,
meaning "that peer's bridge is too old to say", per the existing rule that an
absent optional field reads as `null`, not as empty. Each bridge also records
its **own** list as `bridge_features`, because the requester has a second skew to
catch: the CLI may be newer than the `conjoin` process already running on its own
host, which would never read the spool. Step 1 of the spool checks both, and says
which machine to upgrade or which `conjoin` to restart. The bridge checks
`peer_features` again before it sends: a request written while the link was
attached to a newer peer can be drained after a reconnect to an older one, which
would drop it without a word. So a bridge sends no `sleeper-op` to a peer that did
not list `sleeper-ops`; it holds the request and notes it on the peer record. One
never sent expires unsent, so its CLI reports "nothing was sent" (exit 2); one
already sent over an earlier link is not resent, and its CLI reports "outcome
unknown" (exit 3). The CLI's refusal:

```
spanreed sleeper wake --host adolin X: adolin's bridge does not support remote sleeper
management (its spanreed predates it). Upgrade spanreed on adolin and restart its end of
`conjoin`. Nothing was sent.
```

`hello` is the right place, not the `registry` frame, because what it states is a
property of the running bridge process, fixed for its lifetime, and known before
anything else is exchanged. Whether the peer has **turned remote access on** is
deliberately **not** advertised: the switch is re-read per request, and the refusal
reply is the authoritative answer.

A newer peer may later send an `op` this version doesn't know. The target answers
`outcome: "invalid"` naming the op, rather than ignoring it, since the frame kind
itself is one it understands.

#### Idempotency: the same request id never runs twice

Resending is how a request survives a dropped pipe, so the target must recognise a
resend. It keeps one **idempotency record** per request at
`<state>/sleeper-ops/in/<peer>/<request_id>.json`: the request (including its
`expires_at`), `received_at`, the pid and start time of the bridge process running
it, `state` (`queued`, `running` or `done`),
and, once done, the full result frame. Keyed by peer and id, because the id is the
requester's and only unique on its side.

Every change to a record is decided on the record as it is, not as some process last
read it: reading a record and writing its next state is one step, under an
exclusive `flock` on `<state>/sleeper-ops/in/<peer>/.lock` (never deleted, like a
sleeper's lock). That covers a new record, a re-queue from a dead process, the step
to `running`, the step to `done`, and the bridge's start-up prune of records older
than seven days; the lock is never held while an operation runs.
It matters because one peer can have two live bridge processes here: when two hosts
are conjoined both ways, each has a bridge for the other in each direction. Without
it, both could find a request queued under a dead process and both take it over, or
a second worker could start one already running. A new record is also written
create-only, as a backstop. The worker runs a request only if its record is
`queued` under its own bridge process; anything else it leaves to the process that
holds it.

On a `sleeper-op` whose record already exists, the record decides, whatever the
frame's `expires_at` says (except while this bridge process holds a `failed`
answer it could not store in the record; that answer decides; see "When things
break"):
- **`done`**: send the stored result again; log `duplicate`. Nothing runs.
- **`queued` or `running` in a live process** (this one, or an earlier bridge process for the
  same peer that hasn't exited yet): send nothing now. This bridge watches the
  record and sends the result when it turns `done`.
- **`running` in a dead process**: the operation was interrupted partway. Answer
  `outcome: "interrupted"`, exit 1, with the text "the bridge on adolin ended while
  running this; its effect may be partial. Check `spanreed sleeper list --host
  adolin`." **It is not run again** (R8, decision 6).
- **`queued` in a dead process**: it never started. Answer `outcome: "expired"` if
  its `expires_at` has passed; otherwise queue it again under this process.

On a `sleeper-op` with **no** record and an `expires_at` that has passed by the
target's clock, the target writes a `done` record with `outcome: "expired"`, logs
`expired`, and answers that. It never runs it. Because no request lives longer than
600 s and records are kept seven days, a request whose record was pruned can only
arrive long expired, so it cannot run twice (see "Every request expires").

Why this matters for more than tidiness: the operations are **not** naturally
idempotent. A `create` that succeeded, resent after a drop and run again, would
fail with "name already held" and report a failure for something that worked.

#### When things break

- **The bridge drops while a request is in flight.** On the requester, the file
  stays `.sent`. When the bridge reconnects (`conjoin`'s reconnect loop), the main
  thread **resends every `.sent` request that has not expired**, and the target
  answers from its idempotency record. A `.sent` past its `expires_at` is never
  resent, whether or not its CLI is still alive. If the CLI's timeout passes first, it says
  "sent, outcome unknown" (exit 3). On the target, a bridge that is told to stop
  waits for its in-flight operation to finish and stores the result before
  exiting, bounded by that operation's own limit (at most `RETIRE_WAIT_S` plus a
  margin). A bridge killed outright leaves a `running` record, which the next
  duplicate turns into `interrupted`.
- **The target host is suspended or unreachable.** The requester's watchdog ends
  the link after `recv_timeout`. A request not yet sent fails with "not sent"; one
  already sent reports "outcome unknown". If the host wakes and the link returns
  while the CLI is still waiting, the resend delivers the answer.
- **The target sleeper is asleep.** Each operation behaves as it does locally:
  `wake` launches it, `sleep` answers "already asleep", `retire` retires it at once,
  and `list` shows `ASLEEP`. The target being asleep never blocks a request.
- **The target sleeper is awake and mid-turn.** `retire` asks it to sleep and waits
  up to 60 s on the target, as locally, then fails with the local message. The
  requester's 90 s default covers that wait.
- **A fault on the target while handling a request** (decided by the owner
  2026-12-10, #132, for any fault, receiving the request or running it): the
  record or the audit log fails to read or write, for example `OSError: [Errno
  28] No space left on device`, in the reader (looking the record up, writing
  it, or logging `received`, `refused`, `invalid` or `expired`) or in the
  worker. The request is answered
  `outcome: "failed"`, exit 1, with the exception text, and whether it ran: "It
  was not run" if it had no record or its record was still `queued`, "It was
  started, so its effect may be partial" if `running`, "Whether it ran is not
  known" if the record could not be read. Its record is then stored `done` with
  that answer if it can be written (created, if there was none), so a resend
  gets the same `failed` from the record. A fault on the `invalid` line is the
  exception: an invalid request keeps no record, and a resend is judged
  invalid before any record is looked up, so that `failed` answer is kept in
  memory only (below), and after a restart a resend is answered `invalid`
  again. Two records keep their own answer, as
  for any resend. One already `done` when the fault hit (the fault was in its
  audit line) keeps its stored result, and that is the answer, since every
  resend gets it too. One `queued` or `running` in another live bridge process
  (a resend here hit the fault, say reading it) is left to that process, which
  answers it, and this bridge watches it as for any such resend; a `failed`
  stored over it would disagree with the answer that process then writes. The
  fault is put on the peer record's note, with whether the record could be
  updated, and logged as a `fault` line if the log can be written. It is never
  treated as "another process holds it": that would leave the request waiting
  for an answer nothing writes, with no trace (#55; CLAUDE.md rule 7). If the
  record could **not** be updated (owner, 2026-12-10, #132), the bridge process
  keeps the `failed` answer **in memory** and gives it to every resend it
  receives while it lives, ahead of the record, which still says `queued` or
  `running` or cannot be read. After the process exits the memory is gone and
  the record's own rules apply: `running` in a dead process is answered
  `interrupted`; `queued` in a dead process is re-queued, or `expired`; no
  record is a new request. The reader's catch-all for a frame it could not
  handle names a fault on this host, not a version skew, for a sleeper frame;
  with the above it is reached only by a defect.
- **Duplicated on reconnect.** Covered by the idempotency record above.
- **The requesting CLI is killed** before its timeout. Its `.json` or `.sent` file
  stays, but the bridge sends it only until `expires_at` and then renames it
  `.abandoned` (see "Every request expires"). It never fires after the timeout the
  person chose.
- **A second operation while one is running.** It waits on the target's queue
  while the link is attached (R6). While the link is reconnecting or stopped, it
  fails at once on the requester (spool step 1), naming the state.
- **Issue [#34](https://github.com/Monkopedia/spanreed/issues/34)**, built in #120:
  mail to a peer's mirrored agents queues while `conjoin` is reconnecting and is
  refused once no `conjoin` for that host runs. Management never resolves through
  the registry: the target looks the sleeper up by name in its own records, so #34
  doesn't change any operation here. While the link is reconnecting or stopped, a
  remote sleeper can't be managed (by design, see "Which link state counts as
  down"), even though its mail queues while reconnecting. After a
  remote `create`, the new sleeper is addressable here as soon as the result
  arrives, because of the registry frame sent ahead of it, and from then on its
  mail follows the same rule as every other mirrored agent.

#### Validation on receipt

**The target trusts nothing the requester checked.** The requester may be older,
newer or modified, and it skips argparse's checks entirely, since only `args`
crosses the pipe. Every check is therefore made in the function both paths call
(`sleeper_ops.py`), so the local and remote paths share one set. Until #86 stage 1
the permission mode was checked only by argparse's `choices=PERMISSION_MODES`
(`cli.py`); argparse still checks it, for its help text, but no longer alone. The
`name` given to `wake`, `sleep` and `retire` is checked too, since it becomes a
file name and a local command never needed to check it:

- **`request_id`** becomes a file name on both machines, so it is checked like an
  agent id is (#12): exactly 32 lowercase hex characters. A `sleeper-op` with a bad
  id gets **no reply**, since there is no safe name to reply under; it is logged as
  `invalid` and noted on the peer record, and the requester's CLI times out with
  "not answered".
- **`expires_at`** must parse as a UTC timestamp no more than 600 s plus the clock
  allowance (30 s; R9, decision 8) ahead of the target's clock. Missing or out of range is
  `invalid`; passed is `expired`, as above.
- **`op`** must be one the target knows, and **`args`** must have exactly that op's
  fields with the right types; otherwise `outcome: "invalid"` with the reason.
- **`name`** goes through `validate_agent_id`, as locally.
- **`cwd`** must be absolute or start with `~`, checked on the string as received,
  before `~` is expanded; a relative path is refused rather than resolved against
  the bridge's working directory. Then it must be a directory, as locally.
- **`permission_mode`** must be one of `PERMISSION_MODES`, the static list taken
  from `claude --help` (Claude Code 2.1.283) in `sleepers.py`. It is not checked
  against the installed `claude`.
- **`claude_args`** go through `check_claude_args`, the same allowlist as a local
  create, and **`idle_timeout`** through `parse_duration`.
- **`trust`** goes through `trust_folder`, with its home-folder refusal.

Failing any of the checks from `name` on is `outcome: "failed"`, exit 1, with the
message the local command prints. Like every frame, a `sleeper-op` the receiver
cannot model is dropped and noted and never stops the reader (the #55 rule). None
of these checks narrows what a valid create can do (see "What turning it on
grants").

#### Not verified yet (remote management)

None of this has been run between real hosts. Beyond the in-process pipe tests,
the live suite runs the `--host` commands over a real `conjoin` and `ssh` between two
state roots on one machine, on Linux and macOS (findings.md, Tests 19 and 23). To
measure (stage 4):
- **The `PATH` a remote create sees** on each end: what the serve end's ssh-launched
  environment holds on kaladin, adolin and the Mac, and whether the `PATH` recorded
  by `remote-access on` finds `claude` from there.
- **What happens to the serve end when ssh drops.** The design assumes the serve
  process sees EOF and can finish an in-flight operation before exiting. Whether
  sshd sends it `SIGHUP` first, and how long it then has, is unmeasured.
- **`--trust` from a bridge process.** It writes the target user's
  `~/.claude.json`. Expected to behave as locally, since it is the same user and the
  same file, but not run.
- **A remote wake through the serve end on a `KillUserProcesses=yes` host.** The same
  open item as for mail-triggered wakes ("Not verified yet" above).
- **The registry-before-result ordering** making a new remote sleeper addressable
  the moment `create --host` returns.
- **An older peer ignoring `features` in `hello`.** Read from the code, not tested
  against an actually-older binary.
- **macOS as the target** between real hosts. The live suite's simulated pair (two state
  roots on one machine, `ssh` to a local `sshd`) passes on a macOS runner, `--host` included
  (findings.md, Test 23).

### Adopting a running agent

**Status: designed, not built.** Nothing in this section has been run. Facts below that
come from reading the code or looking at this machine say so. Anything that needs a
measurement is under "Not verified yet (adoption)". What was observed on this machine
is in [findings.md](findings.md#observations-for-adopting-a-running-agent-2026-11-25),
not here. The points the request does not settle are A1–A15 in
[open-questions.md](open-questions.md#adopting-a-running-agent-as-a-sleeper-designed-not-built).
The owner answered them on 2026-12-10 (PR #129 comments). This section describes the
design as answered, and names the question each choice comes from.

**The request.** The owner's request of 2026-11-25, as main-coordinator relayed it.
It is a relay, not a comment from his own account:

> let 'spanreed sleeper create' ADOPT an existing running agent seamlessly, so the
> fleet can move idle repo agents to sleepers and free their RAM for builds. Two gaps
> today: (1) create always mints a new session UUID, so add an option to supply an
> EXISTING session id, so the first wake uses '--resume <id>' rather than
> '--session-id' and the agent keeps its conversation; (2) the agent_id is always
> agent-<name>, so add a way to keep the existing id (e.g. agent-eac78acd for hauler),
> so its inbox, cursor and every address that already points at it keep working.
> Today's only workaround is --name eac78acd, which makes the display name the hex.
> Also think through the handover: the existing live session must exit cleanly before
> the sleeper takes over the same session id, with no window where both run or mail is
> missed (does it adopt the existing inbox cursor?). Pilot targets once it lands:
> hauler, sdbus-kotlin, lsp-kotlin.

The request asks for three things: the conversation is kept (the first wake resumes it),
the bus id is kept and the display name is not the hex, and the handover has no double
run and no missed mail. The design meets no double run only on a condition ("What is
guaranteed", under "The handover"). The rest is the author's design, as the owner's answers shaped
it. In particular, **the owner stops the agent himself and then runs `create`**, and
`create` refuses while the session is live (A1). `create` never ends a session.

**The pilots** (hauler, sdbus-kotlin, lsp-kotlin) are listed with their ids and cwds in
[findings.md](findings.md#observations-for-adopting-a-running-agent-2026-11-25). What
matters for the design: all three have an id derived from their cwd, and all three run
interactively in panes of the owner's own `claude` tmux session.

#### What already works

- **The runner already resumes any conversation it finds.** It passes `--resume` whenever
  `find_transcript(session_id)` finds a transcript, and `--session-id` only when it finds
  none (`sleeper_runner.run`). So gap (1) needs only `create` to accept an existing id.
  The runner does not change.
- **Keeping the id keeps the inbox and every address.** The inbox is
  `inboxes/<agent_id>.jsonl`, and every address resolves to that id: `agent-eac78acd`,
  the name `hauler`, and `agent-eac78acd@kaladin` as peers mirror it.
- **There is no cursor to adopt.** `cursors/` is written only by Codex workers and
  `conjoin` bridges (`codex_worker.py`, `bridge.py`). A Claude session keeps no cursor:
  its Monitor is `tail -n 0`, and the only record of what it received is its transcript.
  The transcript is what the read-check ("What counts as read") already reads, so adoption
  takes its starting point from there. `cursors/` is not touched.

#### The command

```
spanreed sleeper create --name N --cwd DIR --session-id UUID [--agent-id ID] --permission-mode MODE [--model M] [--idle-timeout 15m] [--trust] [-- CLAUDE_ARGS...]
```

This is a plain `create` with two more flags (A3).

- **`--session-id UUID`** adopts that conversation. Its transcript must exist and be
  readable in the known record shape, because the read-check is what makes adoption
  lossless, and a transcript the check cannot read would make every line unread. Its
  `cwd` must also match `--cwd`: the `cwd` of the transcript's first record of known
  shape must equal the resolved `--cwd`. That is the directory the conversation was
  started in, which is where Claude Code files it, and the runner launches in `--cwd`.
  No other sleeper record may hold the same session id. Like the id, this is checked
  again under the registry lock ("Name and id come apart"), because two creates under
  different names take different sleeper locks.
- **`--agent-id ID`** keeps that bus id. It must pass `validate_agent_id(...,
  qualified_ok=False)`, so it is local and legal. No sleeper record may already hold it;
  that is checked on the record's `agent_id` field, not on its name (see "Name and id
  come apart"). Its registry row, if it has one, must not be live (step 1 of "The
  handover"). Without `--agent-id`, the id is `agent-<name>` as today.
- **`--name`** is required, as on every create. It must not be held by an existing
  sleeper, or as an id or display name by any present agent. The stopped agent's own row
  is stale, so it is not present and does not block its own name. With `--agent-id`,
  the name need not match the id: that is the point (record `hauler`, id
  `agent-eac78acd`).
- **Nothing is copied from the old session.** `--permission-mode` is required, as on
  every create (decision 2). `--model` and `CLAUDE_ARGS` are never read from the
  conversation. `create` prints the model the transcript last ran as a hint, because a
  different `--model` changes the model the conversation continues on.
- **`--host PEER` with `--session-id` or `--agent-id` is refused** in v1 (A11). The
  owner's workflow is to ssh to the agent's own host and adopt it there. `conjoin` then
  mirrors the sleeper to peers, as it does any sleeper.

Everything else is checked exactly as in a plain `create`: the permission mode, the
claude-args allowlist, `--idle-timeout`, `--trust` and its home-folder refusal, and
resolving `claude` and `spanreed` on the caller's `PATH`.

**No `--adopt AGENT` in v1** (A3, narrowed by the owner on 2026-12-10). An earlier draft
had a form that read the id, name, session id and cwd from a running agent's registry
row and Claude Code's `~/.claude/sessions/<pid>.json`. Under A1 the agent has exited
before `create` runs. Claude Code appears to delete that file at exit (findings.md), and
the registry row holds no session id, so there was nothing left to read. A later
version could add it back, for example by storing the session id on the registry row at
session start. That is not designed here.

#### Name and id come apart

Today a sleeper's `agent_id` is always `agent-<name>`, and several sites rely on that
rather than reading the field. An adopted record keeps its old id under a readable name
(record `hauler`, id `agent-eac78acd`). So:

- **The record is still keyed by its name.** The file and lock are `sleepers/<name>.*`,
  and every `spanreed sleeper` subcommand takes the name. That keeps `wake hauler`,
  `attach hauler` and `retire hauler` readable. Keying by the id's suffix instead would
  reproduce the `--name eac78acd` workaround the request rejects.
- **Every lookup from an id to a record reads the `agent_id` field.** That covers
  `StateStore.sleeper_for` (today it strips `agent-` and reads the file of that name),
  `sleeper_ids` (today it lists file names), and `sleeper wake`'s call to
  `wake_if_needed(sleeper_agent_id(name))`. The cost: `sleeper_ids` parses each record
  instead of listing a directory. Records are small, and a fleet has tens, not
  thousands. For a record created before this change, `agent_id` is `agent-<name>`, so
  every answer is unchanged.
- **`create` refuses an id that any record holds**, whatever that record's name. Two
  names can now map to one id: a later `create --name eac78acd` would otherwise mint
  `agent-eac78acd` a second time. The sleeper lock is per name, so two creates under
  different names for one id take different locks and could both pass a check made
  under it. So the check is **repeated under the registry lock**, which every create
  takes, beside a plain create's existing re-check for a live holder: if another record
  now holds the id, `create` refuses before writing its own. The same re-check
  covers the session id: two records holding one session id would mean two
  `claude --resume` of one conversation, answering for two bus ids. At worst both
  creates refuse, which is safe.
- **The woken session must speak as the record's id.** The runner sets
  `SPANREED_AGENT_NAME=<name>`, and the identity rules then mint `agent-<name>`. For an
  adopted record that would be `agent-hauler`, a different agent with an empty inbox.
  So (A7) the runner (`sleeper_runner.py`, where it sets `SPANREED_AGENT_NAME` today)
  also sets `SPANREED_AGENT_ID=<record.agent_id>`. It is validated like any id and must
  be unqualified, and it is set on every launch, so a record whose id is `agent-<name>`
  behaves exactly as today. **Two functions mint an id from `SPANREED_AGENT_NAME`, and
  both must read `SPANREED_AGENT_ID` first** (read from the code):
  - `identity.derive_agent_identity` (`identity.py:35`). Reached by the SessionStart
    hook (`_cmd_session_start`), by every MCP tool that asks who it is
    (`mcp_server.py:274`, `291`, `311`, `363`), by `register`'s default
    (`_cmd_register`), and by `_ensure_registered` for the name (all three in `cli.py`).
  - `identity.session_agent_identity` (`identity.py:84`). It returns on
    `SPANREED_AGENT_NAME` itself (precedence 1) before it ever calls
    `derive_agent_identity`, so fixing only the first function leaves this one minting
    `agent-hauler`. It is the CLI's path, through `_self_identity` (`cli.py`): the
    inbox Monitor (`_cmd_inbox_watch`), `send`'s default sender (`_cmd_send`),
    `agent-id`, and the other self-addressed commands (`_cmd_name`, `_cmd_focus`,
    `_cmd_status`). A miss here would point the woken sleeper's Monitor at the wrong
    inbox.

  The implementation PR should route both through one helper and test each entry point
  above in a woken adopted sleeper. Three readers use `SPANREED_AGENT_NAME` as the
  **record key**, not as an id, and stay as they are: `request_sleep`
  (`mcp_server.py:330`), the Monitor's replay (`_replay_sleeper_inbox` in `cli.py`)
  and the turn hooks' `_activity` (`_sleeper_activity` in `cli.py`).

#### The handover

**The owner stops the agent, then runs `create`, and `create` refuses while the session
is live** (A1, shape A). Two other shapes were considered and not chosen: the session
adopting itself with a waiter that takes over when it exits (B), and `create` ending
the live session itself (C). They are recorded under A1 in open-questions.md. Because
ending the session is the owner's step, `create` signals no process, stops no Monitor
and has nothing to undo, so it needs no freeze, abort path or recovery.

1. **Check that nothing is live, under the sleeper lock.** `create` takes the lock and
   refuses, naming what it found, while any of these holds (A9's checks, run at
   adoption):
   - **The id's registry row is live:** its `pid` is running with its `pid_start`. That
     is the session, or another holder of the id, still running. `create` says to stop
     it first.
   - **(a) A process tails this id's inbox file.** A session's Monitor is
     `tail -n 0 -F <inbox>`, so this finds every listening session, however its id was
     minted. It is the one check that does not depend on Claude Code's internal files.
   - **(b) A live pid's `~/.claude/sessions/<pid>.json` names this session id**, with a
     matching `procStart`: the conversation is open somewhere, for example in a
     hand-run `claude --resume`.
   - **(c) For an id derived from a cwd, a live `sessions/<pid>.json` has that cwd**: a
     session there mints the same id.
   - **(d) A live `claude` process holds the conversation's transcript file open**
     (found through `/proc/<pid>/fd`). Only processes running `claude` count, so a
     person's `tail -f`, `less` or editor on the transcript does not block adoption or
     wakes. The refusal names the pid and its command.

   The row holds only the latest pid, and two sessions in one cwd share an id
   (protocol.md), so the row alone cannot show a second session; (a) to (d) are there for
   that. All but (a) are best-effort: (b) and (c) because the file is internal, and (d)
   because a live `claude` was seen holding no transcript open between writes
   (findings.md), so (d) sees a session only while it is writing. Then come the checks
   of "The command" and of a plain create. Then `create` records the **inbox snapshot**
   `S`: the inbox's current length, as the `InboxPosition` that `read_through` already
   uses. Only lines at or before `S` can ever be treated as history ("Where
   `read_through` starts").
2. **Commit, still under the lock.** Compute `read_through` against the transcript and
   `S`. The session has exited, so the transcript is complete. (That a session sharing
   the id cannot still be mid-exit, past checks (a) to (d) but still alive, rests on
   Claude Code's exit order, which is not verified; see "Not verified yet
   (adoption)".) Write the record `asleep`
   at generation 0, with `adopted`. Then, as a plain create does, replace the id's row
   with the sleeper row under the registry lock ("The registry row, and what stays put").
   Release the lock.
3. **Wake at once if any line after `read_through` is unread** (A6), through the
   ordinary wake path: generation 1, `--resume`, in a new tmux session. A sender that
   wakes it first makes this wake a no-op.
4. **Print what happened:** the values used, `S`, `read_through`, the lines that will be
   replayed, the lines treated as history (A5), and any background work left unfinished
   (A13, below).

The lock is held for step 1's checks, one read of the transcript and two record writes.
That is bounded, as a plain create's hold is. Background work is checked before the lock
is taken, because it only produces a warning.

**Background work: warn and list, then continue** (A13). The session has already been
stopped, so background work it launched and never saw complete was probably cut off
with it. `create` does not refuse for it. It lists each one as a warning, in its output,
and goes on. It finds them in the transcript:

- Every background launch writes a `tool_result`: "Async agent launched" for a
  background agent, "Command running in background with ID: …" for a background Bash.
  Every completion comes back as a `<task-notification>` (a `user` record, or a
  `queued_command` attachment) carrying the launch's `<tool-use-id>` and a `<status>`
  (`completed`, `killed`, `failed` or `stopped`). A launch whose `tool_use_id` has no
  matching notification never completed. The pairing was measured by the reviewer of
  #129 on one session's transcript and on the status counts across every project
  (findings.md).
- It reads the adopted transcript and its subagent transcripts
  (`<project>/<session-id>/subagents/agent-*.jsonl`), for work a subagent launched. Each
  unmatched launch is listed with its tool and its command or description, so a person
  can rerun it or tell the agent.
- **Monitor-tool launches are left out.** Most Monitor notifications carry no
  `<tool-use-id>` (19 of 21 on the transcript the reviewer measured), so a Monitor that
  finished would be listed as unfinished. A Monitor ends with its session in any case.

The resumed conversation still holds the unmatched launches. Nothing tells the agent
about them except what a person passes on from the warning.

**Mail between stopping the agent and adopting it** waits in the inbox. Nothing delivers
it: the session and its Monitor are gone, and the sleeper does not exist yet. A send to
the id is accepted and queued (CLI exit 3). A send to the display name is refused while
the row is stale, because names resolve only among present agents (#55); once the record
exists, the name resolves again. Every such line **lies after the high-water mark**,
because the high-water mark is the last line the transcript shows as delivered, and a
stopped session delivers nothing. So each one is unread, and the wake at adoption
(step 3) **replays it**, one line at a time, as every sleeper replay is. Lines that
arrive while `create` runs are after `S`, so they are replayed too, by the same wake or
by the wake their own send triggers once the record exists.

**What is guaranteed.**
- *No double run, on a condition.* `create` refuses while the row is live, while any
  process tails the inbox, while a live session file names the conversation or (for a
  cwd-derived id) its cwd, and while a live `claude` process holds the transcript open. After the
  commit nothing launches Claude except the wake path, which runs A9's session-file and
  open-transcript checks before every launch. A session that registers the id between
  step 1's checks and the row write is caught by a plain create's own re-check under the
  registry lock: the row is live, so `create` refuses before writing the record. **This
  holds when only one session used the id and its registry row was written by
  `session-start`, or when Claude Code drops its session file and its `tail` only after
  its last transcript write and just before its process ends.** `session-start` writes
  the session's own `$CLAUDE_PID`, so an exiting `claude` still reads as live. A row
  last written by `register --pid N` or the MCP `register_agent` tool carries whatever
  pid its caller gave (#39), which can read as stale while `claude` is still exiting;
  for such a row the single-session case is no safer than the two-session one.
  That exit order is not verified. If a second session sharing the id is still alive
  after dropping both, and is not writing its transcript at that moment, every check
  passes, and step 3's wake can launch `claude --resume` while the old process is still
  alive (see "Not verified yet (adoption)").
- *No message goes unseen.* Every inbox line after the high-water mark that the
  transcript does not show as delivered is replayed. A line at or before the high-water
  mark that the session missed while it was awake is history (A5), and `create` lists it.
- *Not covered:* a turn the owner's stop cut off. A message that reached a turn counts as
  read once that turn has a real assistant record, so if stopping the agent ended that
  turn, the message is not replayed. That is decided by when the owner stops the agent,
  not by `create`.

**If `create` is interrupted**, it needs nothing beyond what a plain create already has.
It changes nothing outside spanreed's own files, and its only writes are the record and
the row, in that order, as in a plain create:
- *Before the record is written:* nothing has changed. The flock goes with the process.
  Run it again.
- *Between the record and the row:* the stopped session's stale row is still there.
  `list_agents` already gives any row whose id has a record that record's sleeper state,
  and builds a row for a record that has none, so the sleeper is present, addressable,
  and woken by mail. Only A12's row changes are missing until the row is next written.
- *After the commit, before the wake:* the record is `asleep` with unread mail. It waits
  for the next send or a `sleeper wake`, as any asleep sleeper does.

So there is no signal handler, no handover phase in the record, and no recovery command.

#### Where `read_through` starts

A plain `create` starts at the end of the inbox. An adopted record starts from two
positions:

- **`S`, the inbox snapshot** taken at step 1. It bounds what can be history: nothing
  that arrived after `S` is ever classed as history.
- **The high-water mark (HWM)**: the **last inbox line at or before `S` that the
  adopted session's transcript shows as delivered**, using the existing read-check (the
  three delivered record kinds, each followed by a real turn).

`read_through` is the HWM. Then:

- **Lines after the HWM** follow the ordinary `first_unread_line()` rule: the first wake
  replays every one without a delivered record, and the replay filter skips the ones
  that have one. That includes every line after `S`, and every line that arrived after
  the agent was stopped.
- **Undelivered lines at or before the HWM are history, not replayed** (A5). These are
  mail the live session missed while it was awake, before it was stopped. The usual
  cause is the Monitor's ~3 KB batch cut (findings Test 9), which affects awake agents
  today. Replaying them would also bring back mail from earlier conversations under the
  same id. `create` lists them by line and `msg_id` so they can be forwarded by hand
  (rule 7: visible).
- **No delivery at or before `S`** in a readable transcript (a conversation that has had
  no mail, or one just after `/clear`, which starts a new session id). The HWM would
  then be line 0 and would replay the inbox's whole history. Instead (A4), it starts
  after the last line, at or before `S`, that was **stamped on this host** and whose
  `ts` is earlier than the transcript's first record. Only local lines are compared by
  clock. A line relayed from a peer (its `from_agent` is qualified `name@host`) carries
  the sending machine's `ts` (`bridge.py` copies it), so its clock is never compared; it
  is placed by its position in the file, which is the order it arrived here. Mail older
  than the conversation is history, and mail that arrived during it without being
  delivered is replayed. A local line's `ts` is taken just before it is appended, on the
  same clock as the transcript, so only a clock step on this machine can misplace it.
- **Compaction** can cut the last delivered records out of the chain, exactly as in
  #88. The HWM then falls back to an earlier line, and the lines between are replayed
  once. That is the safe direction.
- **A rewritten inbox** is handled as it is now: `scan_inbox` detects it and starts over
  from line 1, which can cause duplicates but no loss.
- **When it is computed:** once, at step 2, under the lock, against the stopped
  session's complete transcript and `S`. A transcript that is unreadable at validation
  refuses the adoption.

#### The registry row, and what stays put

At step 2 the stopped session's row is **replaced** by the sleeper row: `pid` 0,
`pid_start` −1, the same `agent_id` and `working_dir`, and the display name from the
record. Focus is carried over, because it describes the conversation that goes on, and
status is cleared, as on any re-registration (A12). The inbox file, every address, and
every peer's mirror of the id are unchanged. Peers see the same id with an `asleep`
marker at the next registry sync. `cursors/` is not touched.

**Two hazards that adoption makes likely.** Both exist for any sleeper today, but they
are hard to reach when the sleeper's id is `agent-<name>`:

- **A new session in the same directory takes the sleeper's id.** All three pilots have
  ids derived from their cwd. Anyone who runs `claude` in `~/git/hauler` afterwards
  mints `agent-eac78acd`, and the SessionStart hook's upsert (#16) puts that session's
  pid on the sleeper's row. Its Monitor then tails the sleeper's inbox, mail wakes the
  sleeper as well, and two conversations answer the same message. So (A8)
  `session-start` and `inbox-watch` in a session without `SPANREED_SLEEPER` refuse an id
  that a local sleeper record holds. The session stays off the bus, and its context says
  why and how to join under another name (`SPANREED_AGENT_NAME`).
- **A hand-run `claude --resume <id>`** of the adopted conversation, while the sleeper
  sleeps, gives two Claude processes on one conversation once mail wakes the sleeper.
  Owners are used to resuming these agents by hand. So (A9), before every launch, the
  wake also refuses when any live pid's `~/.claude/sessions/<pid>.json` names the
  record's session id, with a matching `procStart`, or when any live `claude` process
  holds the conversation's transcript file open (named by pid in the refusal). This applies to every sleeper, works on a
  best-effort basis (the file is internal, and a transcript is held open only while it
  is written), and is never the only guard. Adoption runs the same checks at step 1 of
  "The handover", along with the inbox-listener check,
  so a second session that is **already running** when the agent is adopted is refused
  there; A8 covers only sessions that start later.

#### What changes for the adopted agent

- **Its environment becomes the sleeper allowlist** ("Environment"). Anything its
  shell gave it is gone, and in particular `SSH_AUTH_SOCK`. A repo agent that pushed
  over ssh can no longer push from inside the sleeper. This is accepted for the pilots,
  after checking whether they push over ssh (A10).
- **Its permission mode is the one given at create**, on every resume, whatever the
  conversation ran with before.
- **Its old pane** is left as the owner left it when he stopped the agent. The agent
  lives on in a `spanreed-<name>-<generation>` tmux session, which `sleeper attach`
  finds.
- **From its first wake on, it sleeps when idle**, like any sleeper.
- **Undoing it:** `retire` the sleeper, then run `claude --resume <session-id>` by hand
  in its cwd. For an id derived from the cwd, the resumed session mints the same id
  again. For an id from `SPANREED_AGENT_NAME`, set the variable first.

#### What adopting grants

Nothing a plain `create` doesn't already grant. The creator still chooses the permission
mode, the claude-args allowlist still applies, and `--trust` still refuses the home
folder, all as in a plain create. Adopting a conversation that ran under
`bypassPermissions` as an `acceptEdits` sleeper narrows its permissions, and the reverse
widens them. Either way that is the creator's choice, as for any create. Reading a
transcript and claiming a bus id need nothing more than running as the user, which can
already `register --agent-id` any id. The ids and names that are already held are
protected only from accidents, by the #80 refusals above. `create` never ends or signals
another agent's session: stopping the agent is the owner's step (A1).

#### Compatibility

- **Existing records need no migration.** Their `agent_id` is `agent-<name>`, so lookups
  by the field give today's answers. The new record field (`adopted`, below) is
  optional, and records without it read as not adopted.
- **An older spanreed on the same host breaks an adopted sleeper.** It derives the id
  from the name. As a sender it does not wake the sleeper, because its `sleeper_for`
  looks for `eac78acd.json`. As a runner it launches with only `SPANREED_AGENT_NAME`, so
  the woken session registers as `agent-hauler`. Its `prune` drops the pid-0 row, which
  a newer `list` rebuilds from the record. Every spanreed on the host must be upgraded
  before anything is adopted. This is stronger than the existing rule, which only costs
  sleepers their listing.
- **An older binary rewriting the record** (an older runner) drops `adopted`. That field
  is informational, so nothing breaks.
- **Peers** see an unchanged row format.

The record gains one optional field: `adopted`, which holds `at`, `from_pid` and
`from_pid_start` (the id's row before adoption, if it had one), `inbox_snapshot` (`S`),
and `read_through_basis` (`transcript` or `conversation_start`). It records where the
agent came from and why it starts reading where it does. `sleeper list` shows it.

#### Not verified yet (adoption)

Nothing here has been built or run. To measure in the implementation PR:
- **`claude --resume <id>` on a conversation last run interactively**, without
  `--session-id`, in the owner's own tmux and not spanreed's, and compacted many times.
  Test 6 measured only a conversation that spanreed started with `--session-id`.
- **Resume with a different `--permission-mode`** from the one the conversation last
  ran with. Test 6 passed the same mode again.
- **Whether `--resume <id>` needs the original cwd.** The `cwd` check assumes it does.
- **The order of Claude Code's exit**: when it removes its `sessions/<pid>.json`, ends
  its Monitors and writes its transcript's last records, relative to the process
  ending. The row check sees an exiting pid as alive, but the row holds only the latest
  pid. A second session sharing the id (two sessions in one cwd) that has already
  dropped its `tail` and its session file, but whose process is still alive, would pass
  checks (a) to (c), and (d) too unless it is writing at that moment. **The real
  consequence is a double run:** step 3 wakes the sleeper at once, A9's checks before
  that launch pass for the same reasons, and `claude --resume` starts while the old
  process is still alive. The minor consequence is that step 2 reads a transcript that
  is not yet complete, which only lowers the high-water mark (duplicate replays, no
  loss). If the measurement shows that order, closing the gap is a design question for
  the owner.
- **Whether Claude Code ends its Monitors' `tail` when it exits.** If a `tail` outlives
  its session, check (a) refuses every adoption of that id until it is killed (safe,
  but in the way).
- **Whether a background shell outlives Claude's exit.** If it does, A13's warning that
  the work was "probably cut off" is wrong for it, and it may still be running.
- **`~/.claude/sessions/<pid>.json`**, which checks (b) and (c) read: whether its
  `sessionId` follows `/clear` and `/resume`, and whether its `cwd` is the start
  directory (the one the id was minted from) or follows the session. Check (c) assumes
  the start directory. That the file is removed at exit is inferred, not observed at an
  exit (findings.md).
- **The background-work pairing of A13**: whether every kind of background work (a
  background Bash, a background agent, work a subagent launches) writes a launch record
  and a `<task-notification>` with a matching `<tool-use-id>`, and whether a launch that
  dies with its process ever gets one. Measured so far on one coordinator transcript,
  and the notification statuses across every project.
- **What `claude --resume` does when the conversation is already open in another
  process.** `claude --help` (2.1.283) says only that `--bg --resume` "starts a copy and
  says so when the session is already running".
- **Resuming a transcript as large as a pilot's**, in launch time and memory. That is
  the RAM this feature exists to free.

### Commands

```
spanreed sleeper create --name X --cwd DIR --permission-mode MODE [--model M] [--idle-timeout 15m] [--trust] [-- CLAUDE_ARGS...]
spanreed sleeper create --name X --cwd DIR --session-id UUID [--agent-id ID] --permission-mode MODE [...]   # adopt a stopped agent; designed, not built
spanreed sleeper list
spanreed sleeper attach X     # tmux attach to the current session-name generation
spanreed sleeper wake X       # by hand; the same path a message takes
spanreed sleeper sleep X      # by hand; the same as request_sleep
spanreed sleeper retire X     # exits it if awake, deletes the record, removes the row
```

With `--host PEER`, `create`, `list`, `wake`, `sleep` and `retire` run on a
conjoined peer instead (built, not yet run between real hosts; see "Managing a peer's
sleepers over `conjoin`"). `attach --host` prints the command to run on the peer.

`create` refuses a name already held by a live agent or an existing sleeper (the
same rule as #80). "Held" covers a present agent's **display name** as well as its
id, since a send by name would otherwise be ambiguous between them. `retire` leaves
the inbox file in place as history. Mail addressed to a retired sleeper is refused,
like mail to any unknown agent.

Settled while building stage 1 (the author's calls, listed for the owner to see):
- **`create` launches nothing.** The sleeper starts `asleep`; the first mail, or
  `sleeper wake`, is its first launch (with `--session-id`).
- **`--permission-mode` is required**, and must be one `claude --help` lists
  (checked at create, since a typo would otherwise fail every wake). Leaving it
  optional was considered and dropped in the review of PR #89: with no flag,
  each launch takes whatever Claude Code's settings say at that moment, so the
  mode would not be "kept" (decision 2), and resume without the flag was never
  measured.
- **An asleep sleeper's row carries `pid` 0 and `pid_start` -1**, which no
  process has (see "Compatibility").
- **`retire` refuses an awake or sleeping sleeper** until stage 3 can end one.
- **Extra `claude` arguments, after `--`, are fixed at create and passed verbatim
  on every launch**, after spanreed's own: the first `--session-id` launch and
  each `--resume`. This is the owner's feature request (2026-11-17): a tool
  managing sleepers gives each its own MCP servers or system-prompt text
  (`--mcp-config`, `--append-system-prompt-file`) without writing files into the
  sleeper's directory, which may be someone's git worktree. The workaround it
  replaces, a wrapper named `claude` first on PATH, left the wrapper's folder on
  the sleeper's PATH for everything it ran. **Only an allowlist of flags is
  accepted** (the owner's decision, 2026-11-17, after the review of PR #100
  showed a denylist let `--allowedTools`, `--add-dir`, `--settings` and
  `--allow-dangerously-skip-permissions` through): `--mcp-config`,
  `--strict-mcp-config`, `--append-system-prompt[-file]`, `--system-prompt`,
  `--disallowed-tools`, `--effort`, `--fallback-model`, `--verbose`,
  `--debug-file`, `--name`. Nothing on it can widen a sleeper's permissions past
  the mode fixed at create (decision 2), change which conversation it resumes,
  or make it non-interactive; a bare word, which `claude` would read as a first
  prompt, is refused too. A flag Claude Code adds later is refused until it is
  added deliberately. **Arguments are not rewritten** (the author's call): a
  relative path resolves against `--cwd`, so absolute paths are the safe
  choice. They are stored in
  the record as `claude_args`, shown by `create` and `sleeper list`.
- **`--model` is fixed at create and passed on every launch**, like the permission
  mode. Without it a sleeper gets the model in Claude Code's settings, which need
  not be the one the owner's own sessions run (they pass `--model`).

**A folder Claude Code has never trusted: `create --trust`, and warnings.** The
first launch in such a directory stops at Claude Code's "do you trust this
folder?" dialog (measured, findings Test 12). A woken sleeper sitting at that
dialog never takes a turn and never sleeps. *The owner's decision* (2026-11-14,
asked "Could we have a flag that approves?", then "Sure" to this design):

- **`create --trust`** marks the folder trusted the way accepting the dialog
  does: it sets `projects.<cwd>.hasTrustDialogAccepted` in Claude Code's state
  file (`~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`) and reads it back.
  It runs after every check that can refuse the create (a duplicate name, a name
  a running agent holds) and before the record is written, so a refused create
  trusts nothing and a failed grant creates nothing (#148). Claude Code has no
  flag of its own for this; its dialog is skipped only in `-p` mode.
- **The home folder and anything above it are refused.** Trust is inherited, so
  a grant there would cover nearly everything, and Claude Code itself never saves
  home-folder trust (review of PR #93). Use a project folder.
- **Running sessions rewrite that file, and nothing locks it against them.** The
  write sets the one key on a fresh read and replaces the file only if its inode,
  size, mtime and ctime are unchanged since, retrying up to 5 times. That narrows
  the window without closing it: a session write landing between the last check
  and the rename is lost (the review of PR #93 measured 2 of 3,383 against a
  1 kHz writer; the file was never damaged).
- **A symlinked state file is written through**, next to its real target, so a
  dotfile manager's link stays a link. Non-ASCII is kept as-is, so unrelated
  bytes round-trip unchanged.
- **Without `--trust`**, `create` and `sleeper list` warn when the folder is not
  trusted, and the runner sets `needs_input` at a launch into one, since nobody
  sees a detached pane. Trust is inherited from parent folders **up to the
  enclosing git repository's root, not past it** (measured, findings Test 14),
  and the check follows exactly that.
- **The file is Claude Code's internal format**, so this fails toward "not
  trusted". An unreadable file reads as unknown, with its own warning, and the
  worst case of any failure is the dialog, exactly as without `--trust`.
- Driving the dialog itself from the runner was considered and declined: it
  depends on the dialog's wording and choice order, which any release can change.

### Compatibility

The `asleep`/`awake`/`sleeping` marker on a registry row is a **new field** with a default, and peers mirror it as-is,
not a new `status` value; an older spanreed rejects any `status` it doesn't
recognize when it reads the registry. `Agent` is a default pydantic model, so an
older binary ignores the new field when reading.

Older binaries still hurt sleepers in two ways:
- An older binary decides liveness by pid, so sleepers disappear from its `list`
  while asleep, and it treats mail to one as queued for a stopped session. That
  depends on the row's `pid_start` being **`-1`**, which no process has. An older
  binary reads pid 0 as alive (`kill(0, 0)` signals its own process group), and
  with `pid_start: null` it would trust that: it would list an asleep sleeper as
  LIVE and tell senders "Delivered", the #55 failure (measured in the review of
  PR #89). With `-1` it sees a start time that does not match and reads the row
  as stale.
- **An older binary that rewrites the registry on the same host** (`set_status`,
  `prune`) **drops the marker or prunes the row.**

The sleeper record is unaffected, so the row is restored at the next wake or
`list`. But every host needs the new version.

### Not verified yet

Measured in Test 6: starting with `--session-id`, `/exit` and its confirmation
dialog, resume restoring the conversation, resume keeping the permission mode when
it is passed again, and the Monitor restarting on resume. Everything below is
assumed until measured, and the implementation PR has to measure it:
- ~~`UserPromptSubmit` firing for turns the inbox Monitor starts~~: **measured,
  it does** (Test 7). So do `Stop` with the Monitor running, and an `idle_prompt`
  notification 60 s after `Stop`.
- **A `Notification` of type `permission_prompt` reaching a plugin hook.**
- ~~Waking on mail, end to end~~: **measured, it works** (findings Test 12). A
  message woke an asleep sleeper, the Monitor replayed it, Claude answered; a
  SIGTERM put it to sleep with `read_through` moved past it; two messages sent
  while asleep woke it again with `--resume`, arrived as two separate events at
  the 3 s replay pace, and Claude still had the earlier conversation.
- **SessionStart `source: "resume"` re-registering the row.** The `resume` matcher
  exists in `hooks.json`, but Test 6 didn't check the registry after the resume.
- **`tmux new-session -d` from an ssh-launched serve end outliving the ssh
  session:** **measured, it does** on kaladin and adolin (findings Test 10), where
  `KillUserProcesses` is off. But a tmux **server** that an ssh-launched wake
  starts stays in the ssh login's scope, so on a host with
  `KillUserProcesses=yes` it would die with the session. **Open, the owner's
  call:** start tmux via `systemd-run --user --scope` to rule that out
  everywhere.
- **A failed wake from a fresh launch.** Measured in the review of PR #84: a
  session that stays up through an expired login or a rate limit answers every
  turn with synthetic error records. Not measured: what a *fresh* `claude
  --resume` does when the login is already expired. It may exit, or show a login
  prompt; the runner has to handle both.
- ~~A session ended by SIGTERM or SIGKILL resuming cleanly~~: **measured, it
  does** (findings Test 8), at idle. Still open: a signal sent **mid-turn or
  mid-write**, or with an `enqueue` pending.
- ~~The transcript being complete after a signal~~: **measured complete** after
  SIGINT, SIGTERM and SIGKILL at idle (Test 8). The negative control the
  implementation needs is unchanged: a transcript holding only the `enqueue` for M
  must report M unread.
- ~~A replaying Monitor reader~~: **measured, it delivers** (findings Test 9).
  Lines that arrive close together are batched, and a batch is cut off at ~3 KB;
  see "Waking". Still open: how wide the batching window is, so the replay pacing
  can be chosen.
- ~~Background work other than the Monitor~~: **measured** (Test 11). The `Stop`
  hook's `background_tasks` lists it; task hooks don't fire. ~~In a resumed
  session~~: **measured, it does too** (Test 13), and it kept a sleeper awake past
  its idle timeout until `sleeper sleep` stopped it.
- ~~`Stop` and `UserPromptSubmit` firing in a resumed session~~: **measured, they
  do** (Test 13).
- **A Monitor event queued behind the final turn** starting its own turn within the
  quiet period after `request_sleep`. If it doesn't, step 4 still catches the
  message; this only decides whether a sleep is skipped or happens.
- ~~How a resume behaves when mail arrived while the session was down~~:
  **measured** (Test 9). With `tail -n 0` it's never delivered; started mid-file,
  it is.
- **The `/exit` confirmation dialog** keeping its current wording and default across
  Claude Code versions. The runner must check that Claude actually exited, not trust
  the keys it sent.
- **The tmux session teardown window:** measured in the review of PR #84, which is
  why session names include `generation`. Not yet measured with that fix in place.
- **An expired login makes every wake on that machine fail at once.** Every
  sleeper shares the one Claude Code login, and mail piles up behind all of them.
  The design cannot fix this, since logging in needs a human. It can make it loud
  and early:
  - each failed wake records the reason and sets `needs_input`;
  - `sleeper list` groups wake failures by reason, so "12 sleepers, one cause" reads
    as one problem;
  - while a sleeper is awake, the runner watches for Claude Code's "login expires in
    N day(s)" warning and reports it before it starts failing wakes. That warning
    is visible on screen (Test 6), but whether a hook or a file exposes it isn't
    known yet.
- **macOS** beyond the live suite. A sleeper that wakes on mail, replies, sleeps and resumes
  passes on a GitHub macOS runner (findings.md, Test 23); nothing else here has been run on
  macOS. One point is not an open question:
  the lock is `fcntl.flock`, the system call. macOS has it, and spanreed's registry
  lock already depends on it there. The `flock` **command-line tool** isn't on
  macOS, and nothing here uses it.


- **Typing into a resumed session.** In Test 8 the first prompt sent with
  `send-keys … Enter` to each resumed session was left unsubmitted. The design no
  longer types prompts on wake, since the Monitor delivers. But anything that does
  type must check the input was actually submitted.

## Cross-host: the SSH bus-bridge

Single-host spanreed coordinates through a shared local filesystem with no daemon. Cross-host can't share that filesystem safely (`flock` and append-atomicity don't hold over network FS) and the PID-based liveness model is local by definition. Rather than introduce a network broker or a shared mount, we **bridge two independent local buses over a persistent SSH duplex pipe**. SSH gives us authenticated, encrypted transport for free and makes "you can reach the box" the authorization model — which matches the single-user trust assumption exactly.

### Shape

A symmetric **bridge process** runs on each machine, connected by one long-lived SSH connection. One side initiates:

```
hostA:  spanreed conjoin hostB
            └─ ssh hostB <abs-path>/spanreed conjoin --serve
               (the ssh child's stdin/stdout IS the duplex pipe)
```

Both ends run identical bridge logic. `connect` owns the SSH process and the reconnect loop; `serve` speaks the pipe over its own stdin/stdout. This is the `git`-over-SSH / `rsync --server` pattern. The bridge is dedicated infrastructure — it is *not* a Claude session and never wakes one on a timer.

### Registry sync: push *and* pull

The bridge advertises its own host's live agents on a timer, and separately **asks** the peer to advertise (`registry-request`) until a snapshot actually arrives. Two halves, deliberately, because the push half alone cannot detect its own failure.

Issue #55 is the failure it could not detect. In the reported topology the initiator's agents propagated to the peer and the peer's never came back; since `_resolve_recipient` validates against the *local* registry, the initiator could address nobody on the peer. Message transport was unaffected in both directions, so the only symptom was `'<id>@<host>' is not a registered agent_id` — which reads as "that agent doesn't exist".

The design response is not a patch to whichever push went missing; it is that **no side should depend on the other side's timer for state it needs.** Three properties follow, and each closes a way the old design could go quiet:

- **A side that has not been told asks.** The pull re-fires on every sync tick while `last_registry_at` is null, so a snapshot lost to a race, a dropped frame, or a peer that simply never pushed is recovered on the next tick rather than never.
- **Every silent drop became a recorded one.** A registry frame arriving before the handshake used to vanish into an `if peer_host is not None` with no else. A frame this version could not model used to raise out of the reader thread, killing it — after which the bridge kept forwarding mail from its main thread while ingesting nothing, which is precisely "healthy bridge, no sync". Both now write a `note` on the peer record and carry on.
- **An empty answer is distinguishable from no answer.** The `registry` frame carries the counts behind its list (`local_rows`, `stale_local_rows`), so a peer advertising zero agents says so *and* says whether it has rows that failed its own liveness check. "The peer has nothing live" and "the peer never spoke" are different faults on different machines.

**Why not have the initiator pull once at handshake and be done?** Because a one-shot pull has the same blind spot as a one-shot push: it cannot tell a peer that answered with nothing from a peer that did not answer, and it has no second chance if the answer is lost. The cost of re-asking is one line on a pipe that is already sending a keepalive at the same cadence.

### Bridge state is on disk, because the failure was invisible

Each bridge writes `peers/<host>.json` — attached-at, last frame, last registry sync and its size, counts of syncs and requests, detach time, and a free-form note. Schema and semantics in [`protocol.md`](protocol.md#peershostjson--peer-records).

This exists for a stated reason: the reported bug was diagnosable only from state that nothing printed, on a machine the owner could not attach a debugger to. `spanreed list` and the `list_peers` MCP tool now render these records in full, in words, with the remedy named — so the whole diagnosis fits in one pasted terminal buffer. That is the visibility-over-hiding principle applied to the bridge, and it resolves the "`@host` UX in `list_agents`" open question.

Link liveness reuses the agent liveness model exactly (bridge PID alive + start-time match), so a link's state can never disagree with the state of the mirrored entries that bridge owns. A link is in one of three states: **attached** (the bridge process runs and its link is up), **reconnecting** (a `conjoin` runs but its link dropped and it is retrying; `detached_at` is set and the pid is alive), and **stopped** (no bridge process for that host runs, or its `conjoin` has begun a clean exit: `stopping_at` is written before the exit clears any mirrored row, so a pid that lives on for the last few milliseconds never reads as reconnecting). A serve end is never reconnecting: its process ends with its link. Records are **kept** after teardown with `detached_at` set: "a bridge was here and died" is a diagnosis, and deleting the file would make it read as "no bridge was ever configured".

### The core trick: reuse inboxes as the outbound queue

The bridge **mirrors the peer's live agents into the local registry**, qualified by host (`agent-X@hostB`) and owned by the bridge's own PID. That PID is the bridge **process**, not one connection: on the connect end it is `conjoin` itself, whose reconnect loop outlives every dropped link. Both self-set presence fields cross the bridge: a mirrored entry carries the remote agent's `focus` *and* its `status`, so the "who needs a human" scan over `list_agents` (`status ∈ {needs_input, blocked}`) sees remote agents exactly as it sees local ones. Everything else falls out of the existing primitives with no MCP changes:

- A local agent sends to `agent-X@hostB` → ordinary `send_message` → lands in `inboxes/agent-X@hostB.jsonl` locally.
- The bridge tails every `*@hostB` inbox and forwards new lines over the pipe.
- On hostB, the bridge appends the message to the *real* local `inboxes/agent-X.jsonl`. hostB's agent-X monitor (`tail -F`) fires exactly as for a local message.

Replies are symmetric: agent-X replies to `agent-Y@hostA`, which lands in hostB's `inboxes/agent-Y@hostA.jsonl`, which hostB's bridge tails and forwards back. Purely-local traffic never touches the bridge (it lands in bare inboxes, not `*@peer` ones).

### Identity rewriting

Global identity is `agent-X@homehost`; on its home host the agent is the bare `agent-X`, on a foreign host it's `agent-X@home`. The **sending** bridge rewrites addresses into the *receiver's* namespace before putting a frame on the pipe (`to` = bare local id on the receiver; `from` = qualified with the sender's host), so the receiving bridge just appends. See `protocol.md` for the exact rules.

### Properties that fall out for free

- **No cross-host heartbeat.** Remote-agent liveness is just "present in the peer's latest registry snapshot," which the peer computes with the local PID + start-time check. The snapshot's *age* is recorded on the peer record, so a caller can see how old that evidence is rather than assuming it is current. The bridge process's PID backs the mirrored entries. On the connect end that is `conjoin`, so the remote agents stay in `list_agents` while it reconnects and vanish when it exits or dies; on the serve end, whose process ends with its link, they vanish with the link.
- **Store-and-forward across disconnects, while `conjoin` runs.** The rule, decided by the owner on 2026-11-25 ([#34](https://github.com/Monkopedia/spanreed/issues/34)), turns on whether a `conjoin` process for that host is running, not on whether its link is up:
  - **`conjoin` running, link down** (its reconnect loop is retrying): **queue.** The peer's mirrored agents stay addressable for the life of that `conjoin` process, sends go into the outbound `*@peer` inbox, and the reconnect drains them: the bridge advances its saved cursor (the existing `cursors/` mechanism) only after a confirmed send, so it resumes from that cursor. The delivery verdict says the message is queued because the bridge is reconnecting, and when it last connected. A dropped link does not clear the mirrored rows; `conjoin` clears every row it owns when it exits.
  - **No `conjoin` running for that host** (stopped, crashed or killed): **refuse**, saying no bridge is running to deliver it. A killed `conjoin` never runs its exit, so its rows linger in the registry with a dead owner pid; the resolver refuses an exact `agent-X@peer` address whose row's owner is dead, or whose host's peer record already reads stopped and names that owner (a clean exit marks it just before clearing the rows; a row another live bridge mirrored, such as the `serve` end of a two-way pair sharing the record, still resolves), rather than queuing into an inbox nothing forwards until a `conjoin` to that host is started again ([protocol.md, "Recipient resolution"](protocol.md#recipient-resolution)). That check narrows the stopping window but cannot close it: the sender and `conjoin` are separate processes and no lock spans both, so a `conjoin` that stops between resolution and the append lets the send through. That send is accepted, its verdict says no bridge is running once the stop has marked the record, and the next `conjoin` to that host forwards it ([protocol.md, "Delivery is not resolution"](protocol.md#delivery-is-not-resolution)).

### Launch and prerequisites (empirically settled)

- `spanreed` must be installed on each bridged host.
- The remote `spanreed` is invoked by **absolute path**, because a non-interactive SSH command gets a stripped `$PATH` (`~/.local/bin` is typically added in `.zshrc`, which login/non-interactive shells don't source). The `connect` side discovers the path once via an interactive-shell probe — `ssh host 'zsh -ic "command -v spanreed"'` returns the bare path cleanly — then launches `serve` by that path.
- **Key-based (non-interactive) auth is required**: the bridge re-establishes itself without a human present, so it can't answer a password prompt.

### Reconnect

`spanreed conjoin <host>` is a long-lived **foreground** command. When the pipe drops it re-establishes it with exponential backoff + jitter (a connection that stays up long enough resets the backoff). A dead pipe is detected three ways: EOF on the SSH child, SSH keepalive (`ServerAliveInterval`), and a receive-side watchdog (no frame — not even the peer's pings — within `recv_timeout`). A dropped link leaves the mirrored `@peer` entries in place, so they stay addressable and mail for them queues while `conjoin` reconnects ([#34](https://github.com/Monkopedia/spanreed/issues/34)). When `conjoin` itself ends (SIGINT/SIGTERM, or `--max-reconnects` giving up) it clears every mirrored entry it owns and kills the SSH child. The serve end clears its entries at teardown, since its process ends with its link.

Delivery across a drop is **at-least-once**: the outbound cursor advances only after a confirmed send (nothing lost), and delivery dedupes by `msg_id` (nothing double-delivered on resend). **Supervision is deliberately out of scope** — `conjoin` restarts the *pipe*, not itself. If you want it to survive reboots or crashes, wrap it in systemd/launchd/tmux.

### Scope (v1)

Point-to-point: two machines, one direct bridge, launched manually per pair. Transitive/multi-hop routing (B reaching C through A) and auto-discovery of peer hosts are deferred — see `open-questions.md`.
