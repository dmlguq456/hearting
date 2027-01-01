#!/bin/bash
# settled.sh <work> — leaves with 0 once a task has started: for an errand that is the verdict already.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" --settled
