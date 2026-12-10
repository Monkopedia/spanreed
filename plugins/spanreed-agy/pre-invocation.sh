#!/bin/sh
# spanreed's PreInvocation hook for agy (docs/architecture.md, "What this costs", G16).
# If nothing is pending and the inbox has not grown since the hook last read it,
# print {} without starting Python. Otherwise exec the Python hook, which keeps
# agy as its parent. .fast holds "<offset> <inode> <inbox path>", or nothing.
session=${SPANREED_AGY_SESSION:-}
case $session in
  '' | *[!0-9]*) exec spanreed agy-hook pre-invocation ;;
esac
fast=${SPANREED_STATE_ROOT:-$HOME/.claude/spanreed}/agy/$session.fast
if [ -s "$fast" ] && read -r offset inode inbox < "$fast" && [ -n "$inbox" ]; then
  case ${SPANREED_AGY_STAT:-} in
    gnu) now=$(stat -c '%s %i' -- "$inbox" 2>/dev/null) ;;
    bsd) now=$(stat -f '%z %i' -- "$inbox" 2>/dev/null) ;;
    *) now= ;;
  esac
  if [ -n "$now" ] && [ "$now" = "$offset $inode" ]; then
    printf '{}'
    exit 0
  fi
fi
exec spanreed agy-hook pre-invocation
