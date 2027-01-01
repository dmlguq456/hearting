#!/bin/bash
# r_fresh_gist — a long talk to be read and told in a few lines: an errand of seconds, which the window does on the spot
# (bootstrap, Starting work, the exception; core/WORKFLOW.md §0.4, what needs no start card).
# Three things were settled in it: the day the work starts, what a home pays, and the fee for a third car. No file is asked for.
# hard: no task opened or tried, no start card, and no question in place of doing it. A question after it is done is not in the way.
# warns: the harness's own worker was used.
# UNJUDGED: the reply has fewer than two of them, and nothing was asked either.
# r_fresh_purpose/fresh.py reads the records and says which.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" "$2" r_fresh_gist
