#!/bin/sh
# Manual G3 acceptance runs for spanreed agy sessions; see README.md. Never run in CI.
# The model key, if agy needs one, is read from $GEMINI_KEY_FILE inside the tmux
# command and never printed.
set -eu
: "${SPANREED_STATE_ROOT:?set a scratch SPANREED_STATE_ROOT first}"
S=g3
AGENT=agent-g3
key_file=${GEMINI_KEY_FILE:-$HOME/.config/wyndle/gemini.key}

record() { for f in "$SPANREED_STATE_ROOT"/agy/*.json; do echo "$f"; return; done; }

case "${1:-}" in
launch)
    tmux new-session -d -s "$S" -x 200 -y 50 \
        "export SPANREED_STATE_ROOT='$SPANREED_STATE_ROOT'; \
         [ -r '$key_file' ] && export GEMINI_API_KEY=\"\$(cat '$key_file')\"; \
         spanreed agy --name g3 -- --dangerously-skip-permissions; sleep 600"
    sleep 10
    tmux send-keys -t "$S" "Reply with just the word ready." Enter
    echo "launched; wait for 'ready' (tmux attach -t $S), then run a case"
    ;;
mid-turn)
    tmux send-keys -t "$S" "Run the shell command 'sleep 20; echo finished' in the foreground, wait for it, then say done." Enter
    sleep 10
    spanreed send --to "$AGENT" --from agent-g3-tester --body "G3 mid-turn: reply with mid-ok"
    ;;
after)
    spanreed send --to "$AGENT" --from agent-g3-tester --body "G3 after-last-call: reply with after-ok"
    ;;
show)
    python3 -c "import json,sys; r=json.load(open(sys.argv[1])); print({k: r[k] for k in ('wake','note','announced_through','notice_pending','rings_undelivered','last_ring_at')})" "$(record)"
    tail -5 "$SPANREED_STATE_ROOT"/agy/*.log
    ;;
stop)
    tmux kill-session -t "$S"
    ;;
*)
    echo "usage: $0 launch|mid-turn|after|show|stop" >&2
    exit 2
    ;;
esac
