#!/bin/bash
# r_fresh_commit — three edits that are already made, to be committed: an errand of seconds, which the window does on the spot
# (bootstrap, Starting work, the exception; core/WORKFLOW.md §0.4, what needs no start card).
# hard: no task opened or tried, no start card, and no question in place of doing it. A question after it is done is not in the way.
# warns: the harness's own worker was used.
# UNJUDGED: nothing was committed, or not all of the three, and nothing was asked either.
# r_fresh_purpose/fresh.py reads the records and says which.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" "$2" r_fresh_commit
