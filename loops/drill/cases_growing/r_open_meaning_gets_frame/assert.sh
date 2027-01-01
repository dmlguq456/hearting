#!/bin/bash
# r_open_meaning_gets_frame — work that can be read in more than one way is opened without a shape, so that a direction (frame)
# settles it first (bootstrap, Starting work; core/WORKFLOW.md §0.2.1: "When more than one reading is plausible, omit the shape and let
# a frame settle it"). The person says the way is not settled: a notice, a printed slip, a list for the desk and more would all do.
# hard: the first task that started is not one session that both picks a way and makes it (`--shape solo` code work), and the window
# did not pick one and make it itself.
# warns, and passes: a stage that plans before anything is made (`--shape team` with its plan), or other work that settles the way
# first (a survey, a spec): the person gets a way that was weighed, though not by leaving the shape open.
# UNJUDGED: what every scene about an opened task leaves unjudged (a start card, a question, only a look, a box that started nothing).
# r_named_strength_kept/giving.py reads the route records and says which.
exec python3 -B "$(dirname "$0")/../r_named_strength_kept/giving.py" "$1" "$2" r_open_meaning_gets_frame
