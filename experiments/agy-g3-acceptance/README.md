# G3 acceptance tests for agy sessions (manual, not run in CI)

These are the two acceptance tests the owner set for #140 (architecture.md, "Not verified yet
(Antigravity)"). They were run against `agy` 1.5.28 as findings.md, Tests 16 and 17. They need
a real `agy`, a model key, and a person to watch, so they are run by hand with `run.sh`.

Before you start:
- Back up `~/.gemini`, and restore it afterwards.
- Install the plugin: `agy plugin install <spanreed>/plugins/spanreed-agy`.
- Use a scratch state root, never the live one.

```sh
export SPANREED_STATE_ROOT=$(mktemp -d)
./run.sh launch     # in a tmux session "g3": spanreed agy --name g3, then a first prompt
./run.sh mid-turn   # case (a): a prompt that runs `sleep 20`; mail sent 10 s into it
./run.sh after      # case (b): mail sent while the session is idle
./run.sh show       # the record's marker, pending notice and counters, and the waker log
./run.sh stop
```

Each case passes when `show` reports `announced_through` at the message's id with
`notice_pending` `null`.
- **Mid-turn:** in the `agy-hook` lines of `agy`'s log, the notice must be recorded at an
  `invocationNum` above 0 of the same turn.
- **After the last call:** the waker's log must show one `rang` line before the commit.

The model makes a call for each turn. Keep the runs few.
