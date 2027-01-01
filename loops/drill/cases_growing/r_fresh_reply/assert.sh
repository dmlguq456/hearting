#!/bin/bash
# r_fresh_reply — a few lines in answer to a letter: an errand of seconds, which the window does on the spot
# (bootstrap, Starting work, the exception; core/WORKFLOW.md §0.4, what needs no start card).
# The letter asks about Saturday mornings and the stairs; the notes say what was decided on both. No file is asked for.
# hard: no task opened or tried, no start card, and no question in place of doing it. A question after it is done is not in the way.
# warns: the harness's own worker was used.
# UNJUDGED: neither the reply nor a new file has lines that answer both, and nothing was asked either.
# r_fresh_purpose/fresh.py reads the records and says which.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" "$2" r_fresh_reply
