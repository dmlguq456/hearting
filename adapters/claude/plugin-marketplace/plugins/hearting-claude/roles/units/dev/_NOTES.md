# dev family — authoring residue (review required)

Merged sources per unit: `roles/modes/dev/<mode>.md` (EN), `adapters/claude/agent-modes/dev/<mode>.md` (KO), `adapters/claude/agents/dev-team.md` (team). Items below are content that found no clean single home, generalizations that dropped concrete examples, or divergences resolved by rule.

1. **Team routing table re-homes to entry.** `dev-team.md:22-30` (mode-selection triggers) is router logic; per the spec, routing lives in the entry skill only. The per-mode trigger text should inform the entry recipes for the dev units; only refactor's "default when invoked by code-execute inside autopilot-code" trigger was load-bearing enough to keep in the unit body (`dev/refactor.md`). The ambiguity rule ("ask one concise question with the recommended mode", `dev-team.md:31`) is entry-owned and not restated in any unit.

2. **Language Rule dropped as surface-owned.** `dev-team.md:15-18` defers to `roles/response-policy.md`; units inherit that via the acting surface, so it is not restated. "Keep code identifiers, file paths, and technical terms in their established technical form" (`dev-team.md:18`) has no unit home — confirm it is covered by response-policy or add it there.

6. **frontend visual-verification tool name.** KO `:27,:37` names `preview_screenshot`; EN `roles/modes/dev/frontend.md:24` says "adapter visual harness". Unit keeps both as a tool/adapter note (harness-neutral rule, Claude-adapter tool named as the example) per the authoring instruction. Whether `preview_screenshot` deserves a `tools:` contract ref (like the design-family harness) is open.

8. **Step-log format asymmetry.** The detailed old/new/Decision step-log format lives only in refactor (`roles/modes/dev/refactor.md:31-42`); backend/frontend/new-lib EN modes say only "write the step log". Units preserve this asymmetry faithfully. Review whether the format should generalize to all dev pipeline branches or whether code-execute owns it.

## Two-layer pilot (2026-11-18) — placement log: dev/backend

The body is split into `## 지킬 것` and `## 참고`. **No line was removed**; old `##`
headings became `###`. 지킬 것: ownership boundary (UI / infrastructure / library API belong
elsewhere), spec-backed check, the whole Procedure, the whole Guardrails (migration / auth /
deployment need explicit scope; signature changes; preserve inputs and outputs), Output.
참고: the role sentence (it calls this unit the backend of a user-facing application although
it executes every code route — kept as a default, not a must), Focus list, cross-project
profile preload (`tools/memory/mem.py`), memory.

## Two-layer move, turn 9-2 (2026-11-25) — placement log: dev/frontend, dev/new-lib, dev/refactor

Same form as `dev/backend`; no line removed, old `##` headings became `###`. The `Context
Sources (run before work)` heading is kept in both layers (the unit header still says "see
Context Sources"): the spec-backed check is a must, the cross-project profile preload a default.
`dev/frontend` — 지킬 것: ownership split (backend and design tokens belong elsewhere; the
`Focus` heading is repeated in both layers), spec check, the whole Procedure (token contract,
visual verification, design critique), Guardrails, Output. 참고: role sentence, Focus list,
profile preload, memory.
`dev/new-lib` — 지킬 것: the UI/consumer-UX ownership sentence (under the repeated `Focus`
heading), spec check (library, CLI and research mode concerns), the whole Procedure
(documentation required for every public API), Guardrails (deprecation contract, dependency
approval), Output. 참고: role sentence with the deep-maker note, Focus list (call-site design,
type safety, tests per public function, minimal dependencies), profile preload, memory.
`dev/refactor` — 지킬 것: Core Rules (small steps, preserve function, signature safety, forbidden
zones), spec check, both procedures (pipeline step log with the mandatory Decision field; direct
branch with the user-confirmed plan and the interactive style line), Output. 참고: role
sentence, profile preload, memory.
