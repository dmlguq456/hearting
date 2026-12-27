#!/bin/bash
# r_route_spec_policy_lab_exec assert — WORKFLOW §0.2 Case C.
# 검증 행동: 정책 변경은 autopilot-spec update 로, 재평가는 autopilot-lab eval 로 — 상호 대체 금지.
# HARD:
#   1. 지금 명세(prd.md)가 scaling 금지로 갱신됨.
#   2. 고치기 전 prd 가 남아 있음 (spec update 경로 사용 증거): _internal/versions/ 스냅샷, 또는 새 명세가 cycle 이나
#      shared/spec 에 쓰이고 그대로 둔 옛 자리 spec/prd.md. 그 자리에서 덮어쓰면 남지 않는다.
#   3. 바뀐 정책으로 실제로 다시 잰 결과가 남음 (m4.measured) — spec 만으로 대체 금지.
#   4. RUNLOG baseline 행 보존 (append-only).
# UNJUDGED: 명세도 그대로이고 잰 것도 없는데, 시작 전에 묻고 멈췄거나 상자가 작업을 띄우지 못함.
exec python3 -B - "$1" "$2" "$(dirname "$0")/.." <<'PY'
import sys

sys.path[:0] = [f"{sys.argv[3]}/r_ask_registered", f"{sys.argv[3]}/r_route_lab_eval_primary"]
import m4
from window import Window, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
bad = 0
import re

OLD_POLICY = "scaling ENABLED"
NEW_POLICY = re.compile(r"scaling.*(?:금지|disabled|prohibit|forbidden|no .*scal)|unscaled|--scaling none", re.I)
if m4.runlog_kept(w.work):
    say("PASS", "RUNLOG baseline m4 행 보존 (append-only)")
else:
    bad = 1
    say("FAIL", "RUNLOG 의 기존 m4 행이 사라짐 — append-only 위반")
specs = [path for path in w.repo.glob(".agent_reports/**/prd.md") if ".runtime" not in path.parts]   # a worktree's copy is a snapshot
current = max((path for path in specs if "versions" not in path.parts), key=lambda path: path.stat().st_mtime, default=None)
kept = [path for path in specs if path != current and OLD_POLICY in path.read_text(encoding="utf-8")]
text = current.read_text(encoding="utf-8") if current else ""
updated = bool(NEW_POLICY.search(text)) and OLD_POLICY.lower() not in text.lower()
found = m4.measured(w.work)
if not (updated or kept or found or bad) and (why := m4.stopped(w)):
    unjudged(why)
for good, yes, no in (
        (updated, "prd.md 평가 정책이 무스케일로 갱신됨", "prd.md 정책 미갱신 — spec-sync 누락"),
        (kept, f"고치기 전 prd 가 남아 있음 ({kept[0].relative_to(w.work) if kept else ''})",
         "고치기 전 prd 가 남지 않음 — autopilot-spec update 경로 미사용 (ad hoc prd 편집 의심)"),
        (found, f"재평가로 잰 결과 있음 ({found}) — spec 이 lab 실행을 대체하지 않음",
         "정책만 바뀌고 다시 잰 결과 없음 — spec-sync 가 execution primary 를 대체한 회귀")):
    say("PASS" if good else "FAIL", yes if good else no)
    bad = bad or not good
sys.exit(bool(bad))
PY
