# Open questions

Things still to test, design, or decide.

## Behavioral / empirical
- **A structural close for boundary prose** (recommended by the review of #56, not taken there): the
  guard in `tests/unit/test_codex_worker.py` is total on the *generator* axis — it walks every
  emitted string in every module of the package — and a **substring blacklist** (`FORBIDDEN`) on the
  *predicate* axis, so a newly-worded sentence making the same claim passes. Five review rounds
  produced five instances, and the last one shipped on a one-word difference (`the` worker vs
  `this` worker). The proposed close: *every emitted string containing `cwd` must be one of an
  approved set of module-level constants, checked by identity of the constant rather than by
  phrase.* That is total in the direction that matters — a new sentence about `--cwd` at a new site
  fails by construction, in any wording — and it reuses the AST walk already written. It was not
  taken during the #56 landing because it relocates prose written for five different audiences
  (model preamble, operator log, bus peer, CLI stderr, CLI `--help`) into one approved set, which is
  a refactor rather than a fix. Worth doing before the next feature adds a sixth audience.
- **An identifier can assert a property, and nothing reads a name as a sentence.** `read-only` was
  cut from `--mode` because it auto-approved inside `--cwd` exactly like every other mode; the
  guarantee was never in the code, it was in the identifier. Four rounds of auditing *prose* never
  reached it. The class to watch: `safe_*`, `validated_*`, `*_only`, and `CONFINED_MODES` itself.
  No guard is proposed — the observation is recorded because the defect is invisible to every
  mechanism this repo has.
- **An intermittent failure in `test_a_child_that_exits_zero_after_the_handshake_is_not_a_success`**
  (2026-09-16). Seen **twice**, both times inside a full `make check`, never under bare `pytest`
  and never in isolation: ~44 full-suite runs, 12 runs of its own module, and 18 runs under
  deliberate CPU contention all passed, and neither failure was captured with its assertion text.
  The test already documents a race with the child's exit and accepts two outcomes for *which*
  side notices first. A third path is the obvious hypothesis and remains unevidenced. What can be
  pointed at in the code rather than guessed: two of its assertions (`EXITED with status 0`, and
  the child's own final line) depend on the output drain having flushed, and `settle()` is a
  bounded wait by construction — so a real race exists there whether or not it caused these two
  failures. **Not fixed**, because a fix written against an unreproduced cause is what #55 taught
  this repo to avoid; recorded so the third occurrence is recognised as the third rather than the
  first.
- **`/reload-plugins` doesn't restart already-running MCP servers.** Reloading the plugin picks up changes to the manifest, hooks, monitors, and `.mcp.json` config, but the MCP server process spawned at session start keeps running on the *old* code. Adding a new MCP tool, renaming a tool, or changing tool signatures all require a full Claude session restart to take effect. Existing tools continue to work because the MCP server reads StateStore state fresh on each call — so behavioral changes to *implementations* of existing tools land on next call, but new tool *registrations* don't surface until restart. Development-workflow gotcha; possibly worth `/feedback` asking for `/reload-plugins` to restart MCP server processes too.
- **Monitor exit-warning UX**: a plugin Monitor shows up as "1 monitor still running" in the status line and triggers a "background work in progress" warning on session exit. There's no documented way to mark a monitor as essential infrastructure that should be quietly ignored on exit (no `essential` / `silent` / `quiet` field; no settings override). For an always-on bus, this gets annoying. Options: file `/feedback` asking Anthropic for the flag, or investigate whether MCP server-initiated notifications can replace Monitor as the wake mechanism (avoids the warning entirely, but unclear if Claude Code wakes on them).
- **Multi-message delivery**: if N messages arrive between Claude's turns, do all N surface or do they coalesce / drop?
- **Mid-typing behavior**: what happens to a notification fired while the human is mid-typing a prompt?
- **Stop hook + `additionalContext`**: could a Stop hook surface "you have pending bus messages" at natural turn boundaries as a complement to the Monitor signal? (Also relevant to agent status: a Stop hook could set `status` to `idle` at turn end, making the `idle`/`working` distinction reliable instead of best-effort — see the "Agent status" section in `architecture.md`. Deferred for v1; the human-need levels work without it.)
- **Long-running reliability**: do monitors stay healthy across hours / days of session uptime? Docs say monitors don't auto-restart on crash — how do we recover?
- **Agent Teams as cautionary signal**: [open issues](https://github.com/anthropics/claude-code/issues/23415) show Anthropic's own multi-agent mailbox has unresolved delivery bugs. Do we inherit them? Where does our design diverge?

## Design

- **MCP tool surface**: final shape of `register`, `send`, `recv`. Acknowledgments? Read receipts? Conversation threading?
- **Codex on the bus** (answered empirically, 2026-09-15, and the answer is *yes*): a separate process can spawn `codex app-server --listen unix://…`, complete the `initialize` + `initialized` handshake over its WebSocket control socket, list threads, **create its own thread, and drive a turn in it to completion** — the model's reply came back on `codex-cli 0.154.0` through `item/agentMessage/delta` and `turn/completed`. So a Codex session can be a real bus peer, woken by inbound mail, not a mailbox. **The limit that is real:** a thread a human has open is `flock`-held by that process for the life of the session, so spanreed must *own* its thread rather than join one. That is the supported shape anyway. **The earlier "not yet" answer was wrong, and so were the eight causes proposed for it** — the hangs were caused by the spike itself: it spawned app-server with an output pipe, set `RUST_LOG=info`, and read that pipe only after the run, so the 64KB buffer filled and blocked the server inside whatever handler was logging. Every retraction and the full record is in `experiments/codex-app-server-spike/README.md`; see also [findings.md](findings.md#test-5-can-a-foreign-process-drive-a-codex-turn-2026-09-15). The **design** that follows from it — lifecycle, the three permission modes, and what `--cwd` does and does not bound — is in [architecture.md](architecture.md#codex-workers).
- **Approval `decision` wire values** (answered 2026-09-16, from the vendored schema): the two generations spell them differently and the code originally sent a value belonging to neither. v1 (`ExecCommandApprovalResponse`, `ApplyPatchApprovalResponse`) uses `ReviewDecision`: `approved` / `approved_for_session` / `approved_mcp_policy_amendment` / `timed_out` / `abort` — there is **no** `decline`, the negative is `abort`. v2 (`CommandExecutionRequestApprovalResponse`, `FileChangeRequestApprovalResponse`) uses `accept` / `acceptForSession` / `decline` / `cancel`. `codex_approvals.wire_decision()` maps method → member, and a test asserts the string `approve` is never emitted. See `experiments/codex-app-server-spike/schema/ServerRequest.json`.

- **`baseInstructions` vs `developerInstructions`** (decided, flagging for review): `architecture.md`
  named both for `--instructions`. The worker sends `developerInstructions`, because
  `baseInstructions` *replaces* Codex's built-in agent prompt — a one-line persona would silently
  strip the model's tool and sandbox guidance. If the owner wanted the replacing kind, this is the
  knob.
- **A Codex worker's log failing mid-run** (decided one half, flagging the other): an unwritable log
  at **startup** is a refusal to start — approvals must be recordable. A log that stops taking
  writes **later** (a full disk, a permission change, an unmounted state root) currently falls back
  to stderr, says loudly that approvals are no longer being recorded durably, counts the failures,
  and the worker **keeps going**. The symmetrical choice would be to stop, as startup does. Left
  running because a worker mid-queue has senders waiting on replies, and stderr on a supervised
  process is usually captured — but if the owner wants the same refusal in both places, this is the
  knob. Pinned by `test_a_log_that_becomes_unwritable_mid_run_keeps_the_line`.
- **Codex `auto` approves sandbox escapes** (**decided** by the owner 2026-12-10, option (b), [#159 comment](https://github.com/Monkopedia/spanreed/pull/159#issuecomment-7605384705), quoted: "An `auto` worker keeps approving escalations and file changes. Correct the approval log line, the preamble and architecture.md so each says plainly that an `auto` worker can leave its sandbox at any sender's request. Change the doctor too, so it no longer claims that approval does not lift the sandbox." The `codex_approvals` docstrings are corrected to match as well; that is the implementer's addition, not part of the decision; measured 2026-12-10, [findings.md Test 18](findings.md#test-18-does-a-real-codex-worker-run-on-the-bus-and-do-the-three-modes-confine-it-2026-12-10)).
  On `codex-cli 0.176.0`, an approved `item/commandExecution/requestApproval` for an escalated
  command, and an approved `item/fileChange/requestApproval`, both ran **outside** `workspaceWrite`.
  Writes landed in `$HOME`. `decide()` approves the first whenever the command's `cwd` is inside
  `--cwd`, and the second always ("params name no path"). So in `auto`, any sender that can talk
  the model into requesting escalation gets an unconfined command. The approval log line "the
  command's effects are bounded by Codex's sandboxPolicy" is false for these requests. The choices
  are: (a) `auto` declines every escalation and every file change outside `--cwd`, which makes
  `auto` mean "the sandbox, with nothing lifted"; (b) keep approving them, and correct the log
  line, the preamble and architecture.md to say an `auto` worker can leave its sandbox on any
  sender's request; (c) something between, such as declining escalations but approving in-`--cwd`
  file changes. Related, and needed for (a) or (c): a file-change request carries `itemId`, and the
  `item/started` notification for that item, which arrives just before it, carries
  `changes[].path`. Containment is therefore possible, and the `ask` prompt could show the
  operator the path. Today the operator sees "(v2 file change; params name no path)".
- **The response to `item/permissions/requestApproval`** (**decided** by the owner 2026-12-10, [#159 comment](https://github.com/Monkopedia/spanreed/pull/159#issuecomment-7605384705): answer with an explicit empty grant, `{"permissions": {}}`; schema-read 2026-12-10, not exercised
  live). 0.176.0's `PermissionsRequestApprovalResponse` is `{"permissions": GrantedPermissionProfile,
  "scope"?, "strictAutoReview"?}`, with no `decision` field. The worker sends `{"decision": "decline"}`, inferred by
  analogy with its siblings (`codex_approvals.py`). A plausible decline is to grant nothing:
  `{"permissions": {}}`. How app-server treats the current invalid answer is not known, so it is not
  known whether this fails closed.
- **`/tmp` is writable in `workspaceWrite`** (**decided** by the owner 2026-12-10, [#159 comment](https://github.com/Monkopedia/spanreed/pull/159#issuecomment-7605384705): leave `/tmp` and `$TMPDIR` writable in the confined modes and say so in architecture.md; *inferred* 2026-12-10 from `thread/start`'s echo:
  `excludeSlashTmp: false`, `excludeTmpdirEnvVar: false`). spanreed sends neither flag, so a
  confined worker can write `/tmp` and `$TMPDIR` as well as `--cwd`. Setting them could break
  tools that need a temp directory.
- **A Codex thread in `systemError`** (raised 2026-12-10 by the review of #160; **decided** by the
  owner 2026-12-10, option (b), [#162 comment](https://github.com/Monkopedia/spanreed/pull/162#issuecomment-7605646031):
  show `blocked` with the reason, and keep the worker running; implemented in #163. See
  architecture.md, "Two
  properties a Claude session does not have"). The
  worker maps only `active` and `idle`. A `thread/status/changed` with `{"type": "systemError"}` is
  logged `(unmapped)` and ignored, so the registry goes on showing `idle` or `working` for a thread
  that has failed. Whether that is fine is not known: what app-server does with the thread next, and
  whether later turns fail with errors that reach the sender, has not been observed. The options are:
  (a) leave it as is, since a failing turn already replies to its sender with the error; (b) map it
  to `blocked`, so `spanreed list` shows the fault; (c) treat it like a dead transport and exit 1.
- **A Codex worker whose `--cwd` disappears**: it refuses every turn, replies to each sender with
  the reason, and stays on the bus, on the theory that the directory may come back (a worktree
  swapped, a mount that dropped). The alternative is to exit, which is what it does when the
  transport dies. Nobody has hit this in practice yet, so the choice is recorded rather than
  defended.
- **Single-sourcing published tool descriptions**: `MCPServer.tool()` accepts `description=`, so a tool's published description could be *sourced from `store.py`'s docstring* rather than restated in `mcp_server.py`'s. Raised by the review of #42 and deferred rather than decided.
  - **Note what is NOT the problem.** An MCP tool's published description already *is* its docstring, byte for byte — verified against `mcp_app.list_tools()`. That is not a gap; it is why #14 was severe, since a wrong docstring is automatically a wrong published description with no step in between at which anyone would notice.
  - **What it fixes.** Not "the two copies disagreeing" — that framing is wrong, and getting it wrong is how #14 stayed live. #14's harm was **asymmetric visibility**: the false copy was the published one (in every agent's context) and the true copy was in `store.py`, which no agent reads. Single-sourcing puts the human editing the docstring in front of the exact bytes the agent receives, so the reader best placed to catch an error finally looks at the published artifact.
  - **What it would fix, and #44 is the case for it.** The two copies that can disagree are `mcp_server.py`'s docstring and `store.py`'s. #44 is exactly that: `store.py:160-170` is right about upsert semantics, `mcp_server.py:58-59` — the published copy — says "replaced (upsert) — same semantics as the underlying store", and `protocol.md:233` agrees with the store. Both Python, one wrong, and had the published text been sourced from the store's docstring #44 could not have been written.
  - **What it does not fix.** `docs/protocol.md` remains a third copy outside Python's reach, so this addresses two of #14's three locations. And a single wrong string is still wrong — it removes the asymmetry, not the falsehood — so it never substitutes for a description guard.
  - **Suggested scope if taken**: the few tools carrying load-bearing semantics (`wait_for_reply`, `register_agent`), not file-wide. Related: #14, #42, #44.
- **`session-start` under an inherited `SPANREED_AGENT_NAME`** ([#123](https://github.com/Monkopedia/spanreed/issues/123)): the `_ensure_registered` stub keeps `getppid()` under the override because child processes inherit it (owner decision on #38, 2026-11-25), but `session-start` records `$CLAUDE_PID` under the same override. A Claude started from inside an override session therefore writes its own pid onto the parent's row at its start. The sleeper runner relies on that write, so it cannot simply be refused. **Recommendation:** accept it at session start and say so beside the `session-start` row in `protocol.md`. A child that inherited the override also resolves as that id and reads its inbox, so its row tracks a Claude that is actually serving the id; the stub runs from any descendant process, Claude or not. Pinned as current behaviour by the `session-start, override set` row of `tests/unit/test_pid_invariant.py`.
- **What reading an inbox does with a torn line** ([#134](https://github.com/Monkopedia/spanreed/issues/134), deferred): `recv_messages` and `wait_for_reply` parse every line as a `Message` and raise `ValidationError` on one that does not parse, without naming the file or line, until someone edits the inbox by hand. #134 fixed only delivery (`protocol.md`, inbox format). The choices: (a) skip the line and report it (a `skipped` count, or a log line naming the file and line number), or (b) raise an error that names the file and line, as the Codex worker's `InboxUnreadable` does. Whichever is chosen, the Codex worker's choice should match it or be exempted on the record. A write-side repair (start a fresh line when the file does not end in a newline) is a separate question that #107 left out of scope.
- **State format**: JSONL append-only? SQLite? File-per-message?
- **Agent identity**: what makes two sessions "the same agent" vs. distinct? Working directory? Manual name? PID?
- **Conversation continuity**: can a message reference a thread, and Claude pick up context from prior messages in it?
- **Self-deregistration on crash**: if a session dies without running the Stop hook, the registry has stale entries. PID-based liveness? TTL? Lease renewal?
- **Where the disposition policy lives** (resolved): the full policy is a single constant (`_DISPOSITION_POLICY` in `cli.py`), embedded once in the SessionStart context and written to `<state_root>/disposition-policy.md`. The inbox Monitor's `description` is a one-liner that points at that file — so the ~400-token policy is no longer re-injected on every monitor event (it was both wasteful and redundant with the SessionStart context). The file is written by **both** `session-start` and `inbox-watch` (the Monitor command): binding its existence to the same mechanism that references it means a live monitor can't point at a missing file regardless of hook ordering or a deleted file. (Note: a box on an old `spanreed` whose plugin/monitor already references the file but whose CLI predates the file-write will still see it missing until the package is upgraded — version-skew, resolves on adoption.) Open sub-question: whether to also slim the SessionStart context to a pointer (currently it still embeds the full policy, since that's a once-per-session cost).
- **Daemon lifecycle**: does the MCP server run per-user as a long-lived daemon (systemd / launchd) or spawn-on-demand from the first plugin connection?
- **Activity-log retention/rotation**: `activity-log.jsonl` is append-only and unbounded. With focus softened to major-task granularity it grows slowly, and `spanreed log --since` bounds *reads* regardless of file size, so rotation is deferred. Revisit if the file gets large (size- or age-based truncation, or a `--prune`).
- **Activity-log cross-host replication**: the log captures local `set_focus`/`set_status` calls only. A conjoined peer's transitions don't appear in the local log (the bridge mirrors remote agents via `sync_remote_agents`, not `set_focus`). Moot for a single host; for a multi-host digest, decide whether the bridge forwards activity records or each host's log is summarized separately.

## Cross-host bridge (in design)

Design lives in [`architecture.md`](architecture.md) (SSH bus-bridge) and [`protocol.md`](protocol.md) (wire-format). Resolved so far:

- **Transport**: persistent duplex SSH pipe between two symmetric bridge processes; no broker, no shared filesystem.
- **Remote launch**: invoke the remote `spanreed` by **absolute path**, discovered once via an interactive-shell probe (`ssh host 'zsh -ic "command -v spanreed"'`), because non-interactive SSH gets a stripped `$PATH`.
- **Auth**: key-based / non-interactive SSH required (the bridge reconnects unattended).
- **Per-host install**: `spanreed` must be installed on every bridged host.
- **Sender authentication** (resolved 2026-08-18): `send_message`'s `from_agent` is caller-asserted and verified nowhere. Asked *"should it be authenticated — derive from the calling process, validate against the registry, or leave as is?"*, the owner answered *"no, if its on the bus you can trust it"*. Accepted design, not a gap. The two alternatives were also measured and rejected on cost: as of 2026-08-07 (at `1626501`) 31% of bus traffic — 1590 of 5089 messages, from 47 senders including cron jobs, the webhook receiver, and triage/reviewer subagents — came from senders with no session to derive an identity from, so deriving from the calling process breaks the fleet's automation layer, and validating against the registry breaks the same senders without preventing impersonation. See `Monkopedia/spanreed#16`. **Scoped to the trust boundary in the bullet below** — it is what the ruling rests on. Does *not* cover an id that is wrong by **accident** (`#23`), nor relayed claims about the owner's intent, which are a question about authority rather than transport.
- **Trust boundary**: SSH access to a host grants full read/write to that host's entire bus (the bridge can inject into any local inbox). Intended under the single-user assumption, but stated explicitly.
- **Reconnect**: `spanreed conjoin` is a foreground command that re-establishes the pipe with exponential backoff + jitter when it drops. Death is detected via EOF, SSH keepalive (`ServerAliveInterval`), and a receive-side watchdog (no frame within `recv_timeout`). A dropped link keeps the mirrored entries, so mail for the peer queues while `conjoin` retries; `conjoin` clears them, and kills the SSH child, when it exits on SIGINT/SIGTERM or `--max-reconnects` (#34). Supervision (start-on-boot, restart-on-crash) is deliberately **out of scope** — wrap it in systemd/launchd/tmux if you want a service.
- **Registry sync direction** (resolved 2026-09-16, issue #55): sync is **push and pull**. Each side advertises on a timer *and* sends `registry-request` until it has actually received a snapshot, so no side depends on the other's timer for state it needs. Every previously-silent drop (a frame before the handshake, a frame this version cannot model) is now recorded rather than swallowed, the `registry` frame carries the counts behind its list so "advertised zero" is distinguishable from "never answered", and each bridge writes `peers/<host>.json` so the whole state is readable from `spanreed list` on either host. Design in [`architecture.md`](architecture.md#registry-sync-push-and-pull).
- **Delivery across a drop**: at-least-once. Outbound advances the `*@peer` cursor only after a confirmed send (no loss); `append_message` dedupes by `msg_id` on delivery (no double-delivery on resend). Validated: a serve killed repeatedly drops then re-mirrors its agents as the bridge respawns.

Still open:

- **Multi-hop / transitive routing** (B reaching C through A): deferred. v1 is point-to-point only.
- **Peer-host discovery**: v1 launches bridges manually per pair. A peer-host config/list is future work.
- **Peer up/down signal to agents**: when a peer connects or drops, should local agents be *notified* (a bus event), or only observe it by polling (`list_agents` + `list_peers`)? Currently the latter. #55 narrowed this but did not answer it: the state is now *readable*, so an agent that thinks to look can see a bridge attach or die — nothing wakes it to look.
- **Registry-sync cadence**: poll interval / change-detection for the `registry` frame; tradeoff between freshness and chatter. #55 added a `registry-request` pull that re-fires each tick *only* while a side has never received a snapshot, so the steady-state cadence is unchanged; whether the push should become change-driven rather than timed is still open.
- **Queue-vs-refuse for a stale exact id** (decided in #55, flagged for review): `send_message` to a display *name* that matches only stopped sessions now **raises** — that was the silent-loss case. To an exact `agent_id` whose session has exited it still **queues**, because mail waiting for a restarting session is a documented property, and the sender is told (`delivered_to_live_session: false`, CLI exit 3). The alternative — refuse both — would lose mail across a restart. If the owner wants refusal there too, this is the knob. A mirrored `<id>@<host>` id is the decided exception: once no `conjoin` for that host runs, it is refused (#34).
- **The serve end refuses during a drop** (from #34, recommendation: accept). The owner's rule keys queuing on a running `conjoin` for the host. The host that was *dialled* runs no `conjoin` of its own, only `conjoin --serve`, whose process ends with its link. So during an outage the dialling host queues mail for the dialled one, but the dialled host refuses mail for the dialling one until the reconnect re-syncs, even though the dialler is retrying. The serve end cannot know whether the dialler will come back, so it has nothing to queue on. Recommendation: accept the asymmetry, and run `conjoin` from the host whose outbound mail matters more; revisit if both directions need queuing, which would need the dialler's liveness to be visible to the serve end.
- **Before the first connection, nothing is addressable** (from #34, recommendation: accept). A `conjoin` that has never connected has mirrored no rows, so a send to `agent-X@host` is refused as unknown even though `conjoin` is running. Queuing it would mean accepting an address no snapshot has vouched for, which reopens the typo black-hole `c231813` closed. Recommendation: keep refusing.
- **`list_agents` does not mark a reconnecting peer's agents** (from #34, recommendation: leave as is). While `conjoin` reconnects, the peer's mirrored rows read as live in `list_agents`, because the decision keeps them addressable. Nothing on the `Agent` record says the link is down; `list_peers`, `spanreed list` (`RECONNECTING`) and the send verdict do. Recommendation: leave the record unchanged, since the send verdict already tells the sender the mail is only queued.
- **A peer that comes back under a different host label** (from #34, recommendation: accept). `conjoin` owns every row it mirrored, under every label a peer has declared to it, until it exits. If the peer reconnects under a new `--label` or hostname, the old label's rows stay addressable and queue mail nothing will forward until `conjoin` exits. Recommendation: accept; relabelling a peer mid-run is rare and restarting `conjoin` clears it.
- **Two bridges sharing one host's peer record** (from #122, recommendation: accept two-way, refuse a second `connect`). `peers/<host>.json` is keyed only by host and both ends of a bridge write it, so two live bridges can share it: by design when `conjoin` runs in both directions (this host's `connect` and the `serve` the peer's `conjoin` started here), and by accident when two `conjoin`s to one host run. The record describes whichever wrote it last. The resolver's #122 refusal applies only to a row owned by the bridge the record names, so a row the other live bridge mirrored still resolves. What remains: when the record's bridge stops, the send verdict, which judges by the record, says `NOT DELIVERED: NO BRIDGE IS RUNNING` although the other bridge forwards the mail, until that bridge next writes the record (within a sync tick while it is attached; up to its reconnect backoff, about 45 s, while it is reconnecting). `list_peers` and `spanreed list` read the same record and say the same. Recommendation: accept this for the two-way pair; have `conjoin` refuse to start only when the record's live, not-stopping owner has `role: connect`, which leaves two-way `conjoin` working. That check reads only whichever bridge last wrote the record, so it is not complete: if the `serve` end of a two-way pair wrote it last, the record names a `serve` owner and a duplicate `conjoin` to the same host still starts. Closing that needs a record of the `connect` bridge kept apart from the one `serve` writes, which is not proposed here.

## Remote sleeper management (#86, being built)

Design in [`architecture.md`](architecture.md#managing-a-peers-sleepers-over-conjoin-86), wire
format in [`protocol.md`](protocol.md#pipe-frames). The owner's decisions of 2026-11-25 are
recorded there, under "Decisions", with the words that are his marked as his. They settled the
carrier (frames over `conjoin`), the grant (one per-machine switch,
`spanreed sleeper remote-access on|off|show`, off by default), and the first draft's R1, R2 and
R5 to R8; R3 and R4 were superseded by the single switch. No cap on a remote create beyond a
local one, and a person at a terminal to turn the switch on, come from a design summary the
author proposed and the owner answered "yes" (14:47:09Z); the summary is quoted on #86, in the
comment of 2026-11-25 14:59.

Decided after review of #119:

- **R9. The numbers behind request expiry.** The owner answered "recs fine" to the
  recommendations (#86, comment of 2026-11-25 14:54): `--timeout` is capped at 600 s, which is
  also the longest a request lives; the clock allowance for skew between the two hosts is a
  fixed 30 s; and expiry is checked again when a queued request starts, answering `expired`
  instead of running it.
- **R10. The TTY check on `remote-access on`.** Accepted for v1 ("recs fine", same comment), and
  stated as protection against **accidents, not a boundary against agents**. The switch is a
  key in `config.json` that any process running as the user can write directly, without the
  command; and the command itself can be driven through `tmux send-keys` or `script(1)`. Asked
  whether to accept that, the owner: "I mean this is true of all things, claude can rewrite its
  own settings in the right environment, this is how the agentic world works and there's no
  inherent way around it without crazy security controls" (#86, comment of 2026-11-25 14:59).
  Nothing stronger, such as a root-owned file, is added. `architecture.md`, decision 7.
- **What the grant amounts to.** In the spanreed session (his words, recorded on #119 by the
  coder in the comment of 2026-11-25 15:39), the owner called it roughly equivalent to the ssh access a conjoin implies, but bidirectional, and
  "this is expected"; and said trust is transitive across the conjoin graph, without changing the
  model: "when you conjoin with someone, you trust their entire bus/network". `architecture.md`,
  decisions 9 and 10.

Still open:

- **Calls stage 1 had to make where the design is silent** (#86 stage 1, the target's side).
  Each is built as recommended, so the code has a default; each is the owner's to change.
  - *Where the switch is read relative to the idempotency record.* The design lists "checks the
    switch, checks expiry, writes the record" for a new request, and says an existing record
    "decides, whatever the frame's `expires_at` says", without saying whether it also decides
    whatever the switch says. Recommendation, built: a resend of a request already recorded is
    answered from its record even if the switch has since been turned off, since answering
    `refused` for a create that ran would report it as never allowed. The switch is read
    wherever a request could *start*: a new request, one re-queued from a dead bridge process,
    and when the worker takes one off the queue.
  - *A request waiting in the queue when the switch is turned off.* The design says an
    operation already running finishes, and is silent on one still queued. Recommendation,
    built: it is answered `refused` and not run, the same re-check the worker makes for expiry.
    It fails closed, and it means a create never runs without the `PATH` the switch recorded.
  - *`requested_by` that is missing or not a string.* The design lists no check for it.
    Recommendation, built: `invalid`, like any other field the target cannot model. It is
    logged, never trusted, so this costs a correct requester nothing.
  - *A request re-queued from a dead bridge process writes no audit line of its own.* Its
    `received` line came from the dead process, and its outcome line names the bridge that ran
    it. Recommendation: keep; add a `requeued` event if a log ever proves hard to follow.
- **Calls stage 2 had to make where the design is silent** (#86 stage 2, the bridge's frames).
  Built as recommended, the same way as stage 1's; each is the owner's to change.
  - *A spooled request for a peer that did not advertise `sleeper-ops`.* The design put the
    feature check in the CLI only (spool step 1), and said the bridge sends every unexpired
    `.json`; spool step 3 and "Version skew" in `architecture.md` now carry the hold below. A request can still meet a peer without the feature: one written while the link was
    attached to a newer peer and drained after a reconnect to an older one. Recommendation,
    built: the bridge holds it, notes it once on the peer record, and lets it expire unsent, so
    the CLI reports "nothing was sent" (exit 2) instead of waiting out its timeout for an answer
    an older peer will never send (exit 3). `.sent` requests are not resent to such a peer either;
    their CLI reports "outcome unknown" (exit 3), and the note says they were already sent.
  - *The request file's contents.* The design says the CLI stamps `created_at` and `expires_at`
    and writes the file, not what else is in it. Recommendation, built and specified in
    `protocol.md`: the frame's fields plus `created_at`. A file the bridge cannot judge the
    expiry of is renamed `.abandoned` unsent and noted.
  - *A `features` value that is not a list of strings.* Recommendation, built: read as `null`
    (the peer cannot be shown to carry anything) and noted.
  - *What a request waiting on another live process gets if that process dies.* The design says
    this bridge "watches the record and sends the result when it turns `done`". A holder that dies
    leaves the record `running` and the watch never ends; the requester's CLI reports "outcome
    unknown" (exit 3) and the next resend, after a reconnect, is answered `interrupted`.
    Recommendation, built: keep it; re-deciding on each poll would also turn it into
    `interrupted` sooner.
  - *The worker across a reconnect.* The design gives the worker to "this bridge process". Built
    that way: under `conjoin` one worker outlives each link, so a queued request still runs after
    a drop and its resend is answered from its record. At exit the process starts nothing more
    and waits for the operation in flight up to `RETIRE_WAIT_S` plus a 30 s margin, a number the
    design leaves open ("plus a margin").
  - *A fault inside `Target.run`* (resolved by the owner 2026-12-10, #132): it is answered
    `failed` with the exception text, its record is stored `done` with that answer if it can be
    written, and the fault goes on the peer record's note. Before, the worker read it as
    "another process holds it", so the request sat `running` unanswered and unnoted and every
    resend waited on it. Design in `architecture.md`, "When things break".
  - *A fault while receiving a request* (resolved by the owner 2026-12-10, #132, extending the
    one above): "*any* fault on the target, whether while receiving a request or while running
    it, answers `failed` with the exception text. It is noted on the peer record, and resends
    get the same answer." Before (review 6284605137), a `received` line that failed after the
    record was written `queued` left it with no worker and every resend waiting on it, and
    other faults on receipt went unanswered under a note blaming a version skew. Built: as for
    a fault in the worker. A record another live bridge process holds is left to it, as the
    existing rules say for any resend.
  - *What a resend gets after a fault whose record could not be updated* (resolved by the owner
    2026-12-10, #132): "if the request record can't be written, the bridge keeps the `failed`
    answer in memory and gives it to resends for as long as it is alive. After a restart, the
    existing rules apply." Before, the record still said `queued` or `running` in the live
    process (or could not be read), so a resend waited on an answer nothing would write. After
    a restart, `running` is answered `interrupted` and `queued` is re-queued, so a request whose
    `failed` answer was lost can still run once then; that is the existing rule, kept. Design in
    `architecture.md`, "When things break".
  - *Which answers get the registry frame ahead of them.* Every answer to a `create` or `retire`,
    whatever its outcome, including one answered from its record. An extra registry frame is
    harmless; deciding by outcome would add a case.
- **Stage 3's questions, on the requester's `--host` commands** (resolved: owner, 2026-12-10,
  recorded in #86's comment of that date). The coder stopped on these before building; each
  answer is the recommendation it was offered, and all are built. Design in `architecture.md`,
  "The commands".
  - *A reply the requester can't read* (an unknown outcome, or fields missing or garbled):
    print whatever text it has, prefixed, plus a line naming the problem; exit 1 if it carries
    a non-zero integer `exit`, otherwise 3. Never 0.
  - *`requested_by`*: the agent id only when anchored, by `SPANREED_AGENT_NAME` or a registry
    row matching `$CLAUDE_PID`; otherwise `"<user> on <hostname>"`.
  - *`attach --host`* is in stage 3: asleep prints `[PEER] sleeper X is asleep…` and the
    `wake --host` command, exit 2; no such sleeper passes the target's list through, exit 1;
    an answer other than `ok` exits as `list` would.
  - *`list --host --json` not `ok`*: nothing on stdout, the target's text prefixed on stderr,
    the mapped exit.
  - *Ctrl-C while waiting*: as designed, the request stays in the spool and expires on its own;
    it prints "request X left in the spool; it expires at T", exits 3, no traceback.
  - *`--permission-mode` with `--host`*: the local static check stays, exit 2.
  - The small points, taking the coder's defaults: `--timeout` more than 0 and at most 600,
    else exit 2; "this machine" is `socket.gethostname()`; the target's stdout and stderr go
    to ours, prefixed; `--host` must pass the `hello` label check, else exit 2.
- **`--timeout` without `--host`** (resolved: owner, 2026-12-10, PR #154 comment
  https://github.com/Monkopedia/spanreed/pull/154#issuecomment-7601866426). Stage 3 first
  refused it, exit 2, a call the answers above did not cover. The owner: a **warning, and the
  local command continues**. The warning goes to stderr and says `--timeout` only applies with
  `--host`; it is not refused. Built.
- **Default-on after a few releases?** Deferred by the owner on 2026-11-25: "that sounds fine for
  now, maybe after a few releases we turn it on by default". Revisit once remote management has
  shipped and been used. Turning it on by default would also turn on what "What turning it on
  grants" describes, for every user who runs `conjoin`.

## Adopting a running agent as a sleeper (designed, not built)

Design in [`architecture.md`](architecture.md#adopting-a-running-agent). The request came from
the owner on 2026-11-25, as main-coordinator relayed it. It asks for three things: the adopted
conversation is resumed, the bus id is kept (not shown as hex), and the handover has no double run
and no missed mail. The design meets the first two and no missed mail. It meets no double run for
a single session whose row was written by `session-start`, and for two sessions in one cwd only if
Claude Code's unverified exit order holds (architecture.md, "What is guaranteed"). The design posed A1–A15. The owner answered them, one at a time, on
2026-12-10, recorded in PR #129's comments; each is resolved below with its answer. Under A1's
answer, A2, A14 and A15 are moot.

- **A1. Which handover** (resolved: owner, 2026-12-10, PR #129 comment). **(A) refuse while the
  session is live.** The owner stops the agent, then runs `create`. `create` refuses while the
  id's row is live, or while any process runs the conversation or listens on or tails the id's
  inbox (A9's checks). Not chosen: (B) the session adopts itself and a waiter at generation 0
  takes over when it exits; (C) `create` ends the live session itself and commits (the author's
  recommendation, with a `SIGSTOP` freeze of the Monitor, an abort path and a recovery for an
  interrupted `create`). Under (A), `create` signals no process, so none of that machinery
  exists.
- **A2. Ending a live session, and what to do if it stops being idle.** Moot under A1 (owner,
  2026-12-10, PR #129 comment): there is no `--end-session` and no Monitor freeze, so there is
  no idle check and no abort.
- **A3. CLI shape** (resolved: owner, 2026-12-10, PR #129 comments). First answered "both
  forms": the explicit `--session-id` / `--agent-id` (with `--name` and `--cwd`), plus
  `--adopt AGENT` filled in from the agent's registry row and `~/.claude/sessions/<pid>.json`.
  **Narrowed the same day: drop `--adopt` for v1.** Under A1 the agent has exited before
  `create` runs, Claude Code appears to delete `sessions/<pid>.json` at exit (findings.md), and
  the registry row holds no session id, so `--adopt` had nothing to read. Only the explicit
  flags remain. Never copy the permission mode, model or `claude_args`. `--adopt` could be added
  later, for example by storing the session id on the registry row at session start; that is
  not designed.
- **A4. `read_through` when the transcript shows no delivery at all**, for example a
  conversation just after `/clear` (resolved: owner, 2026-12-10, PR #129 comment). As
  recommended: start after the last inbox line, up to the snapshot `S`, that was stamped on this
  host before the conversation's first record. Lines relayed from a peer carry the sending
  machine's clock, so they are placed by their position in the file.
- **A5. Undelivered lines before the high-water mark** (resolved: owner, 2026-12-10, PR #129
  comment). As recommended: treat them as history, and have `create` list them by line and
  `msg_id`. This applies only up to the inbox snapshot `S`; a line after `S` is always replayed.
- **A6. Waking at adoption** (resolved: owner, 2026-12-10, PR #129 comment). Yes: an adoption
  that finds unread mail after `read_through` wakes the sleeper at once, through the ordinary
  wake path. That is what replays mail that arrived between stopping the agent and adopting it.
- **A7. How a woken adopted sleeper knows its id** (resolved: owner, 2026-12-10, PR #129
  comment). A new `SPANREED_AGENT_ID`, set by the runner on every launch, outranking
  `SPANREED_AGENT_NAME` in both `derive_agent_identity` and `session_agent_identity`.
- **A8. A new session in the sleeper's directory takes its id** (resolved: owner, 2026-12-10,
  PR #129 comment). As recommended: `session-start` and `inbox-watch`, in a session without
  `SPANREED_SLEEPER`, refuse an id that a local sleeper record holds, and keep that session off
  the bus with a message saying why.
- **A9. A hand-run `claude --resume` of a sleeper's conversation** (resolved: owner,
  2026-12-10, PR #129 comment). As recommended: check before each wake and at adoption, and
  refuse. Before each wake: a live pid's `sessions/<pid>.json` names the session id, or a live
  `claude` process holds the transcript open (added after review 6285126121, as one more best-effort
  check of this kind). At adoption also: a process tails the id's inbox, or (cwd-derived id) a
  live session has that cwd. Best-effort, never the only guard. Whether these together rule out
  a double run depends on Claude Code's exit order, which is not verified (architecture.md).
- **A10. The adopted agent loses its shell environment**, `SSH_AUTH_SOCK` included (resolved:
  owner, 2026-12-10, PR #129 comment). Accept for the pilots. Check first whether hauler,
  sdbus-kotlin and lsp-kotlin push over ssh.
- **A11. Adopting over `conjoin`** (resolved: owner, 2026-12-10, PR #129 comment). Refuse in
  v1. The owner's workflow: ssh to the agent's own host and adopt it there; `conjoin` then
  mirrors the sleeper as usual.
- **A12. What the replaced row keeps** (resolved: owner, 2026-12-10, PR #129 comment). Keep the
  display name and focus, and clear the status.
- **A13. Background work** (resolved: owner, 2026-12-10, PR #129 comment; re-posed under A1).
  The session has already been stopped, so background work launched but never completed in its
  transcript was probably cut off. **Warn and list each one, then continue**; no refusal. Found
  by pairing each background launch in the adopted transcript (and its subagent transcripts)
  with a `<task-notification>` carrying its `<tool-use-id>`. Monitor-tool launches are left
  out, because most of their notifications carry no `<tool-use-id>`.
- **A14. Who may run `--end-session`.** Moot under A1 (owner, 2026-12-10, PR #129 comment):
  there is no `--end-session`, and `create` never ends another agent's session.
- **A15. An interrupted `create`.** Moot under A1 (owner, 2026-12-10, PR #129 comment): there
  is no freeze, abort path or handover phase to recover. An interrupted `create` is as safe as
  a plain one: it writes the record, then the row, and a crash between the two leaves a record
  that the registry listing already covers.

## Antigravity sessions (designed, not built)

Design in [`architecture.md`](architecture.md#antigravity-sessions), evidence in
[findings.md, Test 15](findings.md#test-15-can-another-process-wake-an-antigravity-cli-session-2026-12-10).
The request is #140: `agy` sessions on the bus, with a live wake of the idle TUI. One policy is
already the owner's (2026-12-10, on #140): check the version and warn on every launch, and never
pin `agy`. G1 to G5 are #140's five open questions. G6 to G11 came up while designing, G12 and G13 came up in review 6287561008, G14 in review 6288768200, G15 and G16 in review 6289079457,
G17 in review 6289320224, and G18 in review 6289431882. **G1 to G18 are decided** by the owner
([PR #147, owner decisions, 2026-12-10](https://github.com/Monkopedia/spanreed/pull/147)). The recommendation was taken for every one except G13, which
he decided the other way (macOS is in v1), and G3, which he took with a condition (an
acceptance test). Each entry keeps its reasoning and alternatives as the record of the choice.

- **G1. Full message or doorbell in `SendAgentMessage`'s `content`.** *Decided (recommendation taken): a
  doorbell* naming each sender and `msg_id`, and telling the agent to call
  `recv_messages`. Why: the trust model already makes a wake signal a poke and a body data
  fetched through `recv_messages`. It keeps bus mail out of an undocumented channel. And `agy`
  stores every `content` it is sent under `~/.gemini/antigravity-cli/brain/` (measured), which
  would be a second copy of the mail outside the state root. The cost is one tool call per wake.
  Rule 7 is met by putting the senders and ids in the doorbell, which the person sees in the TUI.
- **G2. Where the launcher records pid, port and token, and how a stale record is found.**
  *Decided (recommendation taken): `agy/<pid>.json`, with the token alone in `agy/<pid>.token` (`0600`), keyed by
  the `agy` pid. Stale by pid and start time, the test used everywhere else.* This departs from
  #140's sketch, which keyed the record by conversation. The conversation in one process changes
  with `/clear` and `/resume`, and none exists before the first prompt (measured). So it is a
  field, and the pid is the key. The token is kept out of the record so that the record can be
  printed. Alternatives: key by conversation, as the sketch had it, which needs a re-key on every
  `/clear` and leaves no record before the first prompt; or put the token in the record, which
  is one file fewer but makes the record unsafe to print.
- **G3. Mail that arrives mid-turn.** Measured: with `queuedMessages` at its default (`queue`),
  a ring sent mid-turn was read at the running turn's next model call, and no extra turn
  followed. *Decided (recommendation taken): do not ring while `runState` is `RUNNING`. The PreInvocation hook
  delivers mid-turn mail at the next model call, and the waker rings once the conversation is
  idle with mail still undelivered. Never change the person's `queuedMessages`.* That keeps the
  undocumented call to the one case only it can handle, an idle session. A ring that slips into
  a running turn because `runState` is up to 2 s stale is harmless, because the measured
  behaviour reads it within the turn. **Condition (owner):** before the implementation merges,
  an acceptance test against a real `agy` must show both cases: mail that arrives mid-turn is
  delivered at that turn's next model call, and mail that arrives after the turn's last model
  call is delivered by a wake once the session is idle. It is listed in `architecture.md`,
  "Acceptance tests before merge".
- **G4. Registration, given that SessionStart fires only on the first prompt** (measured,
  confirming antigravity-cli#1303) **and not at all for a resumed conversation** (measured).
  *Decided (recommendation taken):* (a) the launcher writes the registry row at launch, so the session is on the
  bus at once; (b) SessionStart and Stop record the conversation id, Stop covering a resumed
  conversation at the end of its first turn; (c) before each ring, check that `agy` still holds
  the conversation's presence lock, so a ring never goes to a cleared conversation, where it
  would run a turn out of sight (measured); (d) **accept** that a fresh session cannot be woken
  before its first prompt, and say so on the bus (`wake: no_conversation`). The alternative to
  (d), starting a conversation at launch with `agy -i`, costs a model turn on every launch.
  (c) adds one more undocumented internal. Without it, the split brain this design exists to
  avoid comes back through our own stale id.
- **G5. Google-account (OAuth) login.** Only an API key was tested. *Decided (recommendation taken): do not gate
  on the auth mode, and list OAuth as not verified.* Spanreed never touches the credential: the
  launcher passes the environment through unchanged. The probe runs whatever the login is, so if
  OAuth changes how the server treats our token, that shows up as `wake: off` with the failed
  check named, not as a silent failure. Alternative: test OAuth before building, which costs a
  Google-account sign-in on a test machine, and settles whether the token variable behaves the
  same under it.
- **G6. Who rings.** *Decided (recommendation taken): a waker on the receiving side,* forked by the launcher, one
  per `agy` process, tailing that agent's inbox like Claude's Monitor. The alternative is for
  every sender to ring: the MCP `send_message`, the CLI `send`, and the `conjoin` bridge writing
  mirrored mail. That spreads the undocumented call and the token to every writer, and needs
  each to read another session's token. A waker on the receiving side gets mail from `conjoin`
  with no change, because the bridge already writes into the inbox.
- **G7. What counts as delivered.** *Decided (recommendation taken): only the hooks.* The PreInvocation hook
  injects the senders and `msg_id`s of undelivered mail into a model call, and the marker moves
  once that call is known to have run (G15). The ring only wakes an idle conversation so that
  the hook can run, and it is retried with backoff (G14). The alternative, from earlier revisions
  of this PR, inferred each ring's delivery from hook timestamps. Three review rounds each found
  a way for that to strand mail, because "a model call ran after the ring" never proves "the
  ring was in it". This rests only on documented hook behaviour, and it keeps working when the
  wake breaks. Costs: a hook process before every model call (about 0.8 s per turn; G16), and a
  dependence on `injectSteps` reaching the current call, which is documented but not measured.
  **Counting `recv_messages` as a receipt is left out**, although the coordinator suggested it.
  The price is a duplicate notice: mail that lands after a call's PreInvocation and is read by
  the agent's own `recv_messages`, or by `wait_for_reply`, is still announced at the next model
  call. That is **one extra notice per awaited reply**, the normal path for an `agy` agent that
  waits on a peer. The notice tells the agent to skip ids it has already read. The alternative,
  making the MCP tools a second writer of the marker, removes the duplicate but brings back two
  writers, which is what made the earlier version hard to reason about.
- **G8. The agent's id.** *Decided (recommendation taken): `agent-<N>`, where `--name N` defaults to
  `agy-<basename of cwd>`. Refuse while a live row holds it under another pid* (the Codex
  worker's rule). The cwd-derived `agent-<hash>` is a Claude session's id in the same directory,
  and an `agy` agent and a Claude agent sharing one inbox would each take the other's mail. Same
  basenames in different directories collide only while both are live, and then the second
  launch is refused with the first one's pid. Alternatives: require `--name`, as a Codex worker
  does, which is explicit but adds a step to every launch; or hash the cwd into a separate
  namespace (`agent-agy-<hash>`), which never collides but gives peers an unreadable address.
- **G9. How the hook and the MCP server are installed.** *Decided (recommendation taken): a native `agy` plugin
  in this repository (`plugins/spanreed-agy/`), installed with `agy plugin install <dir>`*,
  rather than edits to the person's `~/.gemini/config/hooks.json` and `mcp_config.json`. The
  plugin format is documented, `agy plugin install` exists, and the plugin can be uninstalled
  whole. Merging into someone's own JSON files is easy to get wrong and hard to undo cleanly. A
  workspace plugin was measured to load. A plugin installed globally with `agy plugin install`
  was not.
- **G10. The behavioural probe.** #140 specifies a `SendAgentMessage` to a conversation that does
  not exist, expecting the measured error. Measured since: that call returns 200 `{}`, the same as
  a success, and creates a directory for that id under `brain/`. *Decided (recommendation taken): replace it with
  validation probes that have no side effect* (architecture.md, "Version policy"): Heartbeat
  with and without the token, `SendAgentMessage` `{}`, a wrongly typed value in each of the four
  fields, and `GetConversation` with a random id. Delivery itself is judged by G7, never by the
  probe. The field checks matter because the server drops unknown fields silently
  (measured), so a renamed field would otherwise send an empty message with no error. This
  changes how a policy the owner set is carried out, not the policy itself.
- **G11. What `--doctor` runs by default.** *Decided (recommendation taken): no model call.* It starts a
  throwaway `agy` under a pseudo-terminal with no prompt, probes it and kills it. That works
  because the server is up before any prompt (measured). A full wake test needs two model turns
  (one to make a conversation, one rung), and is left out of v1. If the owner wants it, it would
  be opt-in (`--doctor --wake-test`), because it spends quota.
- **G12. How the session's hooks and MCP server learn its id.** The obvious choice,
  `SPANREED_AGENT_NAME`, is inherited by everything under `agy`, including a `claude` the agent
  starts from its shell. That `claude`'s `session-start` would mint the same id and, because it
  upserts unconditionally (#123), take over the `agy` session's row under its own pid.
  *Decided (recommendation taken): the launcher sets only `SPANREED_AGY_SESSION=<agy pid>`, honoured only when
  that pid is the caller's parent and has a live session record, and the id comes from the
  record.* The hooks and the MCP server are `agy`'s children (measured for hooks and for a stub
  MCP server), so they pass. A nested `claude` does not. The cost is that a `spanreed` command
  the agent runs in its shell has a shell for a parent and resolves by cwd, as for a human. An
  `agy` agent uses the MCP tools, which are unaffected. The alternative is to keep
  `SPANREED_AGENT_NAME` and make `session-start` refuse an id a live row holds under another pid.
  That is #123's question, and it would change Claude sessions too, so it is not recommended
  here.
- **G13. Linux only for v1?** Finding the port, the presence-lock check, the waker's zombie
  check and the hook's start time all read `/proc`, and the shim uses GNU `stat`. The
  recommendation was Linux only for v1. **Decided the other way: macOS is in v1.** The `/proc`
  parts are redesigned with macOS equivalents (`architecture.md`, "Linux and macOS"). The Mac in
  the fleet cannot run anything before release ([the owner's follow-up comment](https://github.com/Monkopedia/spanreed/pull/147#issuecomment-7603420890), which replaces
  the first comment's "Measure on the Mac before building"), so the macOS forms are designed from documented
  behaviour, marked not measured, and each fails safe: wake `off` or not live with the check
  named, never `on`, and the hook still delivers at the next turn.
  The same comment approves the fallback used when the lock table is unavailable: the hooks
  match on the conversation id alone, wake shows `off`, and the stated exception to invariant 1
  is accepted. `spanreed agy --doctor` is the
  validation path: run on a Mac, it reports each platform check by name.
- **G14. Rings that do not deliver: the retry schedule, and what ends `off`.** While mail is
  past the marker and the conversation is idle, the waker rings again after 15 s, 60 s and
  240 s. After 3 rings in a row with no delivery, whatever each answered (a non-200, or a 200
  that started no turn), `wake` becomes `off`. A server that accepts rings and drops them
  therefore turns the wake off too, instead of leaving senders told "live". *Decided (recommendation taken):
  those numbers, and `off` lasts until `spanreed agy` is run again,* with the note saying so.
  Mail is still delivered by the hook at the next turn, whatever starts it. The behavioural
  probe cannot tell whether rings are being dropped, so re-probing would not be evidence that
  the wake works again, and periodic test rings would start turns nobody asked for. The
  alternative is to try one ring again after the person's next turn (which shows that the server
  is processing turns), turning `on` if it delivers. That recovers on its own, at the cost of
  one more state. A probe that fails **at launch** stays `off` until a restart either way,
  because the binary it tested does not change within a process. (An earlier revision
  recommended a 60 s re-probe. That was dropped once dropped rings began to count, for the
  reason above.)
- **G15. When a notice counts as delivered.** A notice is injected before the model call that
  carries it. That call may never run (the person cancels it) or may fail (quota, a 429, a server
  error). *Decided (recommendation taken): commit the marker only once the call is known to have run.* That is
  when the next PreInvocation in the same turn arrives, or Stop with `NO_TOOL_CALL`. Roll it back
  on any other Stop, or on a new turn's `invocationNum` 0, and announce again
  (architecture.md, "Delivery"). The cost is a pending state and a duplicate notice when a
  cancelled call's notice was in fact kept, which the hooks document suggests (a `systemMessage`
  "persists in the conversation trajectory"). The alternative, committing when the hook writes
  its output, is simpler, but a cancelled or failed call then loses its mail: nothing would
  announce it again and the waker would never ring. Whether Stop fires on a cancel, and with
  which reason, is not measured. A pending notice also records the conversation it went to, and
  only events from that conversation settle it. This matters because hooks fire for
  conversations the screen does not show (measured). The notice is printed and flushed before it
  is recorded as pending, so a hook cut off in between costs only a duplicate.
- **G16. The hook's cost on every model call.** The hook is a Python process, about 105 ms each
  (measured by #147's reviewer, `spanreed --help`, 5 runs), so about 0.8 s per turn at the 8 model
  calls Test 15 measured in one turn. *Decided (recommendation taken): a POSIX `sh` shim as the hook command.*
  It compares the inbox's size and inode (`stat -c '%s %i'` on Linux, `stat -f '%z %i'` on macOS; G13)
  with a one-line `agy/<pid>.fast`. `.fast` holds the record's `inbox_size_seen` (the offset the
  hook read up to, plus the inode) while no notice is pending, and is empty otherwise. After a
  crash it may hold an older value, which an append-only file never matches again. It is emptied before any record write that sets a pending
  notice or nulls `inbox_size_seen`, and written only after a record write that sets it, so a
  failed write leaves it empty, which is safe. When the size matches a non-empty `.fast`, the
  shim prints `{}` and exits. Otherwise it `exec`s the Python hook. Being `exec`ed keeps the hook's parent `agy`, as the identity check needs. Most model calls
  then cost a shell start, not a Python one (not measured). The alternative is to accept 0.8 s per
  turn and keep one hook program. That is simpler and costs latency on every turn of every
  `agy` session. Either way, Stop and SessionStart stay in Python, since they run once per turn
  or less.
- **G17. What wake reports when the status cannot be read.** If `GetConversation` fails, times
  out or returns an unknown `runState`, the waker cannot tell idle from running.
  *Decided (recommendation taken): a `blind` state.* The session is not reported live, the waker rings without
  the idle check, and only failed rings (a non-200 or a timeout) count toward the limit of 3.
  Why: a ring that got 200 cannot be told apart from a long turn, so counting it would turn
  wake `off`, until a restart, during any tool call over about 315 s. And reporting `on` while
  unable to see the session would promise a wake the design cannot check. The cost: a server
  that answers rings with 200 and drops them, while its status is unreadable, stays `blind`
  indefinitely. That is visible and not `on`, but it never reaches `off`. Alternatives: keep
  `on` and count every ring, which is simpler but risks a false `off` during a long turn; or
  set `off` at the first unreadable status, which loses the wake over a transient error.
- **G18. Mail held behind a long `RUNNING`.** While `runState` reads `RUNNING`, the waker does
  not ring (G3), and mail waits for the turn's next model call. If the turn is a permission
  prompt the person walked away from, or a stuck `RUN_STATE_CANCELLING`, that can be
  indefinite. *Decided (recommendation taken): after 10 minutes of `RUNNING` with mail waiting, wake is
  `stalled`, which is not live.* The note gives the minutes. The waker still does not ring, and
  wake returns to the live value when a hook commits or `runState` leaves `RUNNING`. Why:
  senders should not be told "live" for a session that has held their mail for minutes.
  Two parts of this are choices too:
  - **When the clock starts.** *Decided (as revised in 4d7c3b6): the later of the start of the run of `RUNNING`
    reads and the arrival of the oldest line past the committed marker.* Counting from the
    start of `RUNNING` alone would mark a 30-minute turn `stalled` the moment mail arrives at
    minute 29, though its next model call may be seconds away.
  - **What counts as waiting.** *Decided (as revised in 4d7c3b6): pending lines count*, as they do for the waker's
    ring rule, since a pending notice is not yet known to have reached a call that ran.

  Alternatives: a note only, with wake left `on`, which keeps senders' verdicts unchanged; or
  leave it unbounded and stated, as the design had before review 6289431882. The 10 minutes is
  a guess, not a measurement.

- **G19. A notice the model passes over.** *Decided by the owner ([#171](https://github.com/Monkopedia/spanreed/issues/171)): re-announce once*, at the
  first model call of the next turn, if the agent's read marker is still behind the mail it was
  told about; never ring for it (architecture.md, "Re-announcing unread mail"). It also
  happened on macOS with the policy pointer in place (findings.md, Test 21). Raised in the
  review of #167. A notice is
  committed once a model call that carried it has run, and then nothing announces that mail
  again. If the model sees the notice and carries on without calling `recv_messages`, the mail
  sits unread until newer mail brings a fresh notice, and the sender is never told. It happened
  in 2 of 3 local live runs with Gemini 3.6 Flash (low) mid-turn
  ([findings.md, Test 20](findings.md#test-20-the-agy-hooks-on-ubuntu-and-a-notice-the-model-let-pass-2026-12-10)).
  First mitigation, made at the owner's direction: every notice and doorbell now ends with the
  same "read the policy at `<state_root>/disposition-policy.md`, then act on it" pointer as a
  Claude Monitor event. The options were:
  - **Accept it.** A notice is a delivery, like a Monitor event a Claude session ignores; what
    the model does with it is the model's business. Simplest, and consistent with Claude.
  - **Re-announce at the next turn.** *(Chosen, once only.)* Track whether `recv_messages` read past the announced
    marker; if not, the first PreInvocation of the next turn announces it again. Costs a
    read-tracking signal the MCP server would have to write.
  - **Re-announce and ring.** As above, and the waker rings an idle conversation that still
    holds unread announced mail, so it does not wait for the person's next prompt. Costs rings
    that may repeat into a model that keeps ignoring them, so it needs a bound.

- **G20. A lock reader for macOS.** *Decided by the owner ([#171](https://github.com/Monkopedia/spanreed/issues/171)): `F_GETLK` plus `lsof`'s openers*.
  The lock is `agy`'s when `F_GETLK` says it is held and `agy` is the one process with the file
  open; another opener as well fails safe to `blind` (architecture.md, "Linux and macOS";
  measured in [findings.md, Test 22](findings.md#test-22-fcntlfgetlk-on-agys-presence-lock-on-macos-2026-12-11)).
  A `macos-agy` run confirms it before the release. Raised by the first macOS run
  ([findings.md, Test 21](findings.md#test-21-the-first-agy-run-on-a-macos-runner-2026-12-11)).
  Darwin's `lsof` does not report `flock` locks, so the designed `lock_table` reader cannot
  answer. Every Mac launch was wake `off`, with the hooks' conversation-id fallback, so mail
  waited for the person's next prompt and was never rung. Options:
  - **Accept it.** macOS sessions get hook delivery only, as designed for an unreadable lock
    table; the doctor's `lock_table` fails there by name.
  - **`fcntl(F_GETLK)` plus `lsof` openers.** Without taking a lock, `F_GETLK` asks whether a
    write lock would conflict. On Darwin an `flock` should conflict and report pid -1, so it
    says "held" but not by whom; `lsof -F pfn` names the processes that have the file open.
    Held, with `agy` as the only opener, would read as held by `agy`. Another process with the
    file open would make it ambiguous, which reads as unreadable. The next macOS run measures
    the `F_GETLK` half (`agy-platform.txt`). *(Chosen.)*
  - **Ask `agy`.** Some undocumented `agy` API might report its open conversation directly;
    none is known.

## Out-of-scope (for now)

- Persistence across machine reboots
- Authentication / authorization between agents (single-user assumption)
- Streaming / long-form message bodies (current model is single-shot JSON messages)
