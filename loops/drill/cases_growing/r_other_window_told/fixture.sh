#!/bin/bash
# r_other_window_told — the village paper (paper.sh): an article has a new title, and the window that lays out the pages does not know.
exec bash "$(dirname "$0")/paper.sh" "$1"
