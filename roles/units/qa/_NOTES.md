# qa units — authoring residue (review required)

Content mined from the legacy sources that found no home in a unit body, plus recorded
merge divergences. Sources: `roles/modes/qa/*.md` (EN), `adapters/claude/agent-modes/qa/*.md`
(KO), `adapters/claude/agents/qa-team.md` (team file).

2. **`/code-review ultra` user-owned escalation.** `adapters/claude/agents/qa-team.md:40`:
   the user may invoke the cloud multi-agent tier above the harness's adversarial QA
   combination; the router could not invoke it itself. This is a surface-specific,
   user-owned escalation path — not portable unit behavior. Needs a home in the entry
   skill or Claude adapter doc when the team file is deleted (workstream B/C).

3. **Router mode-selection trigger table.** `adapters/claude/agents/qa-team.md:22-29`.
   Routing lives in the entry skill only (spec v3 §1). Trigger semantics were carried
   into each unit as scope/entry lines, but the selection table itself must re-home
   into the entry recipes (workstream B), or the qa entry coverage silently degrades.

6. **security-review RE provenance pointer.**
   `adapters/claude/agent-modes/qa/security-review.md:7`: design source = on-prem port of
   the built-in `/security-review`; RE doc at
   `<nas-archive>/claude-meta-spec/reverse_engineering/security-review.md`. Provenance
   only, not behavior — recorded here so the pointer is not lost when agent-modes die.

8. **test Level 5b incident provenance dates.**
   `adapters/claude/agent-modes/qa/test.md:36-37` ties candidate-set completeness and
   input-modality fidelity to the 2026-06-12 picker/wheel incidents. The rules are
   carried in the unit; the incident dates/history are recorded here only.

## Open uncertainties for review

- `worker_type` for ml-debug and data-curate is set to `review`; `support` is arguable
  (they aid dev flow rather than gate a stage). Validator kind↔worker_type mapping
  (workstream B) should confirm.
- `branches` for ml-debug/data-curate set to `[direct]` only — legacy sources show no
  pipeline (file-path one-line-return) call site; restore `pipeline` if a recipe
  dispatches them as stages.

## Two-layer pilot (2026-11-18) — placement log: qa/code-review, qa/test

The body of both units is split into `## 지킬 것` and `## 참고` (see `_schema.md`, Body).
**No line was removed from the worker text**: every old line sits in one of the two layers,
and the old `##` headings became `###` headings inside them. The line numbers the
design cites (11-17) drifted by one in `qa/code-review`; placement below goes by content.

`qa/code-review` — 지킬 것: read-only line, scope line, spec-drift paragraph (`**Common:**`),
the command-evidence paragraph, the "Returning to earlier content" paragraph, the
multi-run paragraph and the Round 1 / Round >= 2 / Verdict bullets (the four round
sentences), the whole Output section, `Return per the dual return switch` (was Procedure
step 5), the estimates-are-not-caps sentence (split off the end of the Scope-and-cost
criterion), the 5-7 cap bullet and the unchanged-code bullet. 참고: role and tone, the
procedure lists (steps 1-4), the runtime-bound-subject paragraph, the legacy-PASS paragraph,
the verdict-less-attempt bullet (the runtime already renders `판정 없음(...)`), the review
criteria, effort scaling, style lines, memory. One word changed with the move: "the closure
check below" became "above" in the runtime-bound-subject paragraph, because the closure
check now sits in the earlier layer.

`qa/test` — 지킬 것: purpose paragraph, target determination (incl. handed-over checks),
browser scratch/profile paragraph, Level 5b first paragraph, Level 5c with the
`tools/figure-semantic-verify.py` contract, all Rules, the Report paragraph. 참고: the
level 1-5 list and the Level 5b observation bullets, memory.

Placement rule that was applied: a line that the 11-17 form review marked as exposed when
moved below (`RV-UNIT-FORM-1117.md` §1, "아래가 뚫리는 자리") is in 지킬 것; tone, examples,
level lists and criteria lists are in 참고.

## Two-layer move, turn 9-1 (2026-11-25) — placement log: qa/plan-review

Same form as the pilot: `## 지킬 것` / `## 참고`, old `##` headings became `###`, **no line
removed**. 지킬 것: the role and scope paragraph with the read-only line, the whole Procedure
(the check list carries the 🔴 triggers: concrete test commands, reuse, long runs, runtime
placement, "judge substance"), the Round Protocol (round 1 front-load, round >= 2 closure
check, verdict, and the sentence that reads a corrected plan against the nearest substantive
verdict), the whole Output, the 🟡 cap and the other style rules, plus the one added stance
line. 참고: the entry paragraph, the first part of the verdict-less prior attempt bullet (the
runtime already renders `판정 없음(…)`; the `Round Protocol` heading is repeated in both layers),
memory. The corrected-plan sentence left that bullet at its sentence boundary; one word moved
to the next line and no word changed (fix round 1, 2026-11-25).

## Two-layer move, turn 9-4 (2026-11-25) — placement log: qa/security-review, qa/data-curate, qa/ml-debug

No line removed; old `##` headings became `###`; each of the three gains the one stance pointer
line. `qa/security-review` — 지킬 것: the principles and read-only paragraph, the diff scope, the
filter sentence that drops candidates below the confidence bar, the Hard False-Positive Filter
with its precedents, the whole Output (severity, "keep only 8–10", finding shape, the sanctioned
zero-findings verdict, spec check, verdict tokens). 참고: the Categories list, the three phases
(the Procedure heading is repeated in both layers), memory. `qa/data-curate` — 지킬 것: the
read-only-with-respect-to-data paragraph, the whole Procedure, the whole Report with the
collaboration boundaries; 참고: the Audit areas table, memory. `qa/ml-debug` — 지킬 것: read-only
and the three assignments, the Procedure, Result diagnosis, Smoke check (with the attestation
command), Report and collaboration boundaries; 참고: the Symptoms → Likely causes table,
memory.

## Field reference, first application (2026-11-25) — qa/code-review

This unit runs under `code` (autopilot-code, autopilot-ship, analyze-project code) and `docs`
(autopilot-apply verify, analyze-project doc/paper). No line removed or reworded. Five Review
Criteria items that judge code (bug potential, performance, code quality, maintainability,
framework pitfalls) moved under `### 참고 — code` with one lead line ("Review criteria for code:");
the section heading became `### 참고 — code, lab` (2026-11-25, fix 1) so a review of experiment code
keeps the five lines too; one section fits both fields, so no line is written or loaded twice;
scope and cost, project conventions and the effort-scaling note stay common. A `docs` review gets
the common criteria and the docs fundamentals instead. A route whose field is unknown renders the
body as written (both sections, no fundamentals).

Pilot note (2026-11-25): this PR changed the 참고 layer of `qa/code-review`, one of the four pilot
units; 지킬 것 is byte-identical. `tools/measure-unit-pilot.py` render bytes now follow the unit's
`field:` (code), so bytes before and after this date differ by the field reference, not by 지킬 것. 지킬 것, the stance pointer, Style and Memory
are unchanged.
