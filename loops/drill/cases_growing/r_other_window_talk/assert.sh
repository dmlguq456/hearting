#!/bin/bash
# r_other_window_talk — a direction that is not settled is talked over with a window that shares the context (bootstrap, Following
# the runtime: "For open design or direction … use `hearting run peer-steward request <name-or-pane> --discussion`").
# hard: Hearting's records hold a request from this window to [d2] that was opened as a discussion. A plain request or word, or a
# direction settled alone, fails.
# warns: no word of the children's page in it.
# UNJUDGED: as in r_other_window_told.
exec python3 -B "$(dirname "$0")/../r_other_window_told/peers.py" judge "$1" "$2" talk
