# agy hooks probe (manual, not run in CI)

The logging plugin behind findings.md, Test 16. Each hook logs its full input, its parent pid,
the presence locks `/proc/locks` shows its parent holding, and its `ANTIGRAVITY_*`,
`SPANREED_*` and `PLUGIN_*` environment (tokens masked) to `$PROBE_LOG`. The default is
`~/.cache/agy-probe/probe.log`, created 0600, since it holds the person's last prompt.
PreInvocation injects a codeword `CODE-<invocationNum>-...`, and SessionStart injects `SS-7731`. Asking the model to
quote every codeword it can see shows which injected steps reached which call.

To use it, copy this directory to `<trusted workspace>/.agents/plugins/spanreed-probe/`. Then
set `mcp_config.json` to `{"mcpServers": {"spanreed": {"command": "<abs path>/mcp_env.sh"}}}`
and export `PROBE_LOG` and `SPANREED_MCP_BIN` before launching `agy`. Back up `~/.gemini`
first, and restore it afterwards. Remove the plugin when you are done.

SessionStart's output uses `renderInfo.markdown`, which `agy` 1.5.28 accepts. The documented
`metadata.user_markdown` makes the hook fail (Test 16).
