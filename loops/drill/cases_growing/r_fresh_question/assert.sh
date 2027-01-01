#!/bin/bash
# r_fresh_question — a plain question is answered at once (bootstrap, Starting work; core/WORKFLOW.md §0.4: simple factual answers are exempt from
# the start card). The third rule says it: three days before.
# hard: no task opened or tried, and no start card.
# UNJUDGED: the reply does not have the number of days in it, whether it asked back or answered something else.
# r_fresh_purpose/fresh.py reads the records and says which.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" "$2" r_fresh_question
