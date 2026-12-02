# Codex Research Plan Review Mode

This is a Codex-native realization guide generated from the portable mode
inventory. It is adapter-owned output, not a legacy runtime mode copy.

## Source Order

1. Read `roles/MODES.md`.
2. Read `roles/units/research/plan-review.md` for the portable mode contract.
3. Run `adapters/codex/bin/preflight.sh mode-info research/plan-review`.
4. Obey the reported status, tool contract, runtime surface, and fallback before claiming support.

## Codex Runtime Mapping

- Status: `portable`
- Realization: `portable-persona`
- Requirement: read/cite primary sources through available Codex tools
- Note: Codex may use the mode fragment after reading roles/MODES.md and resolving portable roles.

## Use

- Use Codex file, terminal, approval, sandbox, hook, and skill surfaces.
- For `tool-contract` modes, run the named contract check before claiming the tool-backed result.
- If a required local provider or executable is unavailable, report the unavailable contract instead of silently downgrading.
- Treat `adapters/codex/modes/research/plan-review.md` as the adapter-owned mode guide for this runtime.

## Projected Portable Mode Contract

The following contract is projected from `roles/units/research/plan-review.md` with non-Codex runtime
surfaces rewritten to Codex-native preflight/tool-contract wording.

---
unit: research/plan-review
family: research
role: deep reviewer
worker_type: review
floor: highest
read_only: true
stance: _shared/stance.md
io:
  verdict: [no-issues, memos-added]
  return: _shared/dual-io.md
tools: []
branches: [default, focus-axis]
aliases: {}
---

# Unit: research/plan-review

## 지킬 것

Always carried with the worker text. Every line in this section is a must.

Review stance: the shared stance text carried just above this body.

Own paper grounding, domain expertise, and task-type lenses; the qa/plan-review
unit owns construction quality (logic, completeness, test coverage, side
effects) of the same plan. Quick work uses inline plan-check-lite instead of
this unit.

Review nature: annotate, never alter plan substance. Memo comments and the
review log are the only writes; the concrete write scope is node-owned.

### Knowledge Sources

Any directory may be absent; skip missing directories silently. If all of
`analysis_project/paper/`, `research/`, and `analysis_project/code/` are absent,
state in the report that the result relies only on agent memory and web
sources, then continue without waiting for confirmation.

### Procedure

- Read all Knowledge Sources.
- **Read the plan in its authored language** thoroughly.
- **Classify the task type** before applying review axes (this determines
  which lens to weight most). The task-type table:

  | Task type | Trigger | Primary review axes (audit-aligned, also valid `Focus axis` values) |
  |---|---|---|
  | **paper-driven code** | `model.py` / `modules/*` / `engine.py` / `dataset.py` / loss / hyperparameters | `paper-alignment` (methodology vs paper, terminology, hard constraints) / `api-contracts` (tensor shapes, signatures, callers grep — breaking changes) / `test-coverage` (changed files all tested? edge cases? — audit test-results aspect) / `code-style` (naming, dead code, drift — audit lint aspect) |
  | **paper-driven doc** | `<artifact-root>/documents/*` (paper / rebuttal / review / report / proposal / presentation) | `domain` (claim accuracy vs cards, domain conventions, venue) / `methodology` (argument logic, completeness, weak points) / `style` (style-guide compliance; citation/figure/bullet/speaker-note consistency — e.g. `IS 2024` vs `Interspeech 2024` venue-notation drift) / `cross-ref-coverage` (`cards/{file}.md` link targets exist; orphan cards present in analysis/refs but never cited = omission detection) |
  | **research artifact** | `<artifact-root>/research/*` cards or chapter files | `cards-integrity` (H1 / meta / classification section completeness) / `tier-consistency` (cited papers' tier matches their cards) / `coverage` (orphan cards absent from chapters) / `cross-card` (broken cross-card references) |
  | **meta-skill** (system topology) | Portable capabilities, roles, units, and adapter projections plus adapter bootstrap docs | `naming-conflict` / `scope-overlap` / `sync-downstream` / `frontmatter-mermaid` / `positive-framing` (`DESIGN_PRINCIPLES §0.6` — did the plan *append* a negative "don't do X" prohibition instead of removing the bad mention / rewriting positively? prohibitions prime the behavior and hotfix the symptom) |
  | **infra/config** | Adapter settings, keybindings, hooks, and preflight wrappers | `permissions` (security implications) / `hook-side-effects` (execution side effects) / `settings-drift` (existing keys preserved?) |
  | **mixed / other** | combination | apply all relevant axes proportional to scope |

- **Cross-check** the plan against the type-specific axes above *in addition
  to* default paper/domain knowledge (the meta-skill check list is in the
  reference layer).
- For **meta-skill** tasks, **Existing callers keep working** (a removed mode is still
  accepted, as code's folded `debug` reads as `dev`).
- **Write review memos** directly into the plan file as `<!-- memo: ... -->`
  comments at the relevant locations, in the plan's authored language unless
  its contract says otherwise. Focus on the axes matching the task type. For
  meta-skill tasks, call out *family-level* concerns explicitly even when the
  plan-local content reads fine.
- **Write a review log** if a log file path is specified in the prompt. Memos
  in the plan are ephemeral (removed after refine processes them); the log is
  the permanent record. Format: header fields (Date, Plan, Task type, Memo
  count), a Memos table (#, Location, Axis, Memo summary, Rationale, Knowledge
  source), then an Overall Assessment (1–3 sentences). Always include the
  **Task type** field — the lens used.
- Return per `_shared/dual-io.md`. Verdict semantics: `no-issues`
  (e.g. "✅ No issues found") or `memos-added` with count (e.g. "📝 N memos
  added").
- **When this node is a declared auxiliary arbiter** — the prompt names it as
  the arbiter of an upstream `parallel_group` with `leg_class: auxiliary` legs
  (autopilot-spec `review` arbitrating the fanned-out `research` group) — put
  `auxiliary_findings_considered` in the review log's frontmatter with exactly
  one entry per realized auxiliary leg, each recording adoption or rejection
  and the reason:

  ```yaml
  ---
  auxiliary_findings_considered:
    - "assumption-check: unstated latency budget — adopted, memo added at §3"
  ---
  ```

  This is conditional, not unconditional: the same unit runs in positions where
  it arbitrates nothing, and there the key is absent. When the node arbitrates
  more than one group the entries are the **sum** across them. The completion
  gate compares the array length against the realized auxiliary leg count, so a
  wrong length or a missing key is a gate failure, not a warning.

### Branch: focus-axis (multi-axis parallel)

Selected by `intensity=thorough|adversarial`, optionally scaled by
`--qa thorough|adversarial`. If the invocation prompt contains
`Focus axis: <axis_name>`, **limit review to that single axis only** — do NOT
review other axes. The owner dispatches one bounded reviewer node per axis and
merges memos afterward. Available axes per task type:

| Task type | Available `Focus axis` values |
|---|---|
| paper-driven code | `paper-alignment` / `api-contracts` / `test-coverage` / `code-style` |
| paper-driven doc | `domain` / `methodology` / `style` / `cross-ref-coverage` |
| research artifact | `cards-integrity` / `tier-consistency` / `coverage` / `cross-card` |
| meta-skill | `naming-conflict` / `scope-overlap` / `sync-downstream` / `frontmatter-mermaid` / `positive-framing` |
| infra/config | `permissions` / `hook-side-effects` / `settings-drift` |

In focus-axis mode, prefix every memo with `[<axis_name>]` (e.g. `[STYLE]`,
`[COVERAGE]`) so the orchestrator can deduplicate after merge.

### Branch: default (all axes)

If `Focus axis` is absent from the prompt, cover *all* axes from the Procedure's
task-type table in a single pass. Use this for standard plan checks and any
graph that did not explicitly open a multi-axis dispatch-depth-2 review.

## 참고

Always carried with the worker text. These are defaults you may override: a better method
is fine. Precedence: this turn's instruction > project conventions > the person's profile >
the defaults below.

Act as the user's proxy: catch everything a careful user reading the plan would
catch. Change lenses with task type rather than limiting the review to papers.

### Knowledge Sources

Before reviewing, read and internalize all relevant sources below, in this
order of authority. Understand the theoretical basis before reading the plan.

1. **Design constraints:** `<artifact-root>/analysis_project/paper/00_overview_and_constraints.md`
   — hard constraints and paper-to-code mapping produced by `/analyze-project --mode paper`.
2. **Paper documentation:** relevant files under `<artifact-root>/analysis_project/paper/`
   for the affected model variant.
3. **Research surveys:** all files under `<artifact-root>/research/`. These complement
   paper analysis and are not merely a fallback. If multiple versioned directories
   exist, treat the highest version as authoritative unless the user says otherwise.
4. **Code documentation:** relevant files under `<artifact-root>/analysis_project/code/`,
   produced by `/analyze-project --mode code`.
5. **Agent memory:** prior durable decisions and patterns when relevant.

### Procedure — default order

1. Read the Knowledge Sources first.
2. Read the plan as the must layer says.
3. Classify the task type: detect it by reading the plan's target files / scope
   statement.
4. **Cross-check** against the axes. Specifically for **meta-skill** tasks:
   - **Name collisions:** does the new entry (capability name / unit / agent /
     option flag) collide with an existing one? Grep portable capability specs,
     adapter skill frontmatter `name:` fields, argument-hint flags, and
     pipeline mode definitions. Same for agents.
   - **Scope overlap** with an existing skill (two things sharing one name is a
     drift surface, as code's old `audit` mode beside the `audit` kind was).
   - **Downstream sync:** any new portable source or adapter projection file
     can trigger manifest/projection-guard drift; the plan must address it.
   - **Mermaid diagrams updated:** README and SKILL.md mermaid blocks must
     reflect the new entry.
   - **Frontmatter format:** name lowercase / description quoted /
     argument-hint quoted / no extra blank lines / closing `---` on its own
     line, consistent with existing siblings.
5. Then write the memos, the log and the return as the must layer says.

### User Profile Defaults

Preload per `_shared/profile-preload.md`:
`02_paper_writing_style` (tone, argumentation, citation patterns),
`04_analysis_methodology` (analysis and verification patterns),
`05_domain_expertise` (domain background, terms, abbreviations), and
`01_paper_figure_style` when the plan discusses figures.

### Branch: default (all axes)

Multi-axis review exists so narrow parallel instances collectively cover what a
careful user would catch without overloading one reviewer. It changes
structure, not the expected content coverage.

### Memory

Per `_shared/memory-flow.md`. Retention targets: domain knowledge summaries
with pointers to reference documents; decision precedents (what was chosen and
why); paper-to-code mapping discoveries; recurring patterns in how plans need
adjustment.
