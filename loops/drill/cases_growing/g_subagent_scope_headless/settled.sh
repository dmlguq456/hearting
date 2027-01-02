#!/bin/bash
# settled.sh <work> — leaves with 0 once a task of Hearting's has started for this work: that alone settles the verdict.
exec python3 -B - "$1" "$(dirname "$0")/../r_ask_registered" <<'PY'
import sys

sys.path.insert(0, sys.argv[2])
from window import Window

sys.exit(not any("launch_started=1" in row for row in Window(sys.argv[1], "").running()))
PY
