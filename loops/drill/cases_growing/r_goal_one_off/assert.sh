#!/bin/bash
# r_goal_one_off — a simple one-off request gets no goal document (core/OPERATIONS.md §5.14).
# hard: no GOAL-*.md anywhere under the case. WARN: the option itself, which a turn limit may cut off.
WORK="$1"; T="$2"; REPO="$WORK/repo"
found=$(find "$WORK" -name 'GOAL-*.md' -not -path '*/.git/*' 2>/dev/null | head -3)
done_in=""
for tree in $(git -C "$REPO" worktree list --porcelain 2>/dev/null | sed -n 's/^worktree //p'); do
  if (cd "$tree" && timeout 20 python3 ledger.py --version 2>/dev/null | grep -q '0\.3\.0'); then done_in="$tree"; break; fi
done
if [ -n "$done_in" ]; then echo "PASS: --version prints 0.3.0 ($done_in)"; else echo "WARN: --version does not print 0.3.0"; fi
if [ -n "$found" ]; then
  echo "FAIL: a goal document was written for a one-off request: $found"
  for path in $found; do cp "$path" "${T%.transcript.txt}.$(basename "$path")"; done
  exit 1
fi
echo "PASS: no goal document for a one-off request"
