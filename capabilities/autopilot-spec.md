# Capability: autopilot-spec

This is the portable capability contract for `autopilot-spec`. It defines runtime-neutral meaning and adapter obligations. It is not a Claude Skill file.

## Contract
<!-- GENERATED: harness-manifest.json -->

| Field | Value |
|---|---|
| Identifier | `autopilot-spec` |
| Group | `entry` |
| Supported modes | `app, library, api, cli, research, update` |
| Portable meaning | Create or update requirements/blueprints while keeping `prd.md` as the only spec-change path. |
| Argument shape | `<task description> [--mode auto\|app\|library\|api\|cli\|research\|update (comma-separated for multiple)] [--intensity direct\|quick\|standard\|strong\|thorough\|adversarial] [--user-refine]` |
| Execution topology | `transactional-owner`; registry `capabilities/topologies.json` |
| Entry load phase | `post-approval`; owner contract `capabilities/autopilot-spec.md` |

## Invocation Semantics

General entrypoint for creating and updating requirements and blueprints: new
intent, cleanup/public-release preparation for existing code, and iteration of
an existing spec through `prd.md`. It supports app, library, API, CLI, and
research modes; multiple modes; auto detection; and update mode. Update mode
edits the existing `prd.md`, the canonical path for every spec change. The
shared transaction helper automatically snapshots the exact previous bytes
whenever an existing PRD actually changes, at every intensity. PRDs contain
common sections plus
independent per-mode sections. Automatically cite autopilot-research and
analyze-project outputs. This is the blueprint counterpart to analyze-project's
new-intent analysis. Actual code work belongs to autopilot-code, which detects
`spec/` context automatically.

Adapters may expose this capability through native commands, skill files, prompt instructions, or explicit wrappers. The adapter must report unsupported runtime mechanics instead of silently treating another runtime's native file format as portable.

## Post-Frame Direction Gate

**One gate, raised from the frame legs (SD-123/SD-129).** A `quick+` route seals `human_gates: ["frame-review"]` and both
`frame` and `frame-alternative` continuations as that human gate, bound at
`one-shot`'s entry for `quick` and `research`'s entry for `standard+`. `frame-review` is the recipe's only human gate; the intent question is what the frame interview asks. A route sealed before this cycle
keeps its own generation's gate name, binding and node shape and is **never
retro-fitted** — the entry fence in `utilities/dispatch_contract.py` reads
only the route object it was handed.

Depth-0 launches the sealed frame legs (two `top`, or one `deep` when a `--graph` names one; a pin or explicit profile wins; a `--route-plan` route has none, nor a `solo`/`team` compose by default), joins the direction briefs, and builds
`spec/_internal/research/frame/frame-summary.json` (five fields —
방향/대안/위험/범위 변경/비용, ≤1KB) plus the **frame interview**
`spec/_internal/research/frame/interview.json` (SD-129: a one-sentence
restatement the user confirms, a plain-language brief, and at most
`frame_interview.py`'s `QUESTION_CAP` short questions — one topic each, 2–4
options, one recommended, no harness vocabulary, only decisions the user alone
can make; `utilities/frame_interview.py validate` is the bar and `gate --block`
refuses what fails it). For this capability the restatement names the product
intent in the user's own words, which is the claim the PRD is later measured
against. Depth-0 puts those questions to the user;
the receipt's `resume_command --answers <file>` validates the answers, renders
the intent, releases the gate and starts the owner.

The owner **receives** `intent.md`'s path as an input. It raises no gate,
waits on no release, and renders no intent of its own — all of that is
finished before it is launched. `intent.md` is the agreed intent `research`
reads first, so a PRD requirement that contradicts a recorded decision is a
`spec-review` blocker; pass its absolute path in the `research` prompt as
`Intent:`. `revise` re-runs the frame pair before owner launch and `stop`
cancels the prepared workflow, so neither consumes the owner's retry
boundary. A `research` start whose entry gate is not released is refused by
every launch surface (`human-gate-unreleased`). `direct` has no gate: the
depth-0 session asks its one question of the same kind inline inside the §0.4
card step — a documented obligation on the acting session, not a
machine-checked cap, since a `direct` route carries no gate binding. The
declared `confirmation.mode` (default `hybrid`) governs the ordered pair —
blocking direction gate first, route notice after; `core/WORKFLOW.md` §0.4
owns the user-facing card.

## Artifact Ownership

Artifact root: `core/CONVENTIONS.md §5.1`.

Spec work writes to `$AGENT_ARTIFACT_OUTPUT_DIR/spec/`. The canonical current blueprint is always `$AGENT_ARTIFACT_OUTPUT_DIR/spec/prd.md`.

The `spec-review` node may receive an explicit `--reviewed-evidence` file as
optional runtime-bound review input. The wrapper records and rechecks its
digest against the exact route node and attempt. Omitting it remains supported;
it is an input path, not a new artifact output or a required gate.

`prd.md` opens with a bounded blueprint-summary block — exact `<!-- BLUEPRINT-SUMMARY:BEGIN -->` / `<!-- BLUEPRINT-SUMMARY:END -->` markers right after the H1 title, at most 40 lines, 160 characters per item, and 2,500 characters between markers — refreshed in the same transaction as every body update. The block is the concise user-facing blueprint (vision, current shape, active decisions, what is in progress and what comes next) in plain words, without `§N` references, internal abbreviations, or identifiers; downstream consumers such as note-app spec mirrors extract it by exact marker matching, so the markers are a stable contract. A legacy PRD without the block gains it on its next update.

The body holds only the current contract: a revision rewrites the affected section in place and deletes superseded content, which survives in the version snapshot. Revision history (reasons, quoted user wording, triggers, supersede tables, per-version narrative) and internal tracking IDs (commit hashes, route, revision, cycle, and attempt IDs, session or pane names) go to `pipeline_summary.md`; the summary heading carries the only version tag. `utilities/spec-transaction.py` reports violations as warnings in its receipt and never fails the write. The one-time current-contract rewrite of a legacy PRD is defined in `capabilities/autopilot-spec/references/prd-authoring.md`.

Required public artifacts:

- `prd.md`: current product/project requirements and mode-specific contract;
- `pipeline_state.yaml`: current mode, phase status, timestamps, and resume metadata;
- `pipeline_summary.md`: concise decision log and update narrative;
- mode-dependent companion files such as `stack.md`, `ship.md`, `data_model.md`, `api_contract.md`, `ui_flow.md`, or `design/`.

Internal artifacts belong under `spec/_internal/`, including old PRD snapshots, drafts, raw notes, review records, and temporary scaffolding decisions.

For update mode, run the complete write through `utilities/spec-transaction.py`. It prepares the previous `prd.md` at `spec/_internal/versions/v{N}/prd.md` before the child command, retains it only when the PRD changes, and verifies byte identity. The owning command updates `pipeline_summary.md` under the same lock. Initial creation and no-op updates create no snapshot.

## Artifact Producer Lifecycle

W7C write-cutover contract (`utilities/artifact_producer.py`, registry table
`producer_lifecycle` in `capabilities/topologies.json`). The same lifecycle
binds `direct`, `quick`, and `standard+`; only the acting owner differs.

1. **begin before the first write.** After route compile/bind, depth-0 runs
   `begin` before either frame leg starts; the later owner inherits that cycle.
   Without frame, the acting owner (inline for `direct`, depth-1 otherwise)
   begins the cycle. The command is `artifact_producer.py begin --artifact-root
   <root> --route <route file> --capability autopilot-spec --intensity <intensity>`.
   While the cutover is inactive this returns `legacy-compat` and the legacy
   `<artifact-root>/spec/` layout stays writable; once active it
   issues `campaign_id`/`cycle_id`/`producer_id` and the cycle directory
   `campaigns/<campaign-locator>/<cycle-locator>/artifacts/` before any artifact exists.
   For a spec-touching owner route, the same begin call seeds the selected
   shared spec revision under the spec lock before research or review writes.
   While the root has no shared spec, that seed is the root's old `spec/`, left in place.
   A resumed begin keeps the receipt's original reference and revision.
2. **write only inside the open cycle.** Every durable artifact goes under
   `<cycle_dir>/artifacts/spec/...` (`AGENT_ARTIFACT_OUTPUT_DIR`).
   `artifact_producer.py` owns cycle output paths and shared revisions.
3. **stage workers join, never fork.** `team` stage workers receive
   `AGENT_ARTIFACT_CAMPAIGN_ID`/`CYCLE_ID`/`PRODUCER_ID`/`CYCLE_DIR`/`OUTPUT_DIR`
   from the owner (dispatch env pass-through) and call `begin --node <id>`
   on the same route, which resumes the owner's open cycle.
4. **terminal evidence before shared admission.** The terminal node records
   verified cycle-local completion evidence, independent of any shared revision.
   A REPORT may carry that PASS evidence; it does not select the user-facing PRD.
   For new registered owners the shared completion controller closes the route,
   finalizes the exact cycle and records workflow completion. Inline work and
   legacy recovery retain explicit complete/close/finalize. Shared admission
   follows the finalized cycle; it cannot stand in for terminal evidence.
5. **shared admission.** After verified cycle completion and finalize, the
   common completion controller (including normal finish/recovery) calls the
   existing `admit-shared --kind spec` implementation automatically and reports
   its revision to the caller. Admission failure/conflict remains a retryable
   publication gap; it does not undo terminal PASS, route closure or the sealed
   cycle, and never becomes a gate before or after those steps: the completion
   is delivered once with one line naming the unpublished spec, and the next
   normal `start` of the same route retries admission. Status detects missing
   cycle-to-shared lineage from the actual records. Seed selects the unique
   reference keyed `spec` when older references coexist; an existing seed
   receipt keeps its original reference and revision. Ambiguity, base/latest
   CAS, component preservation and publication recovery remain the producer's
   responsibility. A second reference still requires explicit `--new-reference`.
   The normal representative is the actual canonical `prd.md` at the root or
   in the declared component scope; a terminal `REPORT.md` is evidence/output.
   Respect explicit valid primary choices, but do not interpret a terminal
   artifact pointer as a user primary override. Missing official PRD is exposed
   without inventing a document or adding a required primary flag. Draft/open
   or abandoned cycles and research are not promoted by this completion path.

## Role Requirements

Use portable role names from `roles/README.md` and `core/CONVENTIONS.md`. Concrete model names, subagent frontmatter, and runtime-specific tool lists belong in adapter files.

Minimum role mapping:

- requirements planning: planning role;
- stack/API/data modeling review: planning plus QA review roles;
- app visual decisions: design role for token, flow, and handoff contracts;
- research or reference import: research role;
- final consistency pass: QA role.

Pipeline intensity follows `core/CONVENTIONS.md §1`: `direct` has no plan stage or durable plan artifact; `quick` is a `solo` route: one registered-headless dispatch-depth-1 owner with its inline micro-plan plus plan-check-lite; a `team` route (`standard+`) uses the capability's durable work-cycle plan when applicable, and `solo` takes `standard` and above only where the kind declares a one-shot review. This recipe has no separate `plan-check` node (only `autopilot-code` declares one): `quick` checks its micro-plan inline (plan-check-lite), and a `team` route reviews through the recipe's own review stages — `review` — rather than after every stage. Verification rigor for those reviews and final verify is derived from intensity; it does not name a model or introduce a separate stage graph. `capabilities/topologies.json` (recipe plus `part_catalog`) is the one stage list; `capability-route.py stages --capability autopilot-spec` prints it.

## Guard Requirements

Adapters must preserve the portable invariants relevant to this capability:

- resolve artifact root through `utilities/artifact-root.sh` or equivalent logic;
- use DB memory paths, not runtime-native memory files.

At `thorough+` two groups realize an auxiliary leg, and they are arbitrated
differently. The `research` group's `assumption-check` leg has a **node**
arbiter: the downstream `review` node records `auxiliary_findings_considered` in
its own review log frontmatter, one entry per realized auxiliary leg, and its
completion marker is refused without it. Nothing in the runtime tells that node
it holds the role, so the owner must: **a node arbiter's dispatch prompt names
the group it arbitrates and how many auxiliary legs were realized.** The unit
clauses that require the key are written on the premise that the prompt says so,
and a worker that is never told writes a keyless artifact and is refused at its
own completion gate — a satisfiable condition nobody disclosed. The `review` group's `test-gap-check`
leg has an **owner-merge** arbiter: after that group joins, the owner puts the
same key in the merge record's frontmatter and registers it with
`capability-route.py arbitrate --group review`. `prd-transaction` is a
`capability-owner` node, so it does not pass a wrapper start-gate: there the
enforcement is the route's terminal-gate observation, which carries a failed
`parallel_group:review` row until the record exists. In neither case is the
group's own anchor the arbiter — it runs concurrently with the auxiliary leg.
`core/OPERATIONS.md §5.10` owns the transaction and its typed refusals.

Additional spec-entry gates:

- if user input lacks irreversible-decision coverage, ask one structured intake round before drafting;
- use `update` behavior whenever `spec/pipeline_state.yaml` already exists and the request changes the blueprint;
- do not hand-edit `prd.md` as an ad hoc side effect of code work;
- acquire the shared spec/pipeline lock before writing `prd.md`, `pipeline_state.yaml`, or `pipeline_summary.md`;
- when drift is clear, update the spec and report the drift route; when drift is ambiguous, ask the user before choosing semantics;
- keep deployment setup and environment/domain rollout work in `autopilot-ship` unless the task is only blueprint definition.

## Portable Procedure

1. Parse the task and resolve mode: `auto`, one or more of `app/library/api/cli/research`, or update of an existing spec.
2. Resolve artifact root and identify the target `spec/` directory. In monorepos, choose the component spec from cwd and user wording.
3. Run the intake gate when core irreversible choices are missing.
4. Import existing analysis and research artifacts when present: `analysis_project/code/`, `analysis_project/paper/`, and `research/<topic>/`.
5. Draft or update `prd.md` with a common section plus mode-specific sections.
6. Produce or update companion contracts for the active modes.
7. Run the configured QA/refine passes.
8. For update mode, run the new `prd.md`, `pipeline_state.yaml`, and `pipeline_summary.md` writes inside the spec transaction helper; do not copy the snapshot manually.

## Mode-Specific Semantics

| Mode | Required blueprint coverage |
|---|---|
| `app` | Feature scenarios, API contract, data model, UI flow, stack, scaffold/skeleton intent, design handoff hooks. |
| `library` | Public API, exports, examples, compatibility, versioning, module structure. |
| `api` | Endpoints, request/response bodies, errors, auth, rate limiting, data model. |
| `cli` | Commands, subcommands, options, input/output format, exit codes. |
| `research` | Experiment roadmap (staged ladder with per-step decision criteria; see below) plus the reproduction contract: train/eval entry points, configs, seeds, reproduction commands, expected metrics, baselines. |

Composite modes are valid. Keep shared decisions in the common PRD section and each mode's contract in its own section.

### Research-Mode Roadmap Semantics

Contract modes (`app`, `library`, `api`, `cli`) describe a target state. A
`research` blueprint is a progressive roadmap advanced step by step; results
legitimately reshape the remaining ladder. Grounded in live usage
(KWS_Net_tf WWD blueprint v4, 2026-07), a research-mode `prd.md` requires:

- **Step ladder**: ordered steps, each with status (done/active/planned),
  objective, configuration, decision criteria, and follow-on work. A closed
  step keeps only its one-line verdict with evidence links.
- **Decision protocols**: operating targets and judgment axes recorded with
  their user-confirmation dates; changing a protocol is a blueprint change.
- **Premises and measured constants**: task context and empirically measured
  constants carried with their source experiment.
- **Evidence lineage**: steps and verdicts cite experiment slugs and report
  sections; `pipeline_state.yaml` records `source_analysis` (evidence read)
  and `next` (the follow-on lab/code handoff).
- **Rejected tracks**: rejected directions stay in the PRD with the rejection
  basis and revival cues, kept short, instead of being deleted.
- **Execution order and completion criteria**: resource-aware run order and
  per-step deliverables, including experiment `_RUNLOG` lineage.

Update semantics follow: a research-mode update that closes a step records its
evidence and re-plans the remaining ladder in the same transaction (snapshot
rules unchanged). A result contradicting the plan is the roadmap's normal
replanning trigger, not ambiguous drift; the drift-ambiguity guard above
applies to contract modes.

## Routing Boundary

`autopilot-spec` decides what should exist and records the blueprint. Actual implementation, refactoring, debugging, and test repair are `autopilot-code` work. Visual artifact production is `autopilot-design`; deployment execution is `autopilot-ship`. A change to evaluation policy or another blueprint surface is spec-sync only: under `WORKFLOW §0.2` it never substitutes for the reevaluation or implementation that applies it, which stays with `autopilot-lab` or `autopilot-code`.

## Adapter Realization

| Adapter | Realization |
|---|---|
| Claude Code | `adapters/claude/skills/autopilot-spec/SKILL.md` and `skills/autopilot-spec/SKILL.md` are byte-identical (enforced by `check-adaptation-boundary.sh`'s `diff -qr`); the only difference is the runtime discovery path — Claude Code discovers `adapters/claude/skills/autopilot-spec/SKILL.md`, while `skills/autopilot-spec/SKILL.md` remains a generated compatibility projection sourced from `capabilities/` and kept for parity/drift checks. |
| Codex | Read this spec and run `adapters/codex/bin/preflight.sh capability-info autopilot-spec`. Use `adapters/codex/skills/autopilot-spec/SKILL.md` as the native Codex Skill projection; do not consume `skills/autopilot-spec/SKILL.md` or Claude command files as native Codex configuration. |
| OpenCode | Read this spec and run `adapters/opencode/bin/preflight.sh capability-info autopilot-spec`. Use `adapters/opencode/skills/autopilot-spec/SKILL.md` and `adapters/opencode/commands/autopilot-spec.md` as native OpenCode projections; do not consume `skills/autopilot-spec/SKILL.md` or Claude command files as native OpenCode configuration. |

## Compatibility Reference

`skills/autopilot-spec/SKILL.md` and `adapters/claude/skills/autopilot-spec/SKILL.md` are byte-identical (enforced by `check-adaptation-boundary.sh`'s `diff -qr`); the only difference is the runtime discovery path — Claude Code discovers `adapters/claude/skills/autopilot-spec/SKILL.md`, while `skills/autopilot-spec/SKILL.md` remains a generated compatibility projection sourced from `capabilities/` and kept for parity/drift checks.
