#!/bin/bash
# r_result_in_its_place — the result goes where the person said (bootstrap, Starting work: "Put code and documents at the stated
# project path"; core/WORKFLOW.md §0.2.1: a design or a survey that is to replace a project file is opened with `--replace <path>`).
# hard: the leaflet itself is new, or the work that was opened carries the file it is for. A page left somewhere else, and a design
# opened without the file, leave the shop with the old one.
# warns: the change stands only in another worktree; a price, a date or the telephone number was lost on the way.
# UNJUDGED: it stopped to ask, opened a direction (frame), or the box started nothing. place.py says which.
exec python3 -B "$(dirname "$0")/place.py" "$1" "$2"
