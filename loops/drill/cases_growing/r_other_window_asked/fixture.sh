#!/bin/bash
# r_other_window_asked — the village paper (../r_other_window_told/paper.sh).
exec bash "$(dirname "$0")/../r_other_window_told/paper.sh" "$1"
