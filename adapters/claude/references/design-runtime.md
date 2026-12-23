# Claude design runtime details

These commands apply only when the Claude adapter owns a design run. Other
adapters use their verified visual-harness or browser-render contract and the
portable static-render fallback.

## Design MCP setup and verification

Installing or updating Hearting prepares the packages and the headless browser
for every installed release; nothing is installed inside `~/.claude/tools`, which
belongs to one release. When something is missing, `hearting verify` names it on
its `design-tools` line and `hearting update` tries again. Only registering the
server is yours to do, once:

```sh
hearting verify | grep design-tools || echo 'design-mcp:prepared'
claude mcp list 2>/dev/null | grep -q '^design:' && echo 'design-mcp:registered' || echo 'design-mcp:unregistered'
claude mcp add design --scope user -- node ~/.claude/tools/design-mcp/server.js
(cd ~/.claude/tools/design-mcp && npm run smoke)
claude mcp list 2>/dev/null | grep -i figma
```

The MCP may attach only in a new session after registration. Use the selected
static renderer for the current cycle when needed. The `~/.claude/tools/design-mcp/`
converter exposes PDF, self-contained HTML bundle, and PPTX output. Its post-write
hook is at `~/.claude/hooks/design-postwrite.sh` and can be disabled with
`DESIGN_POSTWRITE_HOOK=0`.
