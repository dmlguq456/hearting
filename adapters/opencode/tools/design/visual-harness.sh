#!/usr/bin/env sh
# OpenCode adapter-owned visual harness wrapper.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if command -v git >/dev/null 2>&1 && ROOT=$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null); then
  :
else
  ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/../../../.." && pwd)
fi

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  cat <<'EOF'
usage: visual-harness.sh <file.html> [--out <dir>] [--viewport <width>x<height>]

Renders an HTML design artifact, captures a screenshot, and reports console
errors. This is an OpenCode adapter-owned wrapper around the shared design checker.
EOF
  exit 0
fi

if [ "${AGENT_HOME:-}" ] && [ -f "$AGENT_HOME/tools/design-mcp/visual-check.mjs" ]; then
  :
elif [ -f "$ROOT/tools/design-mcp/visual-check.mjs" ]; then
  AGENT_HOME=$ROOT
else
  AGENT_HOME=$("$ROOT/adapters/opencode/utilities/agent-home.sh")
fi
export AGENT_HOME

printf 'adapter=opencode\n'
printf 'runtime_surface=adapter-owned-visual-harness\n'
. "$SCRIPT_DIR/../../../../utilities/select-python.sh"
NODE=$("$HEARTING_PYTHON" -B "$SCRIPT_DIR/../../../../tools/install/design_tools_install.py" node) || {
  printf 'status=tool-contract\nreason=node-unavailable\n'
  exit 69
}
exec "$NODE" "$AGENT_HOME/tools/design-mcp/visual-check.mjs" "$@"
