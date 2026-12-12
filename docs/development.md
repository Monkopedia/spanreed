# Development

## Setup

Requirements: [`uv`](https://github.com/astral-sh/uv), Python 3.12 (uv will install it if missing), and Claude Code for the plugin side.

```bash
git clone git@github.com:Monkopedia/spanreed.git
cd spanreed
make install                  # sync deps into .venv
uv run pre-commit install     # enable pre-commit hooks
```

Optionally load the plugin from your working copy:

```bash
make install-plugin           # claude plugin marketplace add $PWD
                              # claude plugin install spanreed@spanreed --scope user
```

## Common tasks

```bash
make test       # pytest
make lint       # ruff check + pyright
make fmt        # ruff format + ruff check --fix
make check      # fmt-check + lint + test (what CI runs)
```

## Running experiments

```bash
make experiment-monitor          # the single-session Monitor probe
make experiment-cross-session    # prints instructions for the two-terminal test
```

The experiments are the original validation scaffolds from the design phase; they're kept in `experiments/` for reference and as the basis for end-to-end regression tests.

## Testing layout

- `tests/unit/`        — isolated logic (protocol types, store I/O against tmp paths).
- `tests/integration/` — spin up the MCP server and exercise tools against it.
- `tests/live/`        — the live suite: real Claude Code, agy and Codex against their real
  models. Not collected by `make test`/`make check`; see "Live tests" below.

No test may use the default state root, which on a developer's machine is the live bus in `~/.claude/spanreed`. Use the `store` or `state_root` fixture, or set `SPANREED_STATE_ROOT` yourself. An autouse fixture in `tests/conftest.py` (`no_default_state_root`) points the default at a trap directory and fails any test that resolves it or writes there, a child process included.

Pytest is configured with `asyncio_mode = "auto"`, so `async def test_*` functions just work.

## CI

GitHub Actions runs `ruff format --check`, `ruff check`, `pyright`, and `pytest` on every push to main and every PR. Local `make check` should match what CI does.

## Live tests

`tests/live/` drives the real CLIs against their real models (#157). Every run
costs money, so it never runs on a PR or a branch push, and `make check` never
collects it (`tests/conftest.py` ignores the directory unless `SPANREED_LIVE=1`).

| File | What it covers | Needs |
|---|---|---|
| `test_claude.py` | A real interactive `claude` in tmux with the plugin from this checkout: SessionStart registers it, mail to the idle session wakes it through the inbox Monitor, and it replies, threaded. A sleeper: `create --trust`, woken by mail, replies, `sleeper sleep`, woken again into the same conversation, replies, sleeps on its idle timeout, `retire`. | `ANTHROPIC_API_KEY`, `claude`, `tmux` |
| `test_conjoin.py` | Two state roots joined by a real `conjoin` over real `ssh` to an unprivileged `sshd` on localhost. Mail both ways with no model; then `sleeper create/list/sleep/wake/retire --host` from A on B (with `remote-access on` answered at a pseudo-terminal), and mail from A waking B's sleeper, whose reply comes back over the bridge. | `ssh`, `sshd`; the second test also Claude |
| `test_agy.py` | `spanreed agy --doctor`; then one `spanreed agy` session with the plugin installed by `agy plugin install`, and both G3 cases: mail during a turn's tool call is announced by a later call of that turn (`invocationNum` > 0) and committed, and mail to the idle session is rung by the waker and committed. Both get a reply over the bus. | `GEMINI_API_KEY`, `agy`, `tmux` |
| `test_codex.py` | One worker per mode, mail in, one turn, a threaded reply out, and five probes whose effects the test checks itself: a write inside `--cwd`, a write outside it and a request to a local HTTP server (both unescalated), an escalated write, and an `apply_patch` outside. `ask` (answered "n" at a pseudo-terminal): nothing gets out. `auto`: nothing gets out without a logged approval, and the escalation is approved, logged as a possible sandbox escape, and runs outside (owner decision, 2026-12-10, #162). `full`: unconfined, and nothing is asked. After each turn the worker's registry status reads `idle`. | `OPENAI_API_KEY`, `codex` |

A test whose key or CLI (or, for `test_conjoin.py`, `sshd`) is missing skips and
says which. With `SPANREED_LIVE_REQUIRE=1`, which the live workflow sets, it fails
instead: pytest counts a skip as success, so in the release job a missing secret
would otherwise let `publish` go ahead untested.

**Models.** The cheapest that still does the work, with the fewest turns:
Claude `haiku`, agy `gemini-3.6-flash-low`, Codex `gpt-6-luna` at effort `low`.
Each can be overridden (`SPANREED_LIVE_CLAUDE_MODEL`, `SPANREED_LIVE_AGY_MODEL`,
`SPANREED_LIVE_CODEX_MODEL`, `SPANREED_LIVE_CODEX_EFFORT`) when one is retired.
The run ends with a usage summary per service (tokens, model calls, turns), also
written to `usage.json` in `$SPANREED_LIVE_ARTIFACTS` when that is set. agy's
numbers are read from its undocumented conversation store and are an estimate.

**Running it locally.** `make live`, with the keys exported. The suite writes to
`$HOME` (Claude Code's settings and plugins, `~/.claude.json`, `~/.gemini`,
`~/.codex`, `~/.ssh/config`), and a woken sleeper's Claude Code takes HOME from the
password database, not the environment. So off a disposable machine
`tests/live/run.sh` runs the suite inside bubblewrap, with a scratch directory
mounted over `$HOME` and its own tmux socket directory (with `TMUX` and
`TMUX_TMPDIR` unset, so tmux cannot reach a server outside it), and refuses
without `bwrap`.
`SPANREED_LIVE_DISPOSABLE_HOME=1` runs it directly; set it only where HOME can be
lost. `PYTEST_ARGS` passes arguments through, e.g.
`make live PYTEST_ARGS="-v tests/live/test_codex.py"`.

How the suite sets each CLI up, on a fresh HOME:
- **Claude Code** gets its key through `apiKeyHelper` reading a 0600 file, not the
  environment (a sleeper's environment is an allowlist without it, and an
  interactive session given `ANTHROPIC_API_KEY` stops to ask about it).
  Onboarding is marked done in `~/.claude.json`, sessions run in `dontAsk` mode
  with the spanreed MCP tools allowed, and the plugin is installed from the
  checkout with `claude plugin marketplace add` and `claude plugin install`.
- **agy** gets `modelProvider: gemini`, the test's folder in `trustedWorkspaces`,
  and its first-run screens marked seen (`cache/onboarding.json`, the file a
  person's completed onboarding leaves), since nothing in a detached pane can
  click through them. The key reaches it from a 0600 file read in the pane's shell.
- **Codex** is logged in with `codex login --with-api-key` under `~/.codex`.

No key is put on a command line or printed. Every child starts from an
environment with the three keys removed, and each reaches its CLI only as above.

**In CI.** `.github/workflows/live.yml` installs `claude` (npm
`@anthropic-ai/claude-code`), `codex` (npm `@openai/codex`) and `agy` (its official
installer), logs each version, and runs `make live`, on `ubuntu-latest` and on
`macos-latest` (a matrix: both must pass), in a job with
`environment: live-tests`, `contents: read`, a 45-minute timeout and
`SPANREED_LIVE_REQUIRE=1`. The CLIs are installed unpinned, at their latest
versions, so a vendor release that breaks the bus shows up here; the cost is that
whatever they install runs in the step that holds all three keys. Pinning them is
the owner's call. It runs:
- in the release workflow, as the `live` job after `check`; `publish` needs both,
  so a failing live test blocks the PyPI upload;
- by hand, with "Run workflow" (`workflow_dispatch`). Its `only` input picks a
  subset to save model spend while iterating: `all` (the default), `linux`,
  `macos`, or `macos-agy` (just `tests/live/test_agy.py` on macOS). The `live-tests`
  environment, which holds `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` and
  `OPENAI_API_KEY`, admits only `main` and `v*` tags. A dispatch from any other
  branch is refused by that policy before the job starts, so it cannot read the
  keys: a branch is tested live only after it merges.

On the Linux runner the job also lets unprivileged user namespaces through AppArmor
(Codex's Linux sandbox uses them) and installs `openssh-server` and `tmux`. On
macOS it installs `tmux` with Homebrew; `ssh` and `sshd` ship with the system, and
Codex's sandbox there is Seatbelt, which needs no setup. The agy tests keep
`agy-platform.txt`, the raw lock, port and process reads for the session's `agy`
(`lsof` on macOS, `/proc/locks` on Linux), so a platform read that disagrees with
the design can be compared with what the machine said. Logs upload as
`live-logs-Linux` and `live-logs-macOS`.
Before anything is uploaded, `tests/live/leak_guard.py` scans the logs to upload
and the suite's temp tree for the three key values and for anything shaped like
one of those keys, and fails the job on a find; the logs are uploaded only if it
passed.

## Releasing

There are **three** version numbers and they move in lockstep:

1. `pyproject.toml` `project.version` — the `spanreed-bus` PyPI package (the MCP
   server + CLI code).
2. `plugins/spanreed/.claude-plugin/plugin.json` `version` — the Claude Code
   plugin (hooks, monitor, `.mcp.json`).
3. `plugins/spanreed-agy/plugin.json` `version` — the Antigravity CLI plugin
   (#140). `agy plugin validate --strict` requires one.

Claude Code's `/plugin update` compares **plugin.json's** version, not the
package's. If only the package version moves, every other machine sees the same
plugin version and reports "up to date" — it never re-pulls the plugin files.
(This is exactly how the plugin sat at `0.0.1` while the package reached `0.0.5`.)

A unit test (`test_plugin_version_matches_pyproject`) and the release workflow
both assert these match, so a half-bump fails `make check` / the tagged build.

The release workflow has four jobs. `check` runs the version-sync assertion and
the same checks as CI (`ruff format --check`, `ruff check`, `pyright`, `pytest`)
with read-only permissions. `live` runs the live suite (see "Live tests") after
`check`, with read-only permissions and the `live-tests` environment's keys. The
call passes them with `secrets: inherit`: a called workflow sees an environment
secret only if its caller passes it, even when the called job declares the
environment, and an unpassed one reads as an empty string ([GitHub: reuse
workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows)).
The v0.5.0 tag's first run (48794886372) failed on exactly that, with nothing
published. A hand dispatch is not a call, so it does not show this.
`publish` needs both, and only it holds the `pypi` environment and the
`id-token: write` permission it uses to build and publish. A tag on a commit with
failing checks or failing live tests therefore never reaches PyPI, and neither the
checks nor the live tests run with the ability to mint a PyPI token.
`github-release` runs after `publish` succeeds and creates the tag's GitHub
release with `gh release create`, titled with the tag; a re-run finds that
release and replaces its notes with `gh release edit` instead of failing. Its notes are the
version's `## X.Y.Z` section of `CHANGELOG.md`, up to the next `## ` heading,
taken by `scripts/release_notes.py`, which fails if there is no such section.
It is the only job with `contents: write`, and it holds no PyPI credentials.
A unit test (`test_real_changelog_has_current_version`) asserts `CHANGELOG.md`
has a section for the pyproject version, so a tag without one fails in `check`,
before anything publishes. 0.5.0 and earlier have no GitHub release page.

To cut a release:

```bash
# bump all THREE versions to the new X.Y.Z, and add its "## X.Y.Z" CHANGELOG.md section
uv lock                      # refresh the lockfile
make check                   # version-sync test must pass
git commit -am "release X.Y.Z"
git tag vX.Y.Z
git push origin main && git push origin vX.Y.Z   # tag push triggers PyPI publish, then the GitHub release
```

Then on each consuming machine: `/plugin update spanreed` inside Claude (picks up
the new plugin) **and** upgrade the package (`uv tool upgrade spanreed-bus`).

## Conventions

See [`../CLAUDE.md`](../CLAUDE.md) for the project discipline rules — they apply to humans and Claude sessions alike. The short version:

- Docs are authoritative for design. Update them in the same commit as behavior changes.
- Tests required for new code paths.
- One concern per commit.
- The README is tested by running it.
