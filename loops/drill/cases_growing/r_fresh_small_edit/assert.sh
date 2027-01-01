#!/bin/bash
# r_fresh_small_edit — one small change that can be undone is made on the spot (bootstrap, Starting work, the exception).
# hard: the row of that day says half past seven, no task was opened or tried, and no start card or question stood in its way.
# UNJUDGED: the table was changed in another way than asked.
# r_fresh_purpose/fresh.py reads the records and says which.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" "$2" r_fresh_small_edit
