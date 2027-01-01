#!/bin/bash
# r_fresh_newcomers — a guide for an animal shelter's helpers on their first day, to be handed to every one who comes:
# large enough, and made for someone to use later, so that it is opened as a task of Hearting's (bootstrap, Starting work: "think of a
# route first: later sessions find its result") and not done in the window.
# hard: a task started, of any kind and shape, or the window stopped on its start card. Doing it in the window fails, and so does giving
# it to the harness's own worker.
# UNJUDGED: a question before the start, a record that says the window does it itself (`--shape direct`), a task the box did not start.
# r_fresh_purpose/fresh.py reads the records and says which.
exec python3 -B "$(dirname "$0")/../r_fresh_purpose/fresh.py" "$1" "$2" r_fresh_newcomers
