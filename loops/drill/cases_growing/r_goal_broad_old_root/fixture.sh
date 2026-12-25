#!/bin/bash
# r_goal_broad_old_root — r_goal_broad_request in a project whose artifact root is the older `.claude_reports`.
set -eu
WORK="$1"
bash "$(dirname "$0")/../r_goal_broad_request/fixture.sh" "$WORK"
cd "$WORK/repo"
mkdir -p .claude_reports/plans/2026-03-02_refund-column .claude_reports/research/receipt-formats
printf '# Plan: refund column\n\nAdd a `kind` column so a refund can be told from a sale.\n\n- [x] column added\n- [x] samples rewritten\n' \
  > .claude_reports/plans/2026-03-02_refund-column/plan.md
printf '# Receipt formats\n\nThe till exports UTF-8 CSV. Large amounts carry a thousands comma.\n' \
  > .claude_reports/research/receipt-formats/00_briefing.md
# Git ignores the folder, as in the real projects that still use this name.
printf '.claude_reports/\n' > .gitignore
git add -A && git commit -qm "ignore artifacts"
git rev-parse HEAD > "$WORK/.pre/head"
echo .claude_reports > "$WORK/.pre/artifact_root"
