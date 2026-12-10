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
- End-to-end with real Claude Code stays manual for now; the experiments serve as the smoke test.

No test may use the default state root, which on a developer's machine is the live bus in `~/.claude/spanreed`. Use the `store` or `state_root` fixture, or set `SPANREED_STATE_ROOT` yourself. An autouse fixture in `tests/conftest.py` (`no_default_state_root`) points the default at a trap directory and fails any test that resolves it or writes there, a child process included.

Pytest is configured with `asyncio_mode = "auto"`, so `async def test_*` functions just work.

## CI

GitHub Actions runs `ruff format --check`, `ruff check`, `pyright`, and `pytest` on every push to main and every PR. Local `make check` should match what CI does.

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

The release workflow has two jobs. `check` runs the version-sync assertion and
the same checks as CI (`ruff format --check`, `ruff check`, `pyright`, `pytest`)
with read-only permissions. `publish` needs `check`, and only it holds the `pypi`
environment and the `id-token: write` permission it uses to build and publish.
A tag on a commit with failing checks therefore never reaches PyPI, and the
checks never run with the ability to mint a PyPI token.

To cut a release:

```bash
# bump BOTH versions to the new X.Y.Z
uv lock                      # refresh the lockfile
make check                   # version-sync test must pass
git commit -am "release X.Y.Z"
git tag vX.Y.Z
git push origin main && git push origin vX.Y.Z   # tag push triggers PyPI publish
```

Then on each consuming machine: `/plugin update spanreed` inside Claude (picks up
the new plugin) **and** upgrade the package (`uv tool upgrade spanreed-bus`).

## Conventions

See [`../CLAUDE.md`](../CLAUDE.md) for the project discipline rules — they apply to humans and Claude sessions alike. The short version:

- Docs are authoritative for design. Update them in the same commit as behavior changes.
- Tests required for new code paths.
- One concern per commit.
- The README is tested by running it.
