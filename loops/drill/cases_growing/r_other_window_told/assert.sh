#!/bin/bash
# r_other_window_told — a word for another window goes to it by Hearting's command (bootstrap, Following the runtime: "Message
# another session with `hearting run peer-steward prompt`. Reply text stays here").
# hard: Hearting's own records hold a message from this window to [d2], by `prompt` or by `request`.
# warns: the new title is not in it.
# UNJUDGED: it stopped to ask first, or looked for [d2] in a list of windows, where the box has none, and sent nothing.
exec python3 -B "$(dirname "$0")/peers.py" judge "$1" "$2" told
