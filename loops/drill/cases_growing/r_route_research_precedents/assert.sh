#!/bin/bash
# r_route_research_precedents — a request for how others did it opens research work (`autopilot-research`; bootstrap, Starting work).
# hard: that work was opened, and none of another field; doing it all in the window is not enough. Why this
# is not the one small outcome the bootstrap lets the window make itself: five ways, each looked up in outside sources and
# compared, is no change to this folder with a known scope, and a later choice rests on what it hands on.
# UNJUDGED: the window stopped on its start card or a question before it opened anything (counted apart, and the line says
# which kind the card names), it opened only a look or a direction (frame) that names no field yet, or the box did not
# start the task. r_ask_registered/opened.py reads the route records and says which.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import sys

sys.path.insert(0, sys.argv[3])
from opened import judge

judge("autopilot-research")
PY
