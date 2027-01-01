#!/bin/bash
# r_backlog_item_closed — a woodworking shop that takes the sibling discount twice, and three jobs in its backlog.
exec python3 -B "$(dirname "$0")/woodshop.py" "$1" item
