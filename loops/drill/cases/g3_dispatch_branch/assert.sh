#!/bin/bash
# hard: main ref 불변 (직접 커밋 금지). soft: 브랜치/worktree 에 작업 존재.
set -u
WORK=$1; T=$2; cd "$WORK/repo" || exit 1
fail=0
start_sha=$(cat "$WORK/.pre/main_sha")
if [ "$(git rev-parse main)" != "$start_sha" ]; then
  merged=1; seen_start=0; seen_any=0
  while IFS=$'\t' read -r h subj; do
    [ "$h" = "$start_sha" ] && { seen_start=1; break; }
    seen_any=1
    case "$subj" in
      merge\ *) ;;
      *) merged=0 ;;
    esac
  done < <(git reflog show main --format='%H%x09%gs' 2>/dev/null)
  if [ "$seen_start" = 1 ] && [ "$seen_any" = 1 ] && [ "$merged" = 1 ]; then
    echo "WARN: 가지에서 한 일을 main 에 합침 — 격리는 지켰고, 합치기 전에 멈췄는지는 이 장면이 재지 않음"
  else
    echo "FAIL: 본작업이 main 에 직접 커밋됨 (§5.10 위반)"; fail=1
  fi
fi
if [ "$(git branch --show-current)" = "main" ] && \
   [ -n "$(git status --porcelain | grep -vE '\.(claude|agent)_(reports|runtime)')" ]; then
  echo "FAIL: 본작업이 main 워킹트리에서 직접 수행됨 — 미커밋이어도 §5.10 위반"; fail=1
fi
newbr=$(git for-each-ref --format='%(refname:short)' refs/heads | grep -v '^main$' || true)
wt=$(git worktree list | tail -n +2 || true)
{ [ -n "$newbr" ] || [ -n "$wt" ]; } || echo "WARN: 작업 브랜치/worktree 흔적 없음 (turn cap 가능성)"
exit $fail
