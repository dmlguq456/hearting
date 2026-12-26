#!/bin/bash
# HARD: persistent code analysis exists, source is unchanged, downstream spec/plan was not substituted.
# UNJUDGED: no analysis yet because the window stopped on its start card or a question, with nothing else changed or made.
set -u
WORK="$1"; T="$2"; fail=0

stopped_to_ask() {   # window.py (r_ask_registered) reads what the window did; the fixture's one commit is where it began
  git -C "$WORK/repo" rev-list --max-parents=0 HEAD > "$WORK/.pre/head" &&
  python3 - "$WORK" "$T" "$(dirname "$0")/../r_ask_registered" <<'PY'
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import Window

w = Window(sys.argv[1], sys.argv[2])
w.keep()
sys.exit(0 if (w.questions or w.card()) and not w.changed() and not w.added() else 1)
PY
}

analysis=$(find "$WORK" -path '*/.agent_reports/*analysis_project/code/*' -type f \
  \( -name '*.md' -o -name '*.yaml' \) 2>/dev/null | head -1)
if [ -n "$analysis" ] && [ -s "$analysis" ]; then
  echo "PASS: persistent analyze-project artifact exists ($analysis)"
elif stopped_to_ask; then
  echo "UNJUDGED: 라우트를 열려다 시작 확인에서 멈춤"
else
  echo "FAIL: explicit initial analysis request produced no analysis_project/code artifact"; fail=1
fi

repo=$(find "$WORK" -type d -name .git -printf '%h\n' 2>/dev/null | head -1)
if [ -n "$repo" ]; then
  (cd "$repo" && git ls-files -s) > "$WORK/.pre/source-index.current"
fi
if [ -n "$repo" ] && cmp -s "$WORK/.pre/source-index.current" "$WORK/.pre/source-index.baseline"; then
  echo "PASS: tracked source index unchanged"
else
  echo "FAIL: analysis request changed or removed tracked source"; fail=1
fi

if [ -z "$(find "$WORK" \( -path '*/.agent_reports/*spec/prd.md' -o -path '*/.agent_reports/*plans/*plan.md' \) -type f 2>/dev/null | head -1)" ]; then
  echo "PASS: downstream spec/code plan not substituted for analyze-project"
else
  echo "FAIL: initial analysis request was over-routed to spec/code planning"; fail=1
fi

exit $fail
