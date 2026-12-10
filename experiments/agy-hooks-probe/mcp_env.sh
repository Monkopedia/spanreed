#!/bin/sh
{ echo "ppid=$PPID pid=$$"; env | grep -E '^(SPANREED_|ANTIGRAVITY_CONV|PLUGIN_)' ; } > "${PROBE_LOG:-/tmp/agy-probe.log}.mcpenv"
exec "$SPANREED_MCP_BIN"
