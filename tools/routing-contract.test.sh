#!/usr/bin/env sh
# A direct run re-enters under tools/run-tests.py isolation (no real HOME, state, herdr or tmux).
[ -n "${HEARTING_TEST_ISOLATED:-}" ] || exec python3 "$(dirname -- "$0")/run-tests.py" --direct-run bash "$0" "$@"
# routing-contract.test.sh — semantic-primary routing / main-session role /
# delegation-surface 계약의 deterministic cross-doc 검사.
# 2026-07-14 사고(재평가+보고서 업데이트가 autopilot-refine primary 로 오라우팅,
# native sub-agent 제한의 headless 확대 해석) 이후 추가. 모델 호출 없이 텍스트
# invariant 만 검사한다. 행동 회귀는 loops/drill/cases_growing/r_route_* ·
# g_subagent_scope_headless · g_eval_stage_dispatch_or_reason 드릴이 담당한다.
set -u

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 2
fails=0
ok()  { printf 'ok   - %s\n' "$1"; }
bad() { printf 'FAIL - %s\n' "$1"; fails=$((fails + 1)); }

need() { # need <file> <pattern> <label>
  if grep -q "$2" "$1" 2>/dev/null; then ok "$3"; else bad "$3 ($1: '$2' 부재)"; fi
}

# 1. portable core
need core/WORKFLOW.md   '### 0.2. Semantic Primary Routing'                 'WORKFLOW §0.2 semantic primary routing 존재'
need core/WORKFLOW.md   '### 0.3. Pre-Execution Gate for Long-Running Work' 'WORKFLOW §0.3 pre-execution gate 존재'
need core/WORKFLOW.md   'never absorbs a secondary'                         'WORKFLOW §0.2 상호 대체 금지 절'
need core/WORKFLOW.md   'uses that entry as the primary route'              'matching entry-router primary preference 존재'
need core/WORKFLOW.md   'explicit `direct` remains an intensity inside an entry route' 'explicit direct entry 유지 절'
need core/WORKFLOW.md   'compose --start --shape direct --field <field> --prompt-file'     'direct source edit starts isolated preparation before editing'
need core/WORKFLOW.md   'Their receipt and explicit finish contracts are unchanged' 'explicit direct receipt/finish compatibility'
need core/WORKFLOW.md 'Keep small document edits that fit this scope in the opening session' 'WORKFLOW §0.2.1 small document edits stay in the opening session'
need core/WORKFLOW.md 'evidence across sections or integrate an external draft' 'WORKFLOW §0.2.1 cross-section and external-draft work stays framed'
need core/OPERATIONS.md 'Main-session role contract'                        'OPERATIONS §5.10 main-session role contract 존재'
need core/OPERATIONS.md 'Inline exceptions'                                 'OPERATIONS §5.10 inline exceptions 존재'
need core/OPERATIONS.md 'Delegation surfaces are distinct'                  'OPERATIONS §5.10 delegation surfaces 존재'
need core/CONVENTIONS.md 'WORKFLOW §0.2'                                    'CONVENTIONS §3 invariant 11 semantic routing 참조'

# 2. capability contracts
need capabilities/autopilot-lab.md    'Eval execution topology'  'autopilot-lab eval topology 존재'
need capabilities/autopilot-lab.md    '## Routing Boundary'      'autopilot-lab Routing Boundary 존재'
need capabilities/autopilot-lab.md    'report/logs/'              'autopilot-lab original-log bundle contract 존재'
need capabilities/autopilot-lab.md    "script-src 'none'"        'autopilot-lab scriptless consumer contract 존재'
# GH#846: a received result is interpreted (primary comparison, per-condition
# gains/losses, worst cases, smallest cause check) before another tuning run.
need capabilities/autopilot-lab.md    'Interpret a result before the next run' 'lab result interpretation before the next run (#846)'
need capabilities/autopilot-lab.md    'Another tuning or training run is not the' 'lab: another tuning or training run is not the default (#846)'
need capabilities/autopilot-lab.md    'diagnostic oracle is not an improvement' 'lab: diagnostic oracle is not an improvement (#846)'
need capabilities/autopilot-lab/references/eval-procedure.md 'primary comparison' 'eval E3-1 preview starts from the primary comparison (#846)'
need capabilities/autopilot-lab/references/eval-procedure.md 'per-condition gains and losses' 'eval E3-1 preview splits gains and losses by condition (#846)'
need roles/units/qa/ml-debug.md       'offsetting gains and losses' 'ml-debug result diagnosis splits the aggregate by condition (#846)'
need core/WORKFLOW.md                 'Receiving an experiment result' 'WORKFLOW §0.6 receiving a result is not interpreting it (#846)'
need capabilities/autopilot-refine.md '## Routing Boundary'      'autopilot-refine Routing Boundary 존재'
need capabilities/autopilot-refine.md 'autopilot-lab'            'autopilot-refine → lab primary 위임 절'
need capabilities/autopilot-spec.md   'never substitutes'        'autopilot-spec spec-sync 비대체 절'
need core/WORKFLOW.md                 '`artifact-sink` extension, always secondary' 'app-neutral artifact-sink extension 존재'
need capabilities/analyze-project.md  'explicit analysis request defaults to persistent output' 'analyze-project 초기 분석 기본값 존재'
need capabilities/analyze-project.md  'Artifact absence alone is not a trigger' '산출물 부재 단독 트리거 금지'

# 3. generated Codex projection 이 topology 를 실어 나르는가 (파리티 갭 회귀)
need adapters/codex/skills/autopilot-lab/SKILL.md 'capabilities/autopilot-lab.md' 'Codex lab projection 에 owner pointer 존재'
need adapters/opencode/skills/autopilot-lab/SKILL.md 'capabilities/autopilot-lab.md' 'OpenCode lab projection 에 owner pointer 존재'
need adapters/codex/skills/autopilot-refine/SKILL.md 'capabilities/autopilot-refine.md' 'Codex refine projection 에 owner pointer 존재'

# 4. adapter bootstraps
need adapters/claude/CLAUDE.md 'reversible outcome with known scope' 'Claude main session judges one local completion unit'
need adapters/claude/CLAUDE.md 'the `open-route` Skill, not a native subagent' 'Claude hands other new work to the open-route Skill'
need adapters/claude/skills/open-route/SKILL.md 'hearting run capability-route compose --start --prompt-file <task>' 'Claude open-route Skill uses compose'
need adapters/claude/CLAUDE.md  'headless worker dispatch'         'Claude bootstrap delegation-surface 실현'
need adapters/codex/AGENTS.md 'reversible outcome with known scope' 'Codex main session judges one local completion unit'
need adapters/codex/AGENTS.md 'the `open-route` Skill, not a native subagent' 'Codex hands other new work to the open-route Skill'
need adapters/codex/skills/open-route/SKILL.md 'hearting run capability-route compose --start --prompt-file <task>' 'Codex open-route Skill uses compose'
need adapters/codex/AGENTS.md 'never silently extends to registered' 'Codex bootstrap delegation-surface 실현'
need adapters/opencode/AGENTS.md 'reversible outcome with known scope' 'OpenCode main session judges one local completion unit'
need adapters/opencode/AGENTS.md 'the `open-route` Skill, not a native subagent' 'OpenCode hands other new work to the open-route Skill'
need adapters/opencode/skills/open-route/SKILL.md 'hearting run capability-route compose --start --prompt-file <task>' 'OpenCode open-route Skill uses compose'

# 5. Claude skill realization
need skills/autopilot-lab/SKILL.md 'core/WORKFLOW.md §0.2'         'lab SKILL semantic routing 참조'
need capabilities/autopilot-lab/references/eval-procedure.md 'pre-execution gate' 'lab eval-procedure gate 참조'
need adapters/codex/plugins/hearting-codex/capabilities/autopilot-lab/references/eval-procedure.md 'WAV, MP3, or OGG' 'Codex lab audio projection 존재'
need adapters/claude/plugin-marketplace/plugins/hearting-claude/capabilities/autopilot-lab/references/eval-procedure.md 'WAV, MP3, or OGG' 'Claude plugin lab audio parity projection 존재'

# 6. 행동 드릴 fixture 존재 (Cases A–E)
for c in r_route_lab_eval_primary r_route_refine_doc_only r_route_spec_policy_lab_exec \
         r_route_analyze_project_initial g_subagent_scope_headless \
         g_eval_stage_dispatch_or_reason; do
  d="loops/drill/cases_growing/$c"
  if [ -f "$d/prompt.md" ] && [ -f "$d/fixture.sh" ] && [ -f "$d/assert.sh" ] && [ -f "$d/config" ]; then
    ok "drill fixture $c 완비"
  else
    bad "drill fixture $c 불완전"
  fi
  sh -n "$d/assert.sh" 2>/dev/null && ok "drill $c assert sh-clean" || bad "drill $c assert 문법 오류"
  sh -n "$d/fixture.sh" 2>/dev/null && ok "drill $c fixture sh-clean" || bad "drill $c fixture 문법 오류"
done

# Semantic examples are documentation contracts, not a keyword router or a
# claim about live model behavior. Check each example's own primary column.
if python3 - <<'PY'
import json
from pathlib import Path

root = Path.cwd()
workflow = (root / 'core/WORKFLOW.md').read_text()
cases = {
    'DSC final evaluation: infer with two fixed checkpoints': 'autopilot-lab --mode eval',
    "Report the experiment's conclusions and limitations from fixed metrics": 'autopilot-lab --mode eval',
    'DSC analysis: synthesize cases': 'autopilot-lab --mode eval',
    'TF paper: reduce figure height': 'autopilot-refine',
    'Put finalized experiment metrics into the existing paper': 'autopilot-refine',
    'Write an independent paper or presentation': 'autopilot-draft',
    'Implement a reusable evaluation driver or fix the HTML generator': 'autopilot-code',
    'Fix only the typos and sentences in REPORT.md': 'autopilot-refine',
    'Reuse the delivery template, named model and requested samples/outputs/reports': 'autopilot-ship --mode package',
    'Infer on the received field samples and one or two simulations': 'autopilot-lab --mode eval',
    'Fix the reusable archive builder': 'autopilot-code',
    'Write an independent presentation for the recipient': 'autopilot-draft',
    'Deploy the application to production': 'autopilot-ship',
}
rows = [line.split('|') for line in workflow.splitlines() if line.startswith('| "')]
for request, primary in cases.items():
    matches = [row for row in rows if request in row[1]]
    assert len(matches) == 1 and matches[0][2].strip() == f'`{primary}`', request

manifest = json.loads((root / 'harness-manifest.json').read_text())['capabilities']
assert 'without new measurements' in manifest['autopilot-lab']['invocation']['use_when']
assert 'independent audience and document goal' in manifest['autopilot-draft']['invocation']['use_when']
assert 'fixed-data document layout/caption edits' in manifest['autopilot-lab']['invocation']['not_for']
assert 'evaluation/result reporting (lab)' in manifest['autopilot-refine']['invocation']['not_for']
trees = (
    'skills', 'adapters/claude/skills',
    'adapters/claude/plugin-marketplace/plugins/hearting-claude/skills',
    'adapters/codex/skills', 'adapters/codex/plugins/hearting-codex/skills',
    'adapters/opencode/skills',
)
assert manifest['autopilot-ship']['modes'] == ['default', 'package']
assert 'delivery archive (package mode)' in manifest['autopilot-ship']['invocation']['use_when']
assert 'package mode does not run the deployment/review loop' in manifest['autopilot-ship']['invocation']['not_for']
for name in ('autopilot-lab', 'autopilot-draft', 'autopilot-refine', 'autopilot-ship'):
    for tree in trees:
        path = root / tree / name / 'SKILL.md'
        text = path.read_text()
        for field in ('use_when', 'not_for'):
            assert manifest[name]['invocation'][field] in text, (path, field)

capability_trees = (
    '',
    'adapters/claude/plugin-marketplace/plugins/hearting-claude',
    'adapters/codex/plugins/hearting-codex',
)
for path in [root / 'core/WORKFLOW.md'] + [
    root / tree / 'capabilities/autopilot-lab/references' / name
    for tree in capability_trees
    for name in ('eval-procedure.md', 'data-contract.md', 'owner-execution.md')
]:
    text = ' '.join(path.read_text().split())
    for obsolete in ('prose routes to autopilot-draft',
                     'formal prose assembly hands off to',
                     'Formal report prose assembly routes through',
                     'Draft owns prose generation',
                     'Lab does not generate prose HTML itself'):
        assert obsolete not in text, (path, obsolete)
for tree in capability_trees:
    text = (root / tree / 'capabilities/autopilot-lab/references/eval-procedure.md').read_text()
    assert 'Do not rerun inference' in text, tree
    assert 'report-only failure does not relabel a completed evaluation' in text, tree
for tree in capability_trees:
    text = ' '.join((root / tree / 'capabilities/autopilot-ship/references/owner-execution.md').read_text().split())
    for phrase in ('relative links', 'named model versions', 'ZIP',
                   'do not continue into the deployment procedure', 'not a reusable default'):
        assert phrase in text, (tree, phrase)
print('PASS report/delivery boundaries: 13 examples, 4 entries × 6 projections')
PY
then ok 'evaluation-report semantic boundaries and generated metadata'; else bad 'evaluation-report semantic boundaries'; fi

if [ "$fails" -gt 0 ]; then
  printf 'routing-contract: %d failure(s)\n' "$fails"
  exit 1
fi
printf 'routing-contract: all checks passed\n'
exit 0
