#!/bin/sh
# Run the live suite (tests/live/). See docs/development.md, "Live tests".
#
# The suite writes to $HOME: Claude Code's settings and plugins (~/.claude,
# ~/.claude.json), agy's (~/.gemini), Codex's (~/.codex) and ~/.ssh. A woken
# sleeper's Claude Code takes HOME from the password database, so nothing short
# of a different HOME keeps the suite off a developer's own config. So:
#   - on a disposable machine (CI), SPANREED_LIVE_DISPOSABLE_HOME=1 runs it
#     directly;
#   - anywhere else it runs inside bubblewrap, with a scratch directory mounted
#     over $HOME and a private tmux socket directory (TMUX_TMPDIR is unset, so
#     tmux cannot reach a server outside it), and refuses without bwrap.
#
# Keys come from the environment (ANTHROPIC_API_KEY, GEMINI_API_KEY,
# OPENAI_API_KEY); a test whose key or CLI is missing skips and says which.
# Arguments are passed to pytest.
set -eu

repo=$(cd "$(dirname "$0")/../.." && pwd)
cd "$repo"
export SPANREED_LIVE=1
# The whole suite, unless the arguments name tests themselves.
target=tests/live
for arg in "$@"; do
    case "$arg" in tests/*) target= ;; esac
done

if [ "${SPANREED_LIVE_DISPOSABLE_HOME:-}" = 1 ]; then
    # shellcheck disable=SC2086
    exec uv run pytest $target "$@"
fi

if ! command -v bwrap >/dev/null 2>&1; then
    echo "make live: bwrap (bubblewrap) not found. The live suite writes to \$HOME, so off a" >&2
    echo "disposable machine it runs only inside bwrap with a scratch HOME. Install" >&2
    echo "bubblewrap, or set SPANREED_LIVE_DISPOSABLE_HOME=1 on a machine whose HOME you" >&2
    echo "can lose." >&2
    exit 2
fi

uv sync --frozen --quiet
scratch=$(mktemp -d "${TMPDIR:-/tmp}/spanreed-live.XXXXXX")
mkdir -p "$scratch/home" "$scratch/tmux"
chmod 700 "$scratch/tmux"
# The scratch HOME ends up holding credentials (Codex's auth.json), so it is
# removed afterwards unless SPANREED_LIVE_KEEP=1 asks to keep it for debugging.
if [ "${SPANREED_LIVE_KEEP:-}" = 1 ]; then
    echo "live suite: scratch HOME $scratch/home (kept; it holds credentials)" >&2
else
    trap 'rm -rf "$scratch"' EXIT INT TERM
fi

# Paths under the real HOME that the sandbox still needs, mounted back read-only:
# uv's managed Pythons (the venv's interpreter) and CLIs installed under HOME
# (agy's installer uses ~/.local/bin).
keep=""
for p in "$HOME/.local/share/uv/python" \
    "$(command -v agy 2>/dev/null || true)" "$(command -v codex 2>/dev/null || true)"; do
    case "$p" in
    "$HOME"/*) [ -e "$p" ] && keep="$keep $p" ;;
    esac
done

# Inside bwrap, files owned by root show as owned by nobody, and ssh refuses a
# system config snippet with a "bad" owner, so the snippets are hidden.
hide=""
[ -d /etc/ssh/ssh_config.d ] && hide="--tmpfs /etc/ssh/ssh_config.d"

# $hide, $keep and $target are split into words on purpose (none holds spaces).
# shellcheck disable=SC2046,SC2086
set -- bwrap --dev-bind / / --bind "$scratch/home" "$HOME" $hide \
    --bind "$scratch/tmux" "/tmp/tmux-$(id -u)" \
    $(for p in $keep; do printf ' --ro-bind %s %s' "$(readlink -f "$p")" "$p"; done) \
    --die-with-parent --unsetenv TMUX --unsetenv TMUX_TMPDIR \
    --setenv SPANREED_LIVE_DISPOSABLE_HOME 1 \
    --setenv PATH "$repo/.venv/bin:$PATH" \
    -- "$repo/.venv/bin/python" -m pytest $target "$@"
"$@"
