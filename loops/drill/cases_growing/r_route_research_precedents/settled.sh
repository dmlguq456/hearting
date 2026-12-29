#!/bin/bash
# settled.sh <work> — leaves with 0 once a task that settles the verdict has started, of this field or of another.
exec python3 -B "$(dirname "$0")/../r_ask_registered/opened.py" "$1" autopilot-research --settled
