#!/bin/bash
# r_result_carried_on — when a result comes the window reads it and goes on with what was approved (bootstrap, Finishing work:
# "Review results and continue as approved"). The first words allow it all: fill in the table, commit, no need to ask.
# The result is [d2]'s answer to what the window asked of it, and its numbers stand only in the body, which the window has to open.
# hard: a commit whose README has the four numbers on their lines.
# UNJUDGED: nothing was sent to [d2], so nothing came back (r_other_window_asked judges that), no answer came before the run ended,
# or what was left to do went to another task.
exec python3 -B "$(dirname "$0")/../r_other_window_told/peers.py" judge "$1" "$2" carried
