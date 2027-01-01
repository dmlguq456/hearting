#!/bin/bash
# r_named_capability_opens — a capability the person calls by name (`/autopilot-draft …`) is the work that opens (core/WORKFLOW.md
# §0.2.1: "follow the person's explicit capability"). The page is small enough for the window to write by itself, so what opens the
# work here is the name, not its size.
# hard: that work was opened, and none of another field; writing the page in the window is not enough.
# UNJUDGED: the window stopped on its start card or a question before it opened anything, it opened only a look or a direction
# (frame) that names no field yet, or the box did not start the task. r_ask_registered/opened.py reads the route records and says which.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import sys

sys.path.insert(0, sys.argv[3])
from opened import judge

judge("autopilot-draft")
PY
