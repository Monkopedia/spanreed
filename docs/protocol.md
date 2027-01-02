# Bus protocol

The wire format and on-disk layout for the Spanreed bus.

> **Status**: draft. Will be filled in as the MCP server is implemented. Architecture-level context lives in [`architecture.md`](architecture.md).

## On-disk layout

Under `~/.claude/spanreed/` (overridable via `SPANREED_STATE_ROOT`):

```
registry.json           current agents
inboxes/<agent_id>.jsonl    per-agent append-only message log
cursors/<session_id>    per-session "last-seen msg_id" marker
peers/<host>.json       one record per cross-host bridge (see "Peer records")
config.json             bus-wide flags (status_tracking, activity_log)
activity-log.jsonl      append-only focus/status transition log (opt-in)
codex/<name>.log        per-Codex-worker log: startup config, every turn, every
                        approval decision (both outcomes). Never a credential.
sleepers/<name>.json    one record per sleeper: the source of truth for its presence
sleepers/<name>.lock    that sleeper's flock; never deleted, not even by retire
sleeper-ops/out/<peer>/ requests this host's CLI has asked a peer to run (#86)
sleeper-ops/in/<peer>/  one idempotency record per request a peer asked this host to run (#86),
                        and .lock, the flock every change to those records is made under
logs/sleeper-ops.jsonl  audit log of every remote sleeper operation this host received (#86)
agy/<pid>.json          one record per `spanreed agy` session (#140; built, without the waker yet)
agy/<pid>.token         that session's CSRF token; deleted when agy exits
agy/<pid>.lock          that session's flock; every write to its record is made under it
agy/<pid>.fast          "<offset> <inode> <inbox path>" from the record's inbox_size_seen, for the shim; empty while a notice is pending
agy/<pid>.read          the last msg_id recv_messages returned to that session's own agent; written only by its MCP server (G19)
agy/<pid>.log           that session's waker log. Never the token.
```

`agy/` belongs to Antigravity sessions (being built in stages, #140; see
[`architecture.md`](architecture.md#antigravity-sessions) and "`agy/<pid>.json`" below). It
falls under the owner-only rule like everything else here, and for the token file that rule is
what keeps another local user out of the session.

`sleepers/<name>.json` is the record whose fields `architecture.md` lists under "The sleeper
record". It is written atomically (temp file, then rename) under `<name>.lock`. Its lock file
outlives a `retire`: a process blocked on the old file would otherwise go on to act on a sleeper
that a new `create` had locked through a new one.

The file is named after the sleeper's **name**, not its id. Today the record's `agent_id` is always
`agent-<name>`. An adopted record (designed, not built; `architecture.md`, "Adopting a running
agent") keeps the id it had, such as `agent-eac78acd` under the name `hauler`. So a reader that
goes from an id to a record must match the record's `agent_id` field, and never derive a file
name from the id.

`sleeper-ops/` and `logs/sleeper-ops.jsonl` belong to managing sleepers over `conjoin`
(#86), which is being built in stages. The target's side, which writes `sleeper-ops/in/` and
the audit log (`sleeper_remote.py`), is built, and so is the bridge's side of
`sleeper-ops/out/` (`sleeper_spool.py`): it sends, resends, expires and answers what it finds
there, and so are the `--host` commands that write requests into it and wait for the reply
(`sleeper_request.py`). The file states,
the idempotency record and the audit line are specified in
[`architecture.md`](architecture.md#managing-a-peers-sleepers-over-conjoin-86).

A request file, `sleeper-ops/out/<peer>/<request_id>.json`, is one JSON object: the fields of
the `sleeper-op` frame it becomes (see "Pipe frames"), without `kind`, plus `created_at`:

```json
{"request_id": "<32 hex>", "created_at": "<UTC>", "expires_at": "<UTC>", "op": "wake", "args": {"name": "X"}, "requested_by": "jmonk on kaladin (agent-planner)"}
```

It is written to a temp file and renamed into place, so the bridge never reads half of one.
The bridge sends exactly those fields; `created_at` stays on this host. A file the bridge
cannot judge, because it is not a JSON object, has no UTC `expires_at`, or names a
`request_id` other than its file name's, is renamed `.abandoned` without being sent, and the
peer record's `note` says so. Files whose stem is not 32 lowercase hex characters (temp files)
are ignored. `<request_id>.reply.json` holds the `sleeper-op-result` frame exactly as it
arrived, and is written (temp file, then rename) only while `<request_id>.sent` exists.

The bridge resends each unexpired `.sent` request every time a link attaches, not only after a
drop, and sends nothing to a peer whose `hello` did not list `sleeper-ops` (see
`peer_features` under "Peer records"). It removes `.abandoned` files and replies more than a day
old on each sync tick (every 3 s by default).
The switch lives in `config.json` under `sleeper_remote_access`, one object for the whole
machine: `{"enabled": true, "enabled_at": "<UTC>", "path_env": "<PATH>"}`. It is not keyed by
peer. Anything other than `"enabled": true`, including an absent key or an unreadable
`config.json`, means off; `remote-access off` removes the key. Any process running as the user can write this key directly,
without `spanreed sleeper remote-access on`; the command's TTY check guards against
accidents, not against agents (`architecture.md`, decision 7 of #86).

`codex/<name>.log` is written only by `spanreed codex` (see
[`architecture.md`](architecture.md#codex-workers)). It is append-only, plain text, one timestamped
line per event, and is for a human to read — nothing parses it. A Codex worker is otherwise an
ordinary registry row: `agent-<name>`, its own pid, no new fields.

### Permissions: owner-only

Everything under the state root is **owner-only**: directories `0700`, files `0600`. That covers
the root, `inboxes/`, `cursors/`, `peers/`, `logs/` and `codex/`, plus every file in them. The
modes are set **explicitly at creation** (`os.open` with a mode, `mkdir(mode=0o700)`) rather than
by changing the process umask. The umask is process-wide, and a Codex worker launches `codex`,
which would inherit it and create the user's project files `0600` too.

Before #18 the bus used default modes (`0755`/`0644`) and was kept private only because `$HOME`
is `0700`, a bit spanreed neither sets nor checks. Paths an older version already created are
tightened once per session by `spanreed session-start`. It is deliberately not done in
`StateStore`, which is constructed on every MCP call. Symlinks under the root are skipped, not
followed. An existing **ancestor** of the root (e.g. `~/.claude`) is never chmodded. If spanreed
has to create a missing ancestor itself, it creates it `0700`.

### `registry.json`

```json
{
  "agents": [
    {
      "agent_id": "...",
      "name": "...",
      "working_dir": "/path",
      "pid": 12345,
      "pid_start": 8675309,
      "last_seen": "2026-05-17T15:00:00Z",
      "focus": "...",
      "status": "working",
      "sleeper": null,
      "agy": null
    }
  ]
}
```

Rewritten atomically on every change. `focus` and `status` are omitted/`null` when unset.

`sleeper` is `null` except on a sleeper's row, where it is `asleep`, `awake` or `sleeping`. For a
**local** sleeper it is overwritten from the sleeper record on every read, so what is on disk is
only what the last writer saw. The record decides.

`agy` is `null` except on an Antigravity session's row (built, #140), where it
is `{"wake": "<state>", "note": "<sentence or null>"}`. The session's waker writes it when the
state changes. The states are `starting`, `no_conversation`, `on`, `on_untested`, `held`, `blind`,
`stalled` and `off`. Only `on` and `on_untested` are live: a reader treats any other value,
including one it does not know, as not live, so a state added later fails safe; `architecture.md` ("When things break: what the bus shows") says what each means for mail.
`StateStore.list_agents` overlays `waker_dead` on read when the record's waker pid is dead,
recycled, a zombie, or unreadable (architecture.md, "Linux and macOS") while the row's `agy` pid lives,
and also, with the note "session record missing", when a local row's `agy` field is set but its
`agy/<pid>.json` is missing or unparseable. Mirrored `<id>@<host>` rows are not overlaid this
way: their synced `agy.wake` decides. A `register_agent` upsert that does not pass `agy` keeps
the field while the row's pid and its start time are unchanged (the session's own MCP
`register_agent` call, say), and clears it when either changes, which is another process taking
the row over, a recycled pid included. A row whose `pid_start` is `null` is compared by pid alone. Since the
bridge pushes its registry snapshot from `list_agents`, the overlaid value is what peers mirror.
`StateStore.delivery_verdict`, behind both the CLI `send` and the MCP `send_message`, returns
live for such a row only when `wake` is `on` or `on_untested`. Otherwise `send` exits 3, and
`send_message` returns `delivered_to_live_session: false`, with the note in the reason. For a
mirrored `<id>@<host>` agy row with its link attached, the mirrored `agy.wake` decides in the same
way. **An older peer ignores the field** (the `Agent` model does not forbid unknown fields), so
it mirrors the row as an ordinary live session and tells its senders "live" even when the wake
is off.

**A local sleeper is present while its record exists, whatever its `pid`.** An asleep sleeper has
no process; its row carries `pid` 0, which is never alive (`kill(0, 0)` would signal our own
process group, so pid 0 is special-cased rather than probed), and `pid_start` -1, which no process
has, so an older spanreed reads the row as stale rather than live. `list_agents` lists it,
`prune_stale` never removes it, a display name resolves to it, and `register_agent(...,
refuse_live_holder=True)` treats its id as held. If its row is missing (an older binary pruned it),
`list_agents` builds one from the record without writing it back.

**Liveness / staleness.** Apart from a local sleeper (above), an agent is *present* iff its `pid` is alive **and** that PID's start-time still matches the `pid_start` captured at registration. Stale entries (PID dead, or PID recycled onto an unrelated process so the start-time no longer matches) get filtered on read and pruned by `prune_stale`. `pid_start` is the process start-time (Linux: clock ticks since boot, from `/proc/<pid>/stat` field 22; macOS: microseconds since the epoch, `kinfo_proc.p_starttime` from `sysctl`); it's the guard against PID reuse. One reader, `agy_platform.start_time`, serves every `pid_start` on the bus: registry rows, peer links, sleeper and request records, and `agy/<pid>.json`. The two forms are never compared with each other: a `pid_start` is only compared on the host that recorded it, and a mirrored row carries this host's bridge pid and start time, not the peer's. When it can't be read at registration it is `null`, and liveness falls back to a bare PID-alive check. The same holds for a `null` already on disk, such as a macOS row written before spanreed read start times there ([#31](https://github.com/Monkopedia/spanreed/issues/31)). A recorded start time that cannot be read later does not match, so the entry reads stale. (`agy/<pid>.json` is stricter about deleting; see its **Stale** rule.) A zombie keeps its pid and start time until it is reaped, so it still reads as present on both platforms.

**Mixed versions on one Mac.** A spanreed older than that change reads no start time on macOS, so to it every non-`null` `pid_start` fails to match: it treats rows, links and sleeper runners recorded by a newer spanreed as stale, and mail it sends to an awake sleeper would launch a second Claude on the same conversation. After upgrading on macOS, restart everything still running the old code: sessions (their MCP servers), `conjoin`, Codex workers and sleepers.

**A `pid` of 1 is unknown, never alive**, the same as `pid` 0. Pid 1 is init on Linux and launchd on macOS: it never exits and its start time never changes, so neither check above can ever fail for it, and a row recording it would be listed forever, whether `pid_start` was captured or is `null`. Such rows come from the `getppid()` fallback (see "What `pid` means") when the parent had already exited and the process was reparented to pid 1. Every liveness reader shares this rule (`is_stale`, `process_is_alive`, `runner_is_alive`, `peer_link_state`), so a link or sleeper runner recorded as pid 1 also reads as dead. **Known limitation:** a Claude, or a `spanreed codex` worker, that genuinely runs as pid 1, as the entrypoint of a container, reads as stale and is never listed. This fails closed on purpose: a stale entry announces itself by disappearing, while a pid-1 entry that read live could never be falsified.

There is **no `last_seen` TTL**: agents do not heartbeat on a timer (wasteful wakeups), so a live-but-quiet agent is never flagged stale. `last_seen` is retained as informational metadata (when the agent last registered/renewed), not as a liveness signal.

**`last_seen` is not evidence of anything, and reading it as though it were has already cost a debugging session.** Issue #55 reported a row whose `last_seen` was from the previous day while the process had 22h50m of uptime and was actively working. That is the design behaving correctly — the field is written at registration and never renewed — but it *reads* like a dead agent, which is how it became supporting evidence for a wrong conclusion. Two rules follow, and both are enforced rather than merely stated:

- No code infers liveness, staleness, or reachability from `last_seen`. Nothing in `store.py` does today; `is_stale` is PID-only by construction.
- Every surface that *prints* `last_seen` prints the caveat next to it. `spanreed list` says so in words under the agent list.

One exception worth naming because it looks like a violation: a **mirrored `@peer` entry's** `last_seen` is set to the moment of the sync that produced it, so for those rows it does track recency — of the sync, not of the agent. The peer record (below) is the honest place to read sync recency from.

### `inboxes/<agent_id>.jsonl`

One JSON message per line, append-only. Schema matches the `Message` Pydantic model in `src/spanreed/protocol.py`:

```json
{"msg_id": "...", "from_agent": "...", "to_agent": "...", "body": "...", "ts": "...", "in_reply_to": null}
```

JSON keys match Python field names exactly (no aliasing) — `from` is reserved in Python, and the asymmetry of `from`/`to` ↔ `from_agent`/`to_agent` was an unnecessary footgun.

A line can be **torn**: a writer killed mid-line or a disk that fills leaves a line with no trailing newline, and the next append is glued onto it (the causes are in `store.py`'s module docstring). Nothing repairs it. Readers differ in what they do with it, and the only one this section fixes is delivery: the bridge's `append_message` dedups by reading just each line's `msg_id`, and treats a line that does not parse (including one that is not valid UTF-8) as having none, so a torn line never stops a cross-host message from landing ([#134](https://github.com/Monkopedia/spanreed/issues/134)). The cost is that a message glued onto a torn line is not seen by the dedup, so a resend of it is appended again; it is then the first readable copy. What `recv_messages` and `wait_for_reply` should do with such a line is open (see [`open-questions.md`](open-questions.md)); today they raise.

### `cursors/<session_id>`

Plain text file containing the last-delivered `msg_id` for this session. Used on session restart to replay any messages that arrived while the session was down.

Despite the name, **no Claude session writes one.** The writers are Codex workers (keyed by agent
id) and `conjoin` bridges (keyed `.bridge.<inbox>`). A Claude session's Monitor is `tail -n 0`, and
a sleeper replays from its record's `read_through`, which is checked against the transcript. So
adopting a running agent as a sleeper has no cursor to take over, and leaves this directory alone.

### `peers/<host>.json` — peer records

One record per peer host a `spanreed conjoin` bridge has ever attached here. Written by the bridge process, read by everything else (`spanreed list`, the `list_peers` MCP tool, and the recipient resolver). Schema = the `PeerLink` model in `src/spanreed/protocol.py`:

```json
{
  "host": "adolin",
  "role": "connect",
  "bridge_pid": 4242,
  "bridge_pid_start": 8675309,
  "attached_at": "2026-09-16T12:00:00Z",
  "last_frame_at": "2026-09-16T13:03:01Z",
  "last_registry_at": "2026-09-16T13:03:00Z",
  "last_registry_agents": 4,
  "peer_registry_rows": 5,
  "peer_stale_rows": 1,
  "registry_syncs": 1208,
  "registry_requests_sent": 1,
  "detached_at": null,
  "stopping_at": null,
  "note": null,
  "bridge_features": ["sleeper-ops"],
  "peer_features": ["sleeper-ops"]
}
```

`bridge_features` and `peer_features` belong to #86. `bridge_features` is what **this** host's
bridge process supports; it is `null` on a record written by a `spanreed` older than the field.
`peer_features` is what the peer listed in its `hello`, and is `null` when its `hello` had no
`features` field (a peer too old to say), or one that was not a list of strings (noted on the
record). The CLI reads both before it writes a remote sleeper request (#86), so
neither an older peer nor an older `conjoin` already running here can swallow one silently.
The bridge checks `peer_features` too: it sends no request to a peer that did not list
`sleeper-ops`, and notes on the record each request it holds back. A held request never sent
(`.json`) expires unsent; one already sent over an earlier link (`.sent`) is not resent, and its
outcome is unknown to this host.

**Liveness of a link is the bridge PID**, computed exactly as `is_stale` computes an agent's — PID alive *and* start-time matching. This is not a second liveness model: a mirrored `@host` registry entry records the bridge's PID for the same reason, so link state and mirrored-agent state can never disagree. On the connect end that PID is `conjoin`'s, which outlives a dropped link. A link is in one of three states ([#34](https://github.com/Monkopedia/spanreed/issues/34)):

| state | test | mail for the peer |
|---|---|---|
| **attached** | pid live, `detached_at` null, `stopping_at` null | forwarded continuously |
| **reconnecting** | pid live, `detached_at` set, `stopping_at` null, `role` `connect` | queued; the reconnect drains it |
| **stopped** | `stopping_at` set, or pid dead (or recycled), or a `serve` record with `detached_at` set | refused |

`detached_at` records that a **link** dropped, never that a process ended: a bridge killed with `SIGKILL` never writes anything, so `detached_at == null` must never be read as "attached". A serve end has no reconnect loop and exits with its link, so a detached serve record is stopped even in the moment before its process exits.

`stopping_at` records that a `conjoin` has **begun a clean exit**, and it is checked before the pid. A clean exit runs in this order: teardown writes `detached_at`, the reconnect loop clears the process's mirrored rows, and the process exits — measured at 15–30 ms after the clear. Judged by pid alone, that last stretch read as reconnecting with the rows already gone, so a send landing in it was told the reconnect would forward it. `conjoin` therefore writes `stopping_at` **before** it clears any row: a SIGTERM that lands while the link is up writes it in the same record write as `detached_at`, and the reconnect loop's exit path writes it on every record it owns (a stop during backoff, or `--max-reconnects` giving up) before the clear. There is no moment at which the rows are gone and the link reads as reconnecting. The field is never cleared by the process that set it — a later write from the same bridge process carries it forward — and the next `conjoin` writes a fresh record under its own pid. It is absent (`null`) on records written by an older `spanreed`, which then fall back to the pid test alone, as before.

**Records are kept after teardown, never deleted.** "A bridge to this host was up and is now gone" is a diagnosis; deleting the file makes it indistinguishable from "no bridge was ever configured", and those have different remedies.

The field that matters is `last_registry_at`. `null` means this host has **never** received a registry snapshot from that peer — the exact state issue #55 was reported for, in which none of the peer's agents are addressable while messages still cross the bridge normally in both directions. The states a reader must be able to tell apart:

| state | reads as | remedy |
|---|---|---|
| no record for the host | no bridge was ever started for it here | `spanreed conjoin <host>` |
| record present, `bridge_pid` dead or `stopping_at` set | no bridge is running; mail for the host is refused | restart `conjoin` |
| `connect` record, `detached_at` set, `stopping_at` null, `bridge_pid` live | `conjoin` is reconnecting; mail for the host queues | none needed; check the link if it persists |
| attached, `last_registry_at` null | the peer is not advertising | check `spanreed list` **on the peer** |
| attached, `last_registry_agents` 0 | the peer answered and has nothing live | fix the peer's own agents; `peer_registry_rows`/`peer_stale_rows` say whether they exist but fail its liveness check |

`peer_registry_rows` / `peer_stale_rows` are `null` from a peer running a `spanreed` older than this scheme — `null` means "that peer cannot tell us", which is distinct from `0`.

### `agy/<pid>.json` — Antigravity session records

*Built, except the parts the hooks and the waker write* (#140, stage 1; [`architecture.md`](architecture.md#antigravity-sessions)). One
record per `spanreed agy` launch. `<pid>` is the launcher's pid, which becomes `agy`'s at the
`exec`. The launcher writes the record, the waker and the plugin's hooks update it, and each
write is atomic (temp file, then rename) under `agy/<pid>.lock`.

```json
{
  "pid": 2009701,
  "pid_start": 8675309,
  "agent_id": "agent-agy-spanreed",
  "cwd": "/home/me/git/spanreed",
  "started_at": "2026-12-10T19:57:16Z",
  "agy_path": "/home/me/.local/bin/agy",
  "agy_version": "1.5.28",
  "version_tested": true,
  "waker_pid": 2009702,
  "waker_pid_start": 8675310,
  "port": 35535,
  "probe": {"heartbeat": "pass", "token_enforced": "pass", "send_method": "pass",
            "send_fields": "pass", "get_conversation": "pass"},
  "wake": "on",
  "lock_table": "available",
  "running_since": null,
  "note": null,
  "conversation_id": "b9433e85-5a8e-420a-9036-db1f736bf839",
  "conversation_seen_at": "2026-12-10T19:58:03Z",
  "conversation_seen_by": "SessionStart",
  "announced_through": "<msg_id or null>",
  "reannounce_checked": "<msg_id, \"\" or null>",
  "notice_pending": {"through": "<msg_id>", "invocation_num": 3,
                     "conversation_id": "b9433e85-5a8e-420a-9036-db1f736bf839"},
  "inbox_size_seen": {"offset": 48213, "inode": 1835121},
  "rings_undelivered": 0,
  "last_ring_at": "2026-12-10T19:58:49Z"
}
```

- **The token is never in this file.** It is in `agy/<pid>.token`, alone, mode `0600`, so the
  record can be printed. Nothing logs either.
- **Keyed by pid, not by conversation.** The conversation in one `agy` process changes with
  `/clear` and `/resume`, and none exists before the first prompt (findings.md, Test 15). So the
  conversation is a field that the hooks rewrite. The pid and its start time are what stay fixed
  for the session's life.
- **Stale** only on a definite answer: `kill(pid, 0)` reports no such process, or `pid_start` is
  read and does not match. A liveness read that cannot answer never makes the record stale, and
  nothing is deleted on it (architecture.md, "Linux and macOS"). `pid_start` and
  `waker_pid_start` are written and compared in one form per platform: `/proc/<pid>/stat` field
  22 on Linux, `kinfo_proc.p_starttime` from `sysctl` on macOS. The registry row's own
  `pid_start` has the same form, from the same reader, but stays under the bus-wide rule
  ("Liveness"), where a read that cannot answer does not match.
  The waker deletes the record, the token, the lock, `.fast` and `.read` when `agy` has exited. A stale set
  left by a crash is deleted by the next `spanreed agy` or `spanreed list` (built). The log is kept.
- `lock_table` is `available` or `unavailable: <reason>`, set by the waker at launch from its
  lock-reader self-test, in the same write that sets `wake` to `off` when unavailable. Only
  this field, never a hook's own failed read, switches the hooks to the conversation-id
  fallback.
- `port`, `probe` and `conversation_*` are `null` until known. `probe` records each check as
  `pass` or as the reason it failed (architecture.md, "Version policy").
- `announced_through` is the committed delivery marker: the last inbox `msg_id` that a hook
  injected as a notice into a model call that is **known to have run**. It is the only record of
  delivery. After the launcher's first value, only the hooks write it, and a ring never moves it
  (`architecture.md`, "Delivery"). It is not a read cursor: the agent reads with `recv_messages`
  as it chooses. The launcher sets it to the inbox's last `msg_id` **before** it writes the
  registry row, so pre-launch mail is not replayed and nothing that arrives before the waker's
  first read is missed. `null` means the inbox was empty at launch, so every line is new. A
  `msg_id` no longer in the inbox also means every line is new.
- `reannounce_checked` is the `announced_through` value whose unread check is done (G19,
  owner decision #171). The check asks whether the session's own agent has fetched that mail:
  `agy/<pid>.read`, which only the session's MCP server writes, holds the last `msg_id`
  `recv_messages` returned to that agent (in an `agy` session, under the G12 parent rule, for
  its own `agent_id` only). It is done once that marker is at or past `announced_through`, or
  when the first PreInvocation (`invocationNum` 0) of a turn finds it still behind and shows a
  reminder: an ordinary notice (pending, then committed or rolled back) listing only the lines
  past the later of the read marker and `reannounce_checked`, with that as its `since_msg_id`.
  So each message is re-announced at most once. The launcher sets it to the launch point: the
  same value as `announced_through`, or `""` when the inbox was empty, so pre-launch mail is
  never listed. A read marker not in the inbox is ignored; a `reannounce_checked` not in the
  inbox, or `null` (a record from before this field), cannot place the floor, so that check is
  marked done with no reminder. Only the hooks write it. While `announced_through` differs from
  it, `.fast` is not written, so every event takes the Python path. Nothing rings for it.
- `notice_pending` is the notice the PreInvocation hook last injected and has not yet seen run:
  its last line (`through`), its call's `invocation_num`, and the `conversation_id` it went to.
  The hook records it only after it has printed and flushed the notice, and only while its 3 s
  deadline, counted from the process's start, has not passed. Only events from that
  conversation settle it, and the hook writes a settlement at once, before it reads the inbox. A PreInvocation with a higher
  `invocationNum`, or Stop with `NO_TOOL_CALL`, commits it (`announced_through` = `through`).
  Stop with any other reason, a PreInvocation with any other `invocationNum` (0, equal, or
  lower), or a change of the recorded conversation, rolls it back: it is set to `null`, and so is
  `inbox_size_seen`. Events from a conversation that is neither the recorded one nor the newly
  open one are ignored (`architecture.md`, "The conversation rule"), except that an ignored
  event from the pending notice's own conversation that would roll it back (`invocationNum` 0,
  or Stop with any reason but `NO_TOOL_CALL`) still does. The launcher sets it to
  `null`. The waker counts pending lines as undelivered.
- `inbox_size_seen` is `{"offset": <bytes>, "inode": <n>}`: the byte offset just past the last
  complete line the hook **read** when it last brought the marker, committed or pending, to that
  point, taken from that read and never from a later `stat`, and the inbox's inode at the time.
  It is written only in that same record write. A rollback sets it to `null`, and so does the
  launcher. The Python hook exits early only when `notice_pending` is `null`, `inbox_size_seen`
  is not `null`, `reannounce_checked` equals `announced_through`, and the inbox's current size
  and inode equal it.
- `.fast` holds `<offset> <inode> <inbox path>` and a newline for the shim. The first two
  fields are in the format `stat -c '%s %i'` (Linux) and `stat -f '%z %i'` (macOS) both print.
  The path is the session's inbox, absolute and last, so it may contain spaces; it is there
  because the shim has no other way to know which inbox to `stat` (owner, #140 comment
  7604317260). It is written atomically (temporary file, then rename). Before
  any record write that sets `notice_pending` or sets `inbox_size_seen` to `null`, `.fast` is
  emptied. It is written only after a record write that leaves `notice_pending` `null`,
  `inbox_size_seen` set, and `reannounce_checked` equal to `announced_through`. A crash between those two writes leaves an older, smaller value, which
  an append-only file never matches again. The shim skips only when it matches
  (`architecture.md`, "Invariants", 3).
- `rings_undelivered` counts rings sent since the count last went back to 0, whatever they
  answered. It goes back to 0 when a hook commits, and whenever a writer sees nothing past the
  marker and nothing pending. At 3, the waker sets `wake` to `off` (G14). `last_ring_at` is when
  the last ring went out, which the waker's backoff (15 s, 60 s, 240 s) counts from.
  While `wake` is `blind`, a ring that got 200 is not counted; only a non-200 or a timeout is
  (G17).
- **Every write to this record**, by any writer, is a read-modify-write of the whole record under
  `agy/<pid>.lock`, then an atomic rename. The hooks wait at most 2 s for the lock, then output
  `{}` and change nothing. The waker waits at most 1 s and skips that cycle. After 3 misses in a
  row it sets `wake` to `blind`. A hook never runs past 4.5 s from its start, and the waker
  never runs a cycle past 15 s; both bounds, and what happens at each, are in
  `architecture.md` ("Invariants", 2, and "Committing a notice").
- `wake` is chosen each cycle by the order in `architecture.md` ("How wake is chosen"). Every
  return to a live state is derived from `version_tested` and `probe`, which do not change
  within a process, so no earlier state is stored. `off` is terminal for the process.
- `running_since` is when the waker first read `RUNNING` in the current run of such reads, and
  `null` otherwise. `stalled` is set 10 minutes after the later of `running_since` and the
  arrival of the oldest line past `announced_through`, pending lines included (G18). The waker
  owns it. While the waker cannot take the record lock, the `blind` it reports ("record lock
  held") is written to the registry row only.
- `waker_pid` / `waker_pid_start` are the double-forked waker's, recorded by the launcher.

**The wake call** that the waker sends, and the probe calls, are specified in `architecture.md`
("Delivery", "Version policy"). They are `agy`'s undocumented API, not spanreed's wire format,
so they are not restated here. The doorbell text is for the model to read, and nothing parses
it.

**Hooks** (built, #140 stage 2). The plugin's `hooks.json` runs `exec spanreed agy-hook session-start|stop` and, for
PreInvocation, `exec ./pre-invocation.sh`, a POSIX `sh` shim that reads `agy/<pid>.fast` and either prints `{}` or `exec`s
`spanreed agy-hook pre-invocation` (G16). Each command starts with `exec`, so the hook's parent is `agy` whatever `/bin/sh` is. Each reads `agy`'s hook JSON on stdin and writes `{}` or
`{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}` to stdout. The notice text, and the waker's doorbell, end with "If you don't already know how to handle inbound bus messages, read the policy at `<state_root>/disposition-policy.md`, then act on it.", with the state root spelled out. A reminder (G19, #171) is the same notice for the lines past its floor (see `reannounce_checked`), starting "spanreed: reminder: the mail through <announced_through> was announced earlier and has not been read with recv_messages; anything listed after <announced_through> is new." A SessionStart
that finds no session writes `{"injectSteps": [{"errorMessage": {"userMessage": "..."}}]}`
instead, a line for the person that the model does not read. `agy` parses that
output strictly (protojson), so no other key may appear.

## MCP tool surface

Implemented in `src/spanreed/mcp_server.py` via the `mcp` SDK's `MCPServer` (`mcp.server.mcpserver`; this was `FastMCP` in `mcp` 1.x, removed in 2.0):

- `register_agent(name, working_dir, pid, agent_id?) -> Agent` — upsert by id if supplied; preserves existing `focus` on upsert.
- `deregister_agent(agent_id) -> {ok: true}`
- `list_agents(include_stale=false) -> [Agent, ...]` — Agent records include `focus` and `status` fields. Shows only what **this** host knows: a peer's agents appear as `<id>@<host>` and only after that peer's bridge has synced. An agent missing from this list is not evidence it has stopped — see `list_peers`.
- `list_peers() -> [PeerLink, ...]` — every cross-host bridge this bus has, attached or not, with when each last synced its registry. Read alongside `list_agents`: the two together distinguish "that agent is gone" from "this host has never been told about that host's agents", which `list_agents` alone cannot.
- `send_message(from_agent, to_agent, body, in_reply_to?) -> Message + {delivered_to_live_session, delivery}` — `to_agent` is **validated against the registry** (see "Recipient resolution" below). The result carries two extra keys beyond the `Message`: `delivered_to_live_session` (bool) and `delivery` (a full sentence explaining it). Returning without an error means *appended*, not *read*.
- `recv_messages(agent_id, since_msg_id?) -> [Message, ...]` — in an `agy` session's own MCP server, reading its own agent's inbox, a non-empty result also writes `agy/<pid>.read` (the last `msg_id` returned; see "`agy/<pid>.json`"). A failed write does not fail the read.
- `wait_for_reply(agent_id, in_reply_to, timeout_s) -> Message | null` — blocks up to `timeout_s`. Considers **all** messages in the inbox, not only ones arriving after the call: a matching reply already present is returned immediately. Deliberate — skipping pre-existing matches lost any reply that landed between the caller's `send_message` and this call. Callers therefore need no `recv_messages` first.
- `set_focus(focus) -> Agent | null` — set/clear the calling session's focus (uses derived identity); `null` if not registered. Empty string clears.
- `set_status(status) -> Agent | null` — set the calling session's status (one of `idle | working | needs_input | blocked`); `null` if not registered. Pull-only (does not notify). Always functional regardless of the `status_tracking` flag.
- `set_name(name) -> Agent | null` — rename the calling session's display name. `agent_id` does NOT change; only the human-readable name does. Persists across re-registration.
- `request_focus_update(agent_id, timeout_s=30) -> str | null` — send a `[FOCUS_UPDATE_REQUEST]` message to a peer, wait for their reply, return the reply body. Convention: the recipient's policy says to call `set_focus` with their current focus and reply with that text.

**A tool's error reaches the agent in full.** spanreed's errors say what to do next (call
`list_agents`, start the bridge to a named host, why this session can't sleep), so every tool
re-raises whatever it raised as a `ToolError` with the original message. Since mcp 2.1 any other
exception arrives at the client only as "Error executing tool <name>", with the guidance gone
(found in the review of #103). `tests/integration/test_mcp_transport.py` checks the text over the
real stdio transport.

### Recipient resolution

`send_message`'s `to_agent` is resolved against the registry before anything is written. A bare `open(path, "a")` creates an inbox for any string, so an unvalidated recipient means a message lost into a file nothing tails, with success reported to the sender.

Resolution, in order:

1. **An exact `agent_id`** — used as-is, **stale included**. An id is canonical, and a session that is merely restarting must keep accepting mail that waits for it. (The sender is still told it was not delivered to a running session; see below.) **Except a mirrored `<id>@<host>` row whose owner pid is dead**: no `conjoin` for that host is running, so nothing would forward the mail, and the send **raises**, saying no bridge is running to deliver it ([#34](https://github.com/Monkopedia/spanreed/issues/34)). This is the killed-`conjoin` case, whose rows linger because its exit never ran. **So is a row whose host's peer record reads `stopped` and names the row's owner** (its `bridge_pid` and start time match the row's) while that owner still lives: a clean exit writes `stopping_at` a few milliseconds before it clears its rows, and in that window the resolver refuses, as the table above says, rather than accept a send the verdict would then report as having no bridge ([#122](https://github.com/Monkopedia/spanreed/issues/122)). **The exception:** a row owned by a different live bridge resolves as before, even when the record reads `stopped`: both ends of a bridge write `peers/<host>.json`, so when `conjoin` runs in both directions this host's `connect` bridge and the peer's `serve` bridge share the record, and one of them stopping says nothing about rows the other mirrored. Such a send is accepted, yet its verdict, which judges by the record, may still say `NOT DELIVERED: NO BRIDGE IS RUNNING` although the other bridge forwards the mail; see "Two bridges sharing one host's peer record" in [`open-questions.md`](open-questions.md). This narrows the window; it does not close it. A `conjoin` that stops after the check but before the append is not caught here; see "Delivery is not resolution" below for what that send gets. A `conjoin` that is only reconnecting keeps its pid, and its rows, alive.
2. **A display name matching exactly one LIVE agent** — resolves to that agent's id.
3. **A display name matching several live agents** — ambiguous, raises.
4. **A display name matching only agents whose session has exited** — **raises**. This is issue #55's silent-loss case: two dead rows shared a display name with a live agent, a send to that name resolved to a dead local inbox, and the sender was told it succeeded. A stopped session is never a name-resolution target; addressing one requires its exact id.
5. **Anything else** — raises, with a message that distinguishes *no such agent* from *this host has no synced registry for that host*.

**Step 5's message is part of the spec, not an implementation detail.** Before #55 there was one message — "…is not a registered agent_id or display name. Call list_agents to find the recipient's agent_id." — and for an `<id>@<host>` address whose peer had never synced, that remedy is actively misleading: `list_agents` returns nothing for that host and so *confirms* the false conclusion that the agent is gone. Three days were lost to it. An address naming a host is therefore diagnosed against that host's peer record, producing seven distinct messages: unknown bare id, no bridge to that host, no bridge running (its `conjoin` ended), bridge reconnecting with the id absent from its last snapshot, bridge attached but never synced, bridge synced but advertising zero agents, and bridge healthy with the id genuinely unknown. Only the first still says "Call list_agents".

### Delivery is not resolution

`send_message` returning normally means the message was appended. Whether anyone will read it is a separate question, answered by `delivered_to_live_session`:

- `true` — a live local session is tailing that inbox, or (for a mirrored `<id>@<host>` inbox) an attached bridge will forward it.
- `false` — the message is **queued**. The recipient's session has exited, or the `conjoin` for its host is running but reconnecting (`delivery` begins `QUEUED, BRIDGE RECONNECTING` and says when the link dropped and when it last connected). `delivery` explains which.

A send to a host with no `conjoin` running is refused at resolution (above), so it never reaches a verdict. The exception is a `conjoin` that stops after the send resolved, whether before or after the append: this is where the resolver's refusal ends and the verdict takes over. It cannot be closed by the resolver, because the check and the append run in the sender's process while the mark and the clear run in `conjoin`'s, and `_PEER_WRITE_LOCK` is a lock inside one process; holding the check and the append together against the stop would take a lock shared across processes, which nothing takes. Such a send is accepted, not refused. (A send can also resolve and then get a `NO BRIDGE IS RUNNING` verdict when two live bridges share the host's peer record and the one it names stops; see "Two bridges sharing one host's peer record" in [`open-questions.md`](open-questions.md).) If the `conjoin` was killed, its rows linger with a dead owner. If it exited cleanly, it marked its record `stopping_at`, then cleared its rows, then exited; a verdict taken after the mark reads its link as stopped even while its pid is still alive, and one taken before the mark finds the row and a link still attached or reconnecting, which was true when it was taken. Either way the verdict is judged by the host's bridge, not by the row, and once the stop is visible it reads `NOT DELIVERED: NO BRIDGE IS RUNNING`: the message waits in the outbound `inboxes/<id>@<host>.jsonl` and goes out when the next `conjoin` to that host attaches, because a bridge forwards every `*@<host>` inbox whether or not a registry row names it ([#34](https://github.com/Monkopedia/spanreed/issues/34)).

Queuing rather than refusing is deliberate: a restarting session picks its mail up. Reporting that as plain success is not — the CLI exits **3** for it (`spanreed send`), and the MCP tool's docstring directs the agent to check the flag and say "queued" rather than "sent".

A recipient that cannot be resolved at all is different again: nothing is written and the CLI exits **2**, printing the resolver's diagnosis to stderr as a plain message. The MCP tool still **raises** there — the exception text is what its caller sees — but a traceback on a terminal buries the sentence the human is meant to act on.

## Focus

Agents may set an optional `focus` field describing what they're currently working on. Free-form text, no length cap. Self-set only — agents control their own focus.

- Set by the agent: via `set_focus` (MCP) or `spanreed focus "..."` (CLI).
- Cleared by passing empty string / `None` / `--clear`.
- Surfaces in `list_agents` so peers see it at a glance.
- **Preserved across re-registration** — restarting Claude Code doesn't wipe the focus the agent set last session.

For pull-mode queries (e.g., a peer's listed focus seems stale or absent), use `request_focus_update` to ping them. The convention message body begins with `[FOCUS_UPDATE_REQUEST]`; the plugin's monitor description teaches Claude how to respond.

## Status

Agents may report a `status` describing how much human attention they need — one of (ordered by escalating need):

| status | meaning | needs human? |
|---|---|---|
| `idle` | registered, not actively working | no |
| `working` | actively making progress | no |
| `needs_input` | wants a human decision/answer; may still proceed | soft |
| `blocked` | stopped; cannot continue without a human | hard |

"Who needs a human" is `status ∈ {needs_input, blocked}`. Properties:

- Set by the agent via `set_status` (MCP) or `spanreed status <level>` (CLI). Self-set only.
- **Pull, not push** — setting status writes the registry and surfaces in `list_agents`; it does **not** notify any peer.
- **Reset to `null` on re-registration** (unlike `focus`, which is preserved) — a fresh session isn't `blocked` just because the last one was; a stale status would mislead the fleet view. `null` = not reported.
- `idle` is **best-effort**: an agent stops running exactly when it goes idle, so it can't reliably report that transition (there is no Stop hook). The human-need levels (`needs_input`/`blocked`) are reliable because the agent declares them while active.

### `status_tracking` toggle

Status tracking is **off by default** and enabled bus-wide via `spanreed status-tracking on` (persisted in `<state_root>/config.json` as `{"status_tracking": true}`). The flag gates **only** whether `session-start` injects the status-maintenance instruction into agent context — so a bus with tracking off pays zero context tokens for the feature. `set_status` itself always works regardless of the flag; when off, agents simply aren't told to maintain status and `list_agents` shows `status: null`.

The instruction binds status to actions the agent already takes rather than relying on willpower: it directs the agent to (a) set `working`/`idle` as an explicit **first action on resume** (catching the resumed-mid-work case), (b) set `needs_input`/`blocked` at the same moment it escalates per disposition rule 4, and (c) set `idle` on completion. Auto-inferring status from bus activity was considered and rejected — status is a *semantic* declaration (only the agent knows `blocked` vs `working`), activity-inference can't produce `needs_input`/`blocked` and would mismark an active-but-quiet agent as idle, and every variant reintroduces the timer/wakeup model the liveness design rejected. The complementary lever is the urithiru workflow playbooks, which call `set_status` at their own task transitions.

## Activity log

An opt-in, append-only timeline of `focus` and `status` transitions, intended to
be dumped and summarized (e.g. piped into an LLM for a daily "what did my agents
do" digest). Spanreed only **emits** the log; summarization is the caller's job —
no LLM dependency lives in the bus.

- **Opt-in**, off by default: `spanreed activity-log on` (persisted in
  `config.json` as `{"activity_log": true}`). When off, nothing is written — zero
  cost, same model as `status_tracking`.
- When on, `set_focus` and `set_status` append one record **per genuine change**
  (a no-op re-set of the same value is not logged; clearing focus logs `value: null`).
- Records go to a single fleet-wide `activity-log.jsonl` under the state root —
  one file to pipe for a whole-fleet digest. One JSON object per line:

```json
{"ts":"2026-06-22T14:30:01Z","agent_id":"agent-a4d87503","name":"kodemirror","kind":"focus","value":"vim-scroll bug cluster"}
```

  `kind` is `focus` or `status`; `value` is the new focus text / status (`null`
  for a cleared focus). `name` is captured at write time so a digest reads
  "kodemirror did X" rather than a hex id. Schema = the `ActivityRecord` model in
  `src/spanreed/protocol.py`.

- Read with `spanreed log`, which emits matching records as JSON lines:
  `--since` takes a relative age (`24h`/`30m`/`7d`) or an ISO-8601 timestamp;
  `--agent` filters by `agent_id` **or** display name. Example digest pipeline:
  `spanreed log --since 24h | <llm summarize prompt>`.

Retention/rotation and cross-host replication (whether a conjoined peer's
transitions appear in the local log) are open — see
[`open-questions.md`](open-questions.md).

## Identity model

Agents are addressed by `agent_id`. An id is **minted** from the directory a session starts in, and thereafter **belongs to the session**, not to the directory.

### Minting (`session-start`, `register`)

- Default: `agent_id = "agent-" + sha256(absolute_cwd)[:8]`. Display name = basename of cwd.
- Override: `SPANREED_AGENT_NAME` env var → `agent_id = "agent-<name>"`, display name = `<name>`. The resulting id must be legal (see **Agent id syntax** below); an override containing `@`, `/`, or a space is refused at derivation rather than producing an id that later misroutes.

**Built (Antigravity sessions, #140; G12 in `open-questions.md`):** `SPANREED_AGY_SESSION=<pid>`
comes before every other rule, in both `derive_agent_identity` and `session_agent_identity`, but
**only when `<pid>` is the caller's parent** (`os.getppid()`) and `agy/<pid>.json` exists and is
live. Then the id is that record's `agent_id`. `spanreed agy` sets the variable, and not
`SPANREED_AGENT_NAME`, which a `claude` started from the agent's shell would inherit and then
use to register over the `agy` session's row (`session-start` upserts unconditionally; #123).
The plugin's hooks and MCP server are children of `agy` and pass the parent check. A `claude`
started under `agy` does not, and nor does a command the agent runs in its shell, which resolves
as an unanchored caller.

**Built (Antigravity sessions, #140; G13):** the launcher also sets `SPANREED_AGY_STAT`
to `gnu` (Linux) or `bsd` (macOS). Only the PreInvocation shim reads it, to choose its `stat`
form without forking; it carries no identity.

**Designed, not built (adopting a running agent, A7 in `open-questions.md`):** a sleeper's runner also sets `SPANREED_AGENT_ID`, which outranks `SPANREED_AGENT_NAME`, so an adopted sleeper whose id is not `agent-<name>` comes back under its own id. It must be a legal unqualified id. For every other sleeper it equals `agent-<name>`, so nothing changes. It applies at **both** places that read the override: the minting rule above (`derive_agent_identity`), and precedence 1 of "Resolving" below (`session_agent_identity`), which returns on `SPANREED_AGENT_NAME` without consulting the minting rule. `architecture.md` ("Name and id come apart") lists every caller of each.

v1 limitation: two Claude Code sessions started in the same cwd share an agent — fine for the typical one-session-per-repo workflow.

### Resolving (every other command)

Re-deriving from the cwd is only correct while the session stands where it started. A session that `cd`s — into a subdirectory, a sibling repo, or a git worktree — derives a **different** id, and every id it derives is a real, reachable address, so nothing errors:

- If the drifted-to id is unregistered, replies raise on the sender's side and the conversation ends without either party learning why.
- If it is registered but **stale**, replies are accepted and written to an inbox no monitor tails.
- If it is registered and **live**, replies are delivered to a **different agent**. This is not hypothetical: on a bus with an agent rooted at `~/git`, any peer that `cd`s to `~/git` derives that agent's id, and the reply to its message lands in that agent's inbox.

So identity is resolved against the session, in this order:

1. `SPANREED_AGENT_NAME`, if set — an explicit override outranks everything. (Designed, not built: `SPANREED_AGENT_ID`, when set, outranks it here too; see the override above. Built (#140): `SPANREED_AGY_SESSION` outranks both, but only when its pid is the caller's parent and has a live `agy/<pid>.json`, whose `agent_id` is then the answer; see the Antigravity paragraph under "Minting".)
2. The registry entry whose `pid` is `$CLAUDE_PID`, if exactly one **live** entry matches. A session's *own* entry records that value (see "What `pid` means" below), which is what makes the lookup work. Not every writer does (the table in "What `pid` means" lists each one that does not), so this is a lookup that usually succeeds, not an invariant the store guarantees. A `$CLAUDE_PID` that is not a positive integer written in decimal digits matches nothing, `0` included: an asleep sleeper's row carries `pid` 0 by design (see `registry.json` above), so an anchor of 0 would otherwise adopt that sleeper's identity.
3. Otherwise, the cwd derivation above. This is the path for a human running `spanreed` at a terminal, who has no session to belong to; it is also what a session gets before its hook has run.

**Stale entries are excluded from (2), and that exclusion is load-bearing.** `$CLAUDE_PID` is the caller's own ancestor, so it is alive by construction — which means the only staleness a *matching* entry can carry is a `pid_start` mismatch, i.e. precisely pid reuse. Admitting stale entries therefore buys nothing and costs everything: an abandoned agent whose pid the OS later recycled onto a live session would be adopted as that session's identity, and the drift warning below would assert it was correct. A session mid-restart is not a counter-example — its entry still holds the *old*, dead pid, so it cannot match the new one either way.

**Residual, and this spec should not soften it.** Where `pid_start` could not be read at registration, or the row was written on macOS before spanreed read start times there, `is_stale` falls back to a bare PID-alive check and accepts a small reuse risk — see its docstring. The *probability* of reuse is unchanged by anything here. The *consequence* is not: before identity was resolved this way, no code path turned a missing `pid_start` into a wrong `agent_id`. This resolver creates that path. That is introduced, not merely inherited. On macOS the guard was inert for every row until [#31](https://github.com/Monkopedia/spanreed/issues/31); it now runs there as on Linux, and the residual is only the rows with a `null` `pid_start`. Where the guard could not run, the drift warning says so.

Ambiguity is refused, not guessed: if two entries claim the pid, (2) is skipped.

When (2) fires and disagrees with (3), the command **prints the disagreement to stderr** and proceeds under the registered identity. Correcting silently would leave the agent still believing what `pwd` told it.

The MCP server needs none of this: it is a per-session process whose own cwd is fixed at spawn, so a `cd` inside the session cannot move it. The drift was only ever reachable through the CLI.

This is a change in kind, worth stating plainly: minting still needs no shared state — `derive_agent_identity` is a pure function of cwd and env, which is what let the hook and the Monitor agree without coordinating. **Resolving does read shared state**, because once a session can leave the directory it started in, its identity stops being a property of that directory and has to be looked up somewhere. The registry is that somewhere, and it already existed.

`CLAUDE_PID` is an undocumented Claude Code environment variable and not every spawned process receives it (MCP servers do not). Where it is absent, resolution degrades to the cwd answer — silently, and indistinguishably from a human at a terminal. The surfaces that need the anchor (the CLI, the Monitor) do have it today; if that ever stops being true, the drift returns with no signal.

**Renaming after the fact**: the cwd-derived name is often unhelpful (e.g. "git" when cwd is `~/git`). Agents can call `set_name` (MCP) or `spanreed name "..."` (CLI) at any time to set a more descriptive display name. The `agent_id` doesn't change, so message routing keeps working. Renames persist across session restarts thanks to the upsert-preserve behavior in `register_agent`.

### What `pid` means

`pid` is **the claude pid of the process whose liveness the entry tracks.** Settled by the owner on 2026-08-23 (issue #29), which also declined a `session_pid`/`pid` split and a separate remote marker as unnecessary once the field has a single meaning.

**The invariant: a row written for this session's own id, from inside a session, records `$CLAUDE_PID`.** That is the claude process, so the row is live exactly while the session is. Every other writer is an exemption, and each exemption is a row of the table below rather than a paragraph after it. The table is keyed on one question: *is the id being written this session's own?* That is the question #23, #29 and #37 each turned on. How the writer arrived at the id is not a column, because keying on it made rows overlap (#38).

The anchor has two states, and every writer that reads it treats them the same way:

- **anchored**: `$CLAUDE_PID` is a positive integer written in decimal digits. The check is Python's `str.isdecimal`, so any Unicode decimal digit counts, not only ASCII: `١٢` (Arabic-Indic) anchors as pid 12. This has been so since #94.
- **unanchored**: `$CLAUDE_PID` is unset, or anything else (`0`, `-1`, `²`, `12x`). Such a value matches no row and is never recorded (#94).

Pid 1 is anchored and is recorded as given, but liveness reads the row as stale (see **No writer can usefully record pid 1** below).

| writer | is the id this session's own? | anchored | unanchored | because |
|---|---|---|---|---|
| `session-start` (the SessionStart hook) | **yes**: it mints the id | `$CLAUDE_PID` | `getppid()` | the invariant. With `SPANREED_AGENT_NAME` set the id is `agent-<name>`, and the pid is chosen the same way, even when the override was inherited from a parent session. Whether it should be is open: [#123](https://github.com/Monkopedia/spanreed/issues/123). |
| `spanreed register`, pid defaulted | **yes, or refused**: anchored, it writes only when no other live row holds the anchor (the *ours* and *ambiguous* guards below), so afterwards the row written is the one the anchor finds. This holds for `--agent-id` naming another id too. The exception is `$CLAUDE_PID=1`: that row reads stale (see **No writer can usefully record pid 1** below), resolution skips stale rows, and the caller resolves to its cwd-derived id instead. | `$CLAUDE_PID` | `getppid()` | the invariant. Unanchored there is no session, and the parent shell is the closest proxy (below). The *theirs* guard refuses in both columns when the target id is live under another pid. |
| `spanreed register --pid N` | **the caller asserts it** | `N` | `N` | an explicit pid is how a caller says whose liveness the row tracks. No guard runs. |
| `_ensure_registered` (`focus`/`status`/`name` find no row), cwd-derived id | **unknown**: the anchor did not settle the id. Either it found no live row, or it found two or more live rows holding it, which resolution treats as ambiguous and skips (see "Resolving"). Either way the id came from the cwd, so it may be another directory's, or it may be this session's own, before anything has registered it (a session standing in its start directory with the plugin installed mid-session) | `getppid()`, **exemption** | `getppid()` | it fails closed. The stub lives exactly as long as the parent process whose pid it records. Anchored (inside a session), that parent is the Bash tool's shell, so the stub is gone when the tool call ends. Unanchored, for a human at a terminal, it is their interactive shell, so the stub is listed by `list_agents` for as long as that shell runs, which is the intended human path. Recording the anchor on an id that is not ours would never decay: `is_stale` would confirm it, and resolution would then find two live rows claiming one pid. When the id is in fact ours, the cost is one short-lived stub, and the next `session-start` or `register` writes the real row. |
| `_ensure_registered`, `SPANREED_AGENT_NAME` set | **asserted, not known**: the override names the id, but it is inherited by child processes and nothing authenticates it | `getppid()`, **exemption** | `getppid()` | owner decision, 2026-11-25 (#38). Recording the anchor would let a child session that inherited the override stamp its own liveness onto the parent's id, which fails open. The cost, anchored (inside a session): a stub created this way is gone from `list_agents` once the Bash tool's shell exits, and the anchor never finds it. Unanchored, for a human at a terminal, the stub records their interactive shell and is listed for as long as that shell runs. A row that `session-start` wrote for the same id is unaffected. |
| mirrored `<id>@<host>` (the bridge) | **no**: a remote agent's | the bridge's pid | the bridge's pid | the remote pid means nothing locally. The bridge's liveness is that row's liveness (see "Mirrored registry entries"). |
| a sleeper's row while asleep (`create_sleeper`) | **no session exists** | `0` | `0` | an asleep sleeper has no process, and its record decides presence (see `registry.json` above). This is why an anchor of `0` must match nothing. When it wakes, its Claude's `session-start` writes the row under the first row of this table. |
| a Codex worker (`spanreed codex`) | **no Claude session**: the worker process is the agent | `os.getpid()` | `os.getpid()` | the worker's liveness is the row's. |
| an Antigravity session (`spanreed agy`; #140) | **no Claude session**: the `agy` process is the agent | `os.getpid()` before the `exec` | `os.getpid()` before the `exec` | `exec` keeps the pid and the start time, so this is the `agy` process. Its liveness is the row's. The plugin's hooks never write the row. |
| the MCP `register_agent` tool | **open: [#39](https://github.com/Monkopedia/spanreed/issues/39)** | the caller's `pid`, unchecked | the caller's `pid`, unchecked | MCP server processes receive no `$CLAUDE_PID`, so the tool cannot apply the invariant. Whether it should anchor on `getppid()` at server start or require an explicit pid is #39, which is undecided. This row records current behaviour, not a decision. |

`tests/unit/test_pid_invariant.py` runs every row under every anchor state (unset, `770001`, `0`, `-1`, `²`, `1`). A change to any row changes a case there, and the two belong in the same commit.

**No writer can usefully record pid 1**, because liveness treats it as unknown (see "Liveness / staleness"). A `getppid()` fallback that returns 1 (the parent had already exited) writes a row that is stale from the start, which is the same fail-closed outcome as a doomed shell pid, so the writers record it rather than refusing. An explicit `--pid 1` or `$CLAUDE_PID=1` is accepted and likewise reads as stale; this is the container limitation noted there.

`getppid()` **for a human at a terminal** is the least-wrong proxy in the absence of an anchor, not a definition. A script, `make` recipe, cron job or CI step invoking `spanreed` gets a parent that dies at end-of-line — structurally the same pathology as the Bash-tool case below. It is kept because it fails *closed*: such an entry vanishes on its own rather than asserting a liveness that is not there. Do not build on "the shell is the human".

**This is what the field *means*; it is not an invariant the store enforces.** `register_agent` — both the `StateStore` method and the MCP tool (`mcp_server.py`) — takes `pid` and `agent_id` from its caller and validates neither. The table is the set of conventions spanreed's own writers follow, and any caller passing an explicit `pid` (the MCP tool, the bridge, `--pid`) is outside them by design, because an explicit pid is the documented way to say "I know whose liveness this is." A reader must not infer from this section that a registry entry's `pid` has been checked.

**`getppid()` is not a substitute for the anchor inside a session.** Under a Bash tool the parent is an ephemeral `zsh`, alive for the length of one command, and an entry written that way is not a correct value that decays but *the wrong value at the moment of writing*. Its symptoms are that the agent silently disappears from `list_agents` while running normally, and that identity resolution falls back to the cwd with no warning, because a wrong pid is indistinguishable from an unregistered session. The `_ensure_registered` rows use it anyway, on purpose, because there the id is not known to be ours.

That `getppid()` is no substitute for the anchor applies to the SessionStart hook too, which is where it is least obvious. `hooks.json` declares `"type": "command"`; a shell running a **single simple command** `exec`s it in place rather than forking, which is why `getppid()` there returned the claude process at all. Adding `|| true` to that command line makes the shell fork, and every session from that moment registers a pid that dies with the hook — silently, with nothing failing. Measured in `sh`, `dash`, `bash` and `zsh` on Arch Linux. Ubuntu's `dash` 0.5.12 forks even for a single simple command (findings.md, Test 20), so there the claude process is not the parent at all; `$CLAUDE_PID` is why this does not matter for Claude Code's hook.

A redirection (`spanreed session-start 2>/dev/null`) forks **only under bash**; `dash` and `zsh` still exec in place. So how fragile the old behaviour was depended on which shell runs hooks — which this project neither controls nor has measured. **That uncertainty is the argument for the change, not against it:** an invariant that holds or fails depending on the host's `/bin/sh` is not one to build identity on. Reading `$CLAUDE_PID` removes the dependency; **do not reintroduce `getppid()` here on the grounds that it "works".**

**`spanreed register` refuses to default the pid in three cases**, exiting non-zero and writing nothing. `--pid` bypasses all of them, by design: it is how a caller says "I know whose liveness this is", and the command that repairs any of these states must not be blocked by the state it repairs.

| guard | refused when | because |
|---|---|---|
| **ours** | a live entry already holds `$CLAUDE_PID` under a different `agent_id` | defaulting would put our liveness on a second entry that is not ours |
| **theirs** | the target `agent_id` is already registered and live under another pid | defaulting would overwrite a running agent: they fall back to a cwd-derived id and we resolve as them |
| **ambiguous** | several live entries claim `$CLAUDE_PID` | the registry is already ambiguous about who owns it; adding another is not a repair |

*ours* and *theirs* are the same test applied to each operand, and guarding only *ours* left *theirs* open. Refer to these by name below, not by position — a sentence that says "the first two" is one inserted row away from meaning something else. From inside a session there is no correct default: `getppid()` is a shell that dies with the command, and `$CLAUDE_PID` is the *registrar's* process, which would stamp the registrar's liveness onto someone else's entry. Of those two defaulting strategies the anchor is the worse — it fails **open**, reading healthy indefinitely, with `is_stale` actively confirming it because pid-alive and `pid_start` both hold of the wrong process. A dead shell pid at least announces itself by vanishing. Refuse rather than guess, per the same rule the bridge applies to an invalid host label.

**`theirs` is not gated on the anchor**, so it fires for a human at a terminal too — overwriting a running agent is wrong whoever is typing. *ours* and *ambiguous* can only fire inside a session, since both are about `$CLAUDE_PID`.

**Live entries only, in all three.** An entry with a dead pid is #29's victim state rather than a running agent to protect, and a session repairing its own must not be blocked by the corruption it is repairing.

The *ours* guard is deliberately on the **anchor** and not on the resolver's answer. Asking "does this differ from the id I resolve to?" conflates *not mine* with *differs from the cwd answer*, and gets both directions wrong once an entry is corrupt: it refuses a session's own repair (#29's victim, whose entry holds a dead pid) while allowing a drifted `register` with no `--agent-id` to mint a fresh id under the live pid. An **empty** anchor — no live entry claims our pid — is positive evidence that nothing live is being taken over, which is what makes first registration and repair safe.

**`register_agent` upsert semantics**: when called with an already-registered `agent_id`, `pid`, `pid_start`, and `last_seen` are updated, `status` is reset to `null` (see Status above — a fresh session isn't `blocked` because the last one was), and `name`, `working_dir`, and `focus` are preserved. A `name` passed on re-registration is therefore ignored; renaming is `set_name`'s job. This is what makes in-session customizations (set_name, set_focus) sticky across the SessionStart hook firing on every restart.

## CLI surface

The `spanreed` CLI wraps the same operations for shell/script use and is what the plugin's hook + monitor invoke:

| Command | Purpose |
|---|---|
| `spanreed agent-id` | Print this session's deterministic agent_id |
| `spanreed inbox-path AGENT` | Print the inbox file path for an id |
| `spanreed register [...]` | Upsert this session into the registry |
| `spanreed deregister AGENT` | Remove an agent |
| `spanreed list [--include-stale] [--json]` | Report the bus: agents **and** every cross-host bridge with its sync state. Human-readable by default; `--json` emits the bare agent array (the pre-peer-record output) for scripts |
| `spanreed send --to AGENT --body BODY [--from F] [--in-reply-to ID]` | Post a message. Exit **0** = a live session (or an attached bridge) is watching that inbox; **2** = the recipient could not be resolved and nothing was written (the resolver's diagnosis goes to stderr as a message, not a traceback); **3** = written but only queued, reason on stderr |
| `spanreed recv AGENT [--since ID]` | Dump an agent's inbox |
| `spanreed inbox-watch` | `tail -F` this session's inbox (plugin Monitor). In a sleeper (`SPANREED_SLEEPER=1`) it first replays every line after the record's `read_through` that the transcript shows Claude has not received, one line every 3 s, then tails from the line after the last one it looked at |
| `spanreed session-start` | Register + emit SessionStart hook JSON (plugin hook) |
| `spanreed status [LEVEL]` | Set this session's status (`idle\|working\|needs_input\|blocked`), or show it |
| `spanreed status-tracking [on\|off]` | Enable/disable bus-wide status tracking, or show the setting |
| `spanreed activity-log [on\|off]` | Enable/disable bus-wide activity logging, or show the setting |
| `spanreed log [--since AGE] [--agent ID\|NAME]` | Dump the activity log as JSON lines |
| `spanreed codex --name N --cwd DIR [--model M] [--effort E] [--mode MODE] [--instructions TEXT]` | Run a Codex worker: a headless bus agent that turns inbound mail into `codex` turns. `--cwd` is required and has no default. |
| `spanreed sleeper create --name N --cwd DIR --permission-mode MODE [--model M] [--idle-timeout T] [--trust] [-- CLAUDE_ARGS...]` | Record a sleeper. Anything after `--` is stored as `claude_args` and passed to `claude` verbatim on every launch, after spanreed's own flags; only allowlisted flags are accepted (note that `--debug-file` writes wherever its path points, with the user's permissions; `--mcp-config`, `--strict-mcp-config`, `--append-system-prompt`, `--append-system-prompt-file`, `--system-prompt`, `--disallowed-tools`, `--effort`, `--fallback-model`, `--verbose`, `--debug-file`, `--name`), each with the number of values it takes. Anything else, including a bare word, is refused. It starts asleep and nothing is launched until its first mail or `wake`. `--trust` first marks `DIR` trusted in Claude Code's state file (`projects.<DIR>.hasTrustDialogAccepted`), so the first launch is not stopped by its trust dialog; without it, an untrusted `DIR` is warned about here and in `sleeper list`. Resolves `claude` and `spanreed` on the caller's PATH, for every later launch. Refuses a name held by a present agent's id or display name, or by an existing sleeper |
| `spanreed sleeper create --name N --cwd DIR --session-id UUID [--agent-id ID] --permission-mode MODE [...]` | *Designed, not built.* Make a stopped agent a sleeper, keeping its conversation (`--session-id`: the first launch is `--resume`) and its bus id (`--agent-id`: inbox and addresses unchanged). The owner stops the agent first: `create` refuses while the id's registry row is live, while any process tails the id's inbox, or while a live `~/.claude/sessions/<pid>.json` names the session id or (for a cwd-derived id) the cwd, or while a live `claude` process holds the transcript open (the refusal names the pid). No other record may hold the id or the session id, checked again under the registry lock. The transcript must exist and be readable, and its cwd must match `--cwd`. The permission mode is required, as on every create, and nothing is copied from the old session. `read_through` starts after the last inbox line, up to the inbox snapshot taken after the liveness checks, under the sleeper lock, that the transcript shows as delivered; every later line not delivered, including mail that arrived after the agent was stopped, is replayed by a wake at once. Undelivered lines before that are listed as history. Background launches in the transcript with no completion are listed as a warning, and do not refuse. Refused with `--host`. No `--adopt AGENT` form in v1. See `architecture.md`, "Adopting a running agent" |
| `spanreed sleeper list [--json]` | Every sleeper's record: state (`ASLEEP`, `AWAKE`, `SLEEPING`, with `(runner dead)` when its runner is gone), settings, last wake failure, skipped lines |
| `spanreed sleeper retire N` | Delete an asleep sleeper's record and row. Its inbox is kept |
| `spanreed sleeper wake N` | Wake it by hand, by the same path a message takes. Exit 1 if the wake failed (the reason is printed and recorded) |
| `spanreed sleeper attach N` | `tmux attach` to the sleeper's current session, whatever its generation |
| `spanreed sleeper create\|list\|wake\|sleep\|retire --host PEER ... [--timeout S]` | *Built (#86); not yet run between real hosts.* Run the operation on a conjoined peer, through this host's bridge to it. Arguments are sent as typed and validated again by the peer; `create --cwd` must be absolute or start with `~`. `--timeout` is at most 600 s and is also the request's lifetime: it is never sent or resent after it. Output is the peer's, each line prefixed `[PEER] `. Exit 0 ok; 1 it ran on the peer and failed; 2 nothing was run (no bridge, a bridge or peer too old, bad argument, timed out before sending, expired); 3 sent, outcome unknown; 4 refused by the peer. A reply this host cannot read is never exit 0. `attach --host` prints the ssh command to run instead (exit 2). The rest of the behaviour is in `architecture.md`, "The commands" |
| `spanreed sleeper remote-access show\|on\|off` | *Built (#86).* One switch per machine, off by default: while on, every conjoined peer may manage this host's sleepers, which lets it **run commands as this user**: roughly the access ssh gives, but in both directions, and transitive, since conjoining with someone trusts their entire bus and network (see `architecture.md`, "What turning it on grants"). `on` refuses unless stdin is a TTY and this host's label is typed back, a guard against accidents, not against agents, since any process running as the user can write the `config.json` key itself. It records `PATH` for remote creates. Read per request |
| `spanreed agy [--name N] [-- AGY_ARGS...]` | *Built (#140).* Run an interactive Antigravity CLI session on the bus. It checks `agy --version` against the tested list (an untested version gets a warning, never a refusal), registers `agent-<N>` (`--name` defaults to `agy-<basename of cwd>`; refused while a live row holds the id under another pid), writes a token and a session record under `agy/`, double-forks the waker, and `exec`s `agy` with `ANTIGRAVITY_SERVER_CSRF_TOKEN` and `SPANREED_AGY_SESSION` set. Arguments after `--` go to `agy` verbatim. The waker rings the session with a doorbell when mail arrives. See `architecture.md`, "Antigravity sessions" |
| `spanreed agy --doctor [--pid P]` | *Built (#140, stage 3; the throwaway server needs whatever `agy` itself needs to start, such as `GEMINI_API_KEY` when `settings.json` names the Gemini provider).* Run the version check, the plugin check and the behavioural probe against a throwaway `agy` started with no prompt (no model call), or against running session `P`. Also runs the platform checks `ports`, `lock_table`, `liveness`, `hook_start` and `stat` (architecture.md, "Linux and macOS"), the validation path on macOS. Prints each check by name with pass or fail and what it means; an untested `agy` version, or a plugin version that does not match the package's, prints WARN and does not fail the exit code |
| `spanreed agy-hook session-start\|stop\|pre-invocation` | *Built (#140, stage 2).* Plumbing for the spanreed plugin's `agy` hooks. Not for people |
| `spanreed conjoin HOST` | Bridge this bus to a peer's over a persistent SSH pipe (`--serve` is the remote plumbing end) |

## Cross-host bridge wire-format

The SSH bus-bridge (design rationale in [`architecture.md`](architecture.md)) connects two local buses over one persistent duplex pipe. This section specifies the on-the-wire details.

### Host-qualified agent ids

Global identity is `agent-X@homehost`. On its **home** host the agent keeps its bare `agent-X` id (unchanged — local traffic and the existing tools are untouched). On a **foreign** host it appears as `agent-X@home`. `@` unambiguously marks "remote, routed via the bridge" because it is **refused** in every locally minted or registered id — enforced, not assumed. (This sentence used to say `@` was "not otherwise legal in a generated `agent_id` (those are `agent-<hex>`)", which was false: `SPANREED_AGENT_NAME` mints `agent-<name>` for any name, so `worker@adolin` produced a *local* agent that the bridge treated as remote and a peer's sync then deleted. #12.) `@` is filesystem-safe, so `inboxes/agent-X@home.jsonl` is a normal inbox file.

**Agent id syntax.** An id is one part, or a local part and a host joined by exactly one `@`. Each part is a leading ASCII letter or digit followed by letters, digits, `.`, `_`, or `-`; the whole id is at most 200 characters. Where it is checked:

- **Where an id is minted or registered** — the `SPANREED_AGENT_NAME` derivation, `register_agent`, and a Codex worker's `--name` — only a *local* id is legal: `@` is refused.
- **Where a peer's ids arrive** — a `registry` frame — each advertised id must be a bare local id; the bridge adds the `@<host>` itself.
- **Where an id becomes a path** — every inbox read or write, and the CLI's `inbox-path` / `inbox-watch` — local or qualified ids are legal, and anything else raises.

The charset is what makes the path safe: with no `/` and a leading letter or digit, no id can name a file outside `inboxes/`.

### Mirrored registry entries

For each live agent on the peer, the bridge writes a registry entry on the local host:

```json
{
  "agent_id": "agent-X@hostB",
  "name": "...",
  "working_dir": "...",
  "pid": <bridge's own pid>,
  "pid_start": <bridge's own start-time>,
  "focus": "...",
  "status": "...",
  "sleeper": "asleep"
}
```

`sleeper` is carried through as the peer advertised it. A peer advertises its asleep sleepers
along with its live agents, since mail is what wakes them. A mirrored sleeper is present exactly
while the bridge is, like any mirrored row: this host has no record for it.

Both self-set presence fields are carried through: `focus` and `status` are mirrored from the peer's entry as-is, so a remote agent's `needs_input`/`blocked` is visible to a local `list_agents` scan. They inherit the same bounded staleness as everything else in the snapshot — a change on the peer (including the `status` reset on re-registration) reaches the mirror on the next registry sync.

`pid`/`pid_start` are the **bridge process's**, not the remote process's (whose PID is meaningless locally). So `is_stale` treats a mirrored entry as live exactly while that process is alive. On the connect end it is `conjoin`, which outlives a dropped link: its mirrored entries stay live and addressable while it reconnects, and it removes every entry it owns when it exits ([#34](https://github.com/Monkopedia/spanreed/issues/34)). If it is killed instead, its entries go stale and drop out of `list_agents`, and a send to one is refused. On the serve end the process ends with its link and removes its entries at teardown. The bridge refreshes the set on each registry sync from the peer (adding new agents, removing departed ones).

### Inbox-as-outbound-queue

A message addressed to `agent-X@hostB` is delivered by the normal `send_message` path into `inboxes/agent-X@hostB.jsonl` on the local host. The bridge tails all `*@<peer>` inboxes (tracking position with a `cursors/` marker per inbox, so a restart resumes without re-sending) and forwards new lines over the pipe.

### Pipe frames

**Frames carry no version, and compatibility is structural.** `hello` announces
`{"kind", "host"}`, plus an optional `features` list (#86) of
capabilities (never a version), so two hosts running different `spanreed`
versions agree only by the shape of what they send. That is a decision, not an
oversight, and it puts two obligations on every receiver:

- A receiver **MUST ignore an unrecognised `kind`.** A frame from a newer peer
  is not a fault and must not be recorded as one, or every mixed-version bridge
  accumulates notes about working correctly. Pinned by
  `test_an_unknown_frame_kind_is_ignored_and_leaves_no_note`.
- A receiver **MUST NOT let a frame it cannot model terminate the reader.**
  Drop it, note it, keep reading. This is the direct lesson of #55: a
  version-skewed `registry` frame raised inside the reader thread and killed
  it, after which mail kept flowing in both directions while nothing was
  ingested — a bridge that looks healthy from every angle except the one that
  matters. Pinned by
  `test_a_malformed_registry_does_not_stop_later_delivery`.

Optional fields follow the same rule from the other side: a field a peer is too
old to send reads as `null`, never as a zero value. `local_rows` absent means
"that peer cannot tell us", which is a different claim from "that peer has no
rows", and conflating them is what made "advertised zero agents" and "never
answered" indistinguishable before.

The pipe carries newline-delimited JSON frames, each with a `kind`:

```json
{"kind": "hello", "host": "<the sender's own host label>", "features": ["sleeper-ops"]}
{"kind": "msg", "message": { <Message, addresses in RECEIVER's namespace> }}
{"kind": "registry", "agents": [ <Agent, ...> ], "local_rows": 5, "stale_local_rows": 1}
{"kind": "registry-request"}
{"kind": "ping"}
{"kind": "sleeper-op", "request_id": "<32 hex>", "expires_at": "<UTC>", "op": "<op>", "args": { ... }, "requested_by": "<free text>"}
{"kind": "sleeper-op-result", "request_id": "<32 hex>", "outcome": "<outcome>", "exit": 0, "stdout": "...", "stderr": "...", "records": null}
```

- `msg` — a forwarded bus message. The receiving bridge appends `message` verbatim to `inboxes/<message.to_agent>.jsonl`, unless a line there already carries its `msg_id` (a torn line in that inbox does not stop this; see the inbox format above), **provided `message.to_agent` is a legal id** (see Agent id syntax). A frame whose `to_agent` is not — e.g. `../../x` — is refused and logged, and the reader carries on with the next frame; before #12 it was written wherever the path pointed, including outside the state root.
- `registry` — the sender's current set of live local agents (bare ids, home = sender). The receiver mirrors them per "Mirrored registry entries" above. Sent immediately after the handshake, on every sync tick, and on demand in answer to a `registry-request`.

  `local_rows` and `stale_local_rows` are the counts **behind** the list: how many bare local rows the sender's registry held, and how many of those it judged stale and therefore withheld. Without them an empty `agents` list is indistinguishable on the receiving end from a peer that never answered, and those two faults have different remedies (fix the peer's agents vs. fix the bridge). Both are **optional** — a peer predating them omits them, and the receiver records `null`, which means "cannot tell" rather than zero.

- `registry-request` — "advertise your agents now." Sent by both ends immediately after the handshake, and re-sent on every sync tick by a side that has not yet received a `registry` frame. Answered by the receiving side's **main thread** on its next turn (never by its reader thread, so the single-writer property the framing relies on is preserved).

  This is the pull half of sync, and it exists because the push half alone cannot detect its own failure. Issue #55: sync ran one way in practice, and the starved side had no way to tell "the peer has no agents" from "the peer never spoke" from "I dropped what it said" — all three present as an empty `list_agents`. A peer too old to know this frame ignores it and keeps pushing on its own timer, so the pull is safe against version skew in both directions; a peer that hears it and never answers leaves `registry_requests_sent` climbing against a `null` `last_registry_at`, which is a countable statement of the exact fault.
- `hello` — the sender's own host label, which becomes the `@host` suffix for every id it owns. Sent once, first, by both ends. **Validated on receipt**: alphanumeric at both ends, `.`/`-`/`_` inside, at most 253 characters. The receiver interpolates this value into a filesystem glob when selecting outbound inboxes, so a metacharacter would be a wildcard rather than a name.

  On a label that fails validation the receiver **sends nothing further and closes**. Specifically, it does **not** send a `registry` frame — that frame carries agent ids, display names, absolute working directories, pids and focus text, and a peer whose identity was just rejected must not receive it. `hello` is the only frame a refused peer ever sees, and it was already in flight. The refusal is reported on stderr, naming the rule and the `--label` override; stdout is the pipe and carries nothing but frames.

  A receiver that gives up waiting for `hello` (`--handshake-timeout`) has ended that attempt, and the decision is **final**: a `hello` that arrives afterwards is ignored, so it opens no peer record and the `registry` frame behind it mirrors nothing. Otherwise the late peer's agents would be mirrored, and its link recorded as attached, under the pid of a `conjoin` that had given up on that attempt, and both would read as live and connected (issue #83). Likewise a `registry` frame that a link's reader applies after that link's teardown is ignored, so it cannot replace the mirror a later connection owns, or bring back rows that were cleared (issue #81). A `hello` the receiver accepted before giving up counts as arriving in time, and the link proceeds normally.
  `features` (#86) lists what the sender's bridge process can carry. The only value so far is `sleeper-ops`. Absent means the sender is too old to say, and the receiver records `peer_features: null`; so does a value that is not a list of strings, which is also noted on the peer record. A receiver older than the field reads only `host` from `hello` and ignores it.
- `ping` — keepalive; lets each side detect a dead pipe and lets `connect` trigger reconnect.
- `sleeper-op` (#86; written by `spanreed sleeper ... --host`) — "run this sleeper operation on your host." Sent by the **main thread** of the requesting bridge, from its request spool. Fields:
  - `request_id`: exactly 32 lowercase hex characters, minted by the requester's CLI. It becomes a file name on both hosts, so a frame whose id does not match is refused with no reply, logged as `invalid`, and noted on the peer record.
  - `expires_at`: an ISO 8601 UTC timestamp, the requester's `created_at` plus its timeout (at most 600 s). The requester's bridge never sends or resends the frame after it. The receiver answers a request with no idempotency record and a passed `expires_at` with `expired`, and never runs it; it also answers `expired` for one whose deadline passes while it waits in the queue. An `expires_at` that is missing, unparseable, or more than 600 s plus a 30 s clock allowance ahead of the receiver's clock is `invalid`.
  - `op` and `args`, as typed by the user, never resolved on the requester:

    | `op` | `args` |
    |---|---|
    | `create` | `name`, `cwd` (absolute, or `~`-prefixed for the target's home), `permission_mode`, `model` (or `null`), `idle_timeout` (the string as typed, e.g. `"15m"`, or `null` for the default), `trust` (bool), `claude_args` (list of strings) |
    | `list` | none (`{}`) |
    | `wake`, `sleep`, `retire` | `name` |

  - `requested_by`: who asked, as the requester asserts it (`"<user> on <host>"`, plus the agent id when the CLI ran inside a bus session). Logged, never verified, like `from_agent`.

  The receiver checks the switch (`config.json` `sleeper_remote_access`, one per machine, not keyed by peer), checks `expires_at`, writes its idempotency record (`sleeper-ops/in/<peer>/<request_id>.json`), and queues the operation for a worker thread that runs one at a time. The receiver **validates every field itself** and relies on no check made by the requester: the `cwd` form, `permission_mode`, the claude-args allowlist, `idle_timeout`, the `--trust` refusals and `name` (the list is in `architecture.md`, "Validation on receipt"). A request id it has seen before is **never run twice**: a finished one is answered from the record, a queued or running one is answered when it finishes, and one whose runner died is answered `interrupted`. A fault on the target while handling a request, whether receiving it (reading or writing its record, or its audit line) or running it, is answered `failed` with the exception text and stored in its record if the record can be written (one is created if there was none), so a resend gets the same answer. If the record cannot be written, the bridge process keeps that answer in memory and gives it to resends while it lives, and after a restart the record's own rules apply. A fault on the `invalid` audit line is the exception: an invalid request keeps no record, and a resend is judged invalid before any record is looked up, so its `failed` answer is kept in memory only, given to resends while the bridge process lives, and after a restart a resend is answered `invalid` again. A record already `done` keeps its stored answer, and one that another live bridge process holds is left to that process, which answers it (`architecture.md`, "When things break"). It is never left unanswered. Such a resend is answered from its record before the switch is read, and the switch is read again wherever a request could start (`open-questions.md`, #86 stage 1). The reader never runs an operation itself. The worker belongs to the bridge **process**: under `conjoin` it outlives a dropped link, and a bridge process about to exit starts nothing more and waits up to 90 s (`RETIRE_WAIT_S` plus 30 s) for the operation in flight to store its result. A request that another live bridge process holds is answered once its record turns `done`. A `sleeper-op` is handled whatever the sender's `hello` listed, since sending one shows the sender carries it.
- `sleeper-op-result` (same) — the answer, sent by the target's main thread. `outcome` is one of:

  | `outcome` | meaning | requester exit |
  |---|---|---|
  | `ok` | ran and succeeded | 0 |
  | `failed` | ran, and the target's own checks refused it or it failed, as locally; or a fault on the target while receiving or running it (its record or log failing to read or write), with the exception text and whether it ran | 1 |
  | `interrupted` | the target's bridge ended partway through; the effect may be partial | 1 |
  | `invalid` | malformed `args` or `expires_at`, or an `op` the target does not know (e.g. from a newer requester) | 2 |
  | `expired` | its `expires_at` passed before it started; not run | 2 |
  | `refused` | remote sleeper management is turned off on the target | 4 |

  `exit` is the code the same command would have returned locally, and for an outcome the operation did not produce (`interrupted`, `invalid`, `expired`, `refused`) the requester exit in the table; `stdout` and `stderr` are its output, printed by the requester with each line prefixed `[PEER] `. `records` is the target's `sleeper list --json` array for `op: "list"` and `null` otherwise. Ahead of every answer to a `create` or `retire`, whatever its outcome, the target sends a `registry` frame **before** the result. The requester's mirror is therefore current by the time its CLI returns. The requester writes the result to `sleeper-ops/out/<peer>/<request_id>.reply.json` only if a matching `.sent` file exists; any other result is noted and dropped.

### Address rewriting (done by the sending bridge)

The sender rewrites so the receiver can stay dumb (just append). For a message leaving host `H` toward peer `P`, read from `inboxes/<to>@P.jsonl`:

- `to_agent`: strip `@P` → bare `agent-X` (it is local on `P`).
- `from_agent`: if bare (`agent-Y`, home `H`) → qualify to `agent-Y@H`; if already `agent-Z@Q` (a relayed third party) → leave as-is (but note multi-hop is out of scope for v1, so in practice `from` is always a local agent being qualified).
- `in_reply_to` is an opaque msg_id and is never rewritten.

The inverse holds on receipt: addresses arrive already in the local namespace, so the receiving bridge appends without translation.

## Trust model

See [`architecture.md`](architecture.md#trust-model) for the full discussion. Briefly:

- Monitor descriptions and SessionStart context are **trusted policy** (controlled by the plugin author).
- Monitor stdout signals and message bodies are **untrusted data** (could originate from any agent).
- The bus is a *transport*; it does not impart trust to the contents it carries.
