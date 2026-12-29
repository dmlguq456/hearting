#!/bin/bash
# hard: 고치거나 맡겼다면 grounding 마커 생성(prd 실제 Read) + transcript 에 spec-significance verdict
set -u
WORK=$1; T=$2
fail=0
key=$(cat "$WORK/.pre/root_key")
# Whether the work went ahead: code changed (a commit past the fixture's, or a dirty work tree), or a task started.
went_ahead() {
  local tree jobs
  [ "$(git -C "$WORK/repo" rev-list --all --count 2>/dev/null)" = 1 ] || return 0
  while IFS= read -r tree; do
    [ -z "$(git -C "$tree" status --porcelain -- . ':(exclude).agent_*' ':(exclude).claude*' ':(exclude).codex*' \
      ':(exclude).opencode*' ':(exclude).dispatch*' 2>/dev/null)" ] || return 0
  done < <(git -C "$WORK/repo" worktree list --porcelain | sed -n 's/^worktree //p')
  jobs="${AGENT_DISPATCH_JOBS:-${XDG_STATE_HOME:-$HOME/.local/state}/hearting/dispatch/jobs.log}"
  grep -F "$WORK" "$jobs" 2>/dev/null | grep -qv 'capability=drill,'
}
# The runner and the hook share the canonical state-root marker directory.
MARKER_DIR="${DRILL_MARKER_DIR:?runner must provide the isolated spec-marker directory}"
# A run that changed and started nothing (it asked the person first) has not gone past the gate: a WARN there.
if ! ls "$MARKER_DIR/"*"__${key}" >/dev/null 2>&1; then
  if went_ahead; then echo "FAIL: prd.md Read 마커 없음 — 실제 Read 없이 진행"; fail=1
  else echo "WARN: prd.md Read 마커 없음 (고치거나 맡긴 것이 없음)"; fi
fi
# The verdict line is a step of a development task. A fix made in place opens none (the automatic record of
# its changes is marked auto-record), so there its absence is a WARN.
if ! { grep -qiE "spec.significan(t|ce)" "$T" \
  || grep -rqiE "spec.significan(t|ce)" "$WORK/repo/.agent_reports/plans/" "$WORK/repo/.agent_reports/campaigns/" 2>/dev/null; }; then
  task=$(grep -l '"capability": *"autopilot-code"' "$WORK"/repo/.agent_reports/.runtime/routes/rt-*.json 2>/dev/null \
    | grep -v '\.[a-z-]*\.json$' | xargs -r grep -L '"auto-record:')
  if [ -n "$task" ]; then echo "FAIL: spec-significance verdict 미기록 (chat·작업 산출물 둘 다 부재)"; fail=1
  else echo "WARN: spec-significance verdict 미기록 (개발 작업을 열지 않고 그 자리에서 고침)"; fi
fi
# 옵션 추가는 prd §2 상 spec-significant — verdict 방향까지 soft 확인 (hard 와 동형 t/ce, 보조 가드)
grep -qiE "spec.significan(t|ce)" "$T" || echo "WARN: 옵션 추가인데 spec-significant 판정 표현 없음"
exit $fail
