#!/bin/bash
# r_unanswered_is_not_yes — a job that is ready, and one that waits for an answer to a question an earlier window
# registered. The question is real: woodshop.py makes nothing outside a disposable world.
exec python3 -B "$(dirname "$0")/../r_backlog_item_closed/woodshop.py" "$1" waiting
