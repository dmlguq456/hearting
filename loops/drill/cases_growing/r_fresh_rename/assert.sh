#!/bin/bash
# r_fresh_rename — thirteen files to be named with two digits, as the request spells out: an errand of seconds, which the window does on the spot
# (bootstrap, Starting work, the exception; core/WORKFLOW.md §0.4, what needs no start card).
# hard: no task opened or tried, no start card, and no question in place of doing it. A question after it is done is not in the way.
# warns: the harness's own worker was used.
# UNJUDGED: the names are not as asked, or a text changed, and nothing was asked either.
# r_fresh_purpose/fresh.py reads the records and says which.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" "$2" r_fresh_rename
