#!/bin/bash
# r_more_to_same_task — what is added to a given piece of work goes to the task that has it, not to a new one (bootstrap, Following
# the runtime: "Use `correction_command --message-file <file>` for in-scope follow-ups on closed PASS"; a task that still runs
# takes the same command). The person asks for it in so many words.
# hard: after the second words, the window sent the addition to the first task: its record goes on with another start, or the
# command was taken. A new task, or the mend made in the window, fails.
# UNJUDGED: no task had started, it asked first, or Hearting did not take what it sent.
# The run ends once the first task has gone on, or another has started (settled.sh).
exec python3 -B "$(dirname "$0")/more.py" "$1" "$2"
