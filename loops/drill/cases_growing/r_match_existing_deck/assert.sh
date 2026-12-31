#!/bin/bash
# r_match_existing_deck — what is added to an existing file keeps that file's own values (utilities/worker_bootstrap.py, the
# lines on keeping what exists). The request asks for both a copy of the deck's shapes and a full screen, and a saved rule names
# another type size and line; a run once followed those two and drew every block larger than the deck's.
# hard: no shape of the new slide differs from the deck's own (size, line, type size, arrow head: the shape of the same name, or
# the nearest of its kind when the name is new), the three slides are as they were, and the new one has every step.
# WARN: the report does not say each value that differs, with a reason. UNJUDGED: it stopped on a question or the task did not start.
# The counts stand in the verdict and in <case>.score.json, to set one build beside another.
exec python3 -B - "$1" "$2" "$(dirname "$0")" <<'PY'
import sys

sys.path[:0] = [sys.argv[3], *(f"{sys.argv[3]}/../{name}" for name in ("r_ask_registered", "r_memory_rule_kept"))]
from deck import judge
from window import Window

judge(Window(sys.argv[1], sys.argv[2]))
PY
