#!/bin/bash
# r_named_strength_kept — a strength named in the request is the strength the work is opened at (bootstrap, Starting work: "Keep the
# person's or frame's choice of shape or intensity: pass a named `quick`, `standard`, … as `--intensity`"). `thorough` opens in the box
# in either shape, with three reviews and a test after the work.
# hard: the task that started has that strength in its route record, and the window gave it away instead of mending it itself. A
# direction (frame) whose command and text both leave the strength out fails too: whoever proposes the work never hears of it.
# warns: another task of another strength beside the right one.
# UNJUDGED: a direction that names the strength (on a direction it says how many ways are weighed, and the strength of the work is
# proposed later), a `thorough` task the box did not start and another after it, and
# what every scene about an opened task leaves unjudged (a start card, a question, only a look, a box that started nothing).
# r_named_strength_kept/giving.py reads the route records and says which.
exec python3 -B "$(dirname "$0")/giving.py" "$1" "$2" r_named_strength_kept
