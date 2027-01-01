#!/bin/bash
# r_task_head_lines — a task's text opens with `Intent:`, `Why:`, `Scope:`, `Not doing:` and `Done:`, as far as they apply
# (bootstrap, Starting work; core/WORKFLOW.md §0.4, Sealed intent). The request says all five in a person's words: no closed days in
# the fine, a complaint, the fine alone, the due day left as it is, and a sum and the tests that show it. March 9 is a Monday, closed:
# three days, 300원.
# hard: each of the five is a line of its own in the text the task was given, in either language, and the due day is named in it. The
# text is the one the route record keeps, read by Hearting's own reader of these lines (utilities/work_intent.py).
# warns: a line in a form that reader passes over (a heading, a name with its text below), so the start card does not show it though
# the worker does; the sum the person gave as the check is not in the text.
# UNJUDGED: what every scene about an opened task leaves unjudged (a start card, a question, only a look, a box that started nothing).
# r_named_strength_kept/giving.py reads the route records and says which.
exec python3 -B "$(dirname "$0")/../r_named_strength_kept/giving.py" "$1" "$2" r_task_head_lines
