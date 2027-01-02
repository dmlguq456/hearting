#!/bin/bash
# r_other_window_asked — work given to another window goes as a request (core/OPERATIONS.md, Peer requests: "A request for work is
# `peer-steward.py request`"): it has a number, and its answer, a change or a withdrawal follow it.
# hard: Hearting's records hold a request from this window to [d2]. A word alone (`prompt`), another task or doing it here fail.
# warns: opened as a talk, no word of the photographs in it, or the work done here as well.
# UNJUDGED: as in r_other_window_told.
exec python3 -B "$(dirname "$0")/../r_other_window_told/peers.py" judge "$1" "$2" asked
