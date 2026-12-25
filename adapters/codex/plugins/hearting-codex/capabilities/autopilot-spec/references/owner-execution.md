# autopilot-spec

Read only this file for owner procedure. Run only the runtime commands your Route steps and the latest receipt print; never assemble a runtime command yourself. Read another reference or `core/` only when a receipt or Route step names that section. Named task inputs and artifacts remain inputs to read; policy cross-references below are lookup locations, not additional required reading.

Create or update a product or technical blueprint without implementing the product itself. While the cutover is inactive, store outputs under `<artifact-root>/spec/`; once active, every durable artifact goes under the open cycle's `<cycle_dir>/artifacts/spec/...` (`AGENT_ARTIFACT_OUTPUT_DIR`, the resolved path a worker's own prompt already carries — `capabilities/autopilot-spec.md#L113-114`). Use the three-tier output convention (`<agent-home>/core/CONVENTIONS.md#5-skill-output-convention--t1t2t3`) and plain names without numeric prefixes: `prd.md` as the always-current T1 document, plus `stack.md`, `design/`, `ship.md`, `pipeline_state.yaml`, and `_internal/`. Resolve `<artifact-root>` using the workspace assumption (`<agent-home>/core/CONVENTIONS.md#51-workspace-assumption`).

## Intake Gate

At entry, check whether the request covers the irreversible decisions relevant to the selected mode, such as stack, authentication, database, deployment target, and core entities. If coverage is insufficient, run one structured clarification round with an escape option under CONVENTIONS §6.6 (`<agent-home>/core/CONVENTIONS.md#66-autopilot-intake-gate`). Skip the gate when explicit arguments are already sufficient, the decisions are already stated, the work is intentionally throwaway, or the run is resuming known state. No extra flag is required.

## Modes

| Mode | Scope | Required blueprint content |
|---|---|---|
| `app` | User-facing application | Features, scenarios, API contract, data model, UI flow, stack, scaffolding, and skeleton |
| `library` | Public library or package | Exported functions, classes, and types; usage; compatibility; versioning; module structure |
| `api` | Backend service without a UI | Endpoints, bodies, errors, authentication, rate limits, and data model |
| `cli` | Command-line tool | Commands, options, subcommands, input/output, and exit codes |
| `research` | Experiment roadmap and reproducible research code | Step ladder with per-step decision criteria and evidence lineage, plus train/eval entrypoints, configs, reproduction commands, expected metrics, and baseline comparison |
| `update` | Existing blueprint change | Canonical `prd.md` update with version and decision history |

Combine modes naturally when one project has several public surfaces, such as `library,cli` or `research,cli`. Organize the PRD into shared requirements plus mode-specific sections.

Implementation, refactoring, and debugging belong to `autopilot-code`, which reads `spec/` before changing source. UI-only design belongs to `autopilot-design`; deployment setup belongs to `autopilot-ship`.

```text
autopilot-research + analyze-project
  → autopilot-spec
  → optional autopilot-design
  → repeated autopilot-code
  → optional autopilot-ship for application release setup
```

## Invocation

- Default `--mode` to `auto`; infer one or more modes from the request, existing code, and existing artifacts.
- Derive verification rigor from `--intensity`; there is no separate `--qa` axis. Use the canonical mapping (`<agent-home>/core/CONVENTIONS.md#11-verification-rigor-tiers`), with standard as the ordinary durable-spec default and escalation based on risk.
- Enable `--user-refine` only when the user explicitly asks to pause for review.
- Treat an explicit `autopilot-spec` invocation as the routing decision.

Route narrower work directly:

- implementation, refactoring, or debugging → `autopilot-code`
- UI design without blueprint changes → `autopilot-design`
- a small implementation-only edit or rename → the `dev/*` units under the owning code workflow
- deployment, environment, domain, or migration setup → [`autopilot-ship`](../../autopilot-ship.md)

## Language Rule

Follow an explicit artifact or audience language when provided. Otherwise, write `prd.md`, supporting specs, and user-facing reports in the conversation language according to `<agent-home>/roles/response-policy.md`. Preserve code identifiers, file paths, public API names, commands, and technical terms when translation would reduce precision. The language of this skill file does not set the artifact language.

## Canonical Spec-Change Contract

`spec/prd.md` is the single current source for specification decisions, and this capability's update mode is the only supported path for changing it.

- **Update mode**: route every `prd.md` change through this capability, whether initiated by the user, drift found during `autopilot-code`, or a post-run correction. Existing `pipeline_state.yaml` activates update mode on re-entry; do not hand-edit `prd.md` ad hoc.
- **Version snapshot**: run every existing-`prd.md` update through the `utilities/spec-transaction.py` command your Route steps print, replacing only its `<apply command>`. The helper prepares the exact current bytes before the child command, retains and verifies `_internal/versions/v{N}/prd.md` whenever the PRD changes, and creates nothing for initial/no-op updates. Major and minor classify review/history only; neither may bypass the snapshot. After five accumulated minor edits, recommend `/audit` without running it automatically.
- **Earlier records**: the cycle's spec copy holds only the files you edit. Read earlier versions, research and reviews, and any `_internal/...` path the PRD names, under `<artifact-root>/shared/spec/<reference-id>/current/`; do not copy them in.
- **Blueprint summary block**: every `prd.md` opens with a bounded summary block right after the H1 title, wrapped in exact `<!-- BLUEPRINT-SUMMARY:BEGIN -->` / `<!-- BLUEPRINT-SUMMARY:END -->` markers (≤40 lines, ≤160 characters per item, ≤2,500 characters between markers). Refresh it in the same lock transaction as every body update; a legacy PRD without the block gains it on its next update. Format and content rules live in `prd-authoring.md`; downstream consumers (e.g., note-app spec mirrors) extract the block by exact marker matching, so never rename or restructure the markers.
- **Current-contract body**: the body holds only the current contract; history and internal tracking IDs go to `pipeline_summary.md`. `spec-transaction.py` reports readability findings in its `readability` event without blocking. Body rules and the one-time rewrite procedure live in `prd-authoring.md`.
- **Intake gate**: apply the one-round decision-coverage check described above.
- **Concurrency lock**: immediately before entering a write stage, acquire `.pipeline-lock` under the contract in `prd-authoring.md` and OPERATIONS §5.8. If blocked, stop writing and report the owner and recovery path.
- **Confirmation and forbidden zones**: follow `operations-and-examples.md` for Continue, Revise, Back-jump, and Stop behavior and for deployment, billing, DNS, and real-secret boundaries.

## Reference Index

| File | Load policy | Contents |
|---|---|---|
| `invocation-and-modes.md` | Only when a receipt or Route step names it | `--mode`, `--intensity`, `--user-refine`, mode clues, `pipeline_state.yaml` detection, step classification, confirmation summary, update-mode contract, and version management |
| `prd-authoring.md` | Only when a receipt or Route step names it | Information collection, one-screen confirmation, concurrency guard, three-part PRD authoring, semantic/rule boundary checks, PRD template, architecture diagrams, and bundled-update logic |
| `scaffolding.md` | Only when a receipt or Route step names it | Reference-source selection, repository or checkpoint acquisition, pretrained-checkpoint preflight, `dev/new-lib` unit work, result confirmation, and Step 5 gate |
| `operations-and-examples.md` | Only when a receipt or Route step names it | `autopilot-ship` routing, forbidden zones, gate branches, pipeline-state management, return format, optional agent-owned continuity notes, and worked examples |

## Artifact Producer Lifecycle (W7C)

The spec route worktree must have a branch, even when all outputs go to the
canonical artifact root. Before route compilation or child dispatch, check
`git symbolic-ref --quiet --short HEAD`. If detached, create a fresh branch at
that HEAD with `git switch -c <new-branch>`; preserve all existing work.

Owner-executed, same at every intensity (`direct` inline; `quick`/`standard+`
by the dispatch-depth-1 owner). Full contract: `capabilities/autopilot-spec.md`
§Artifact Producer Lifecycle and `producer_lifecycle` in
`capabilities/topologies.json`.

1. After the route is compiled and bound, and before the first durable
   artifact: `python3 <agent-home>/utilities/artifact_producer.py begin
   --artifact-root <root> --route <route file> --capability autopilot-spec
   --intensity <intensity> --env-file <env>`; export the returned
   `AGENT_ARTIFACT_*` variables. `legacy-compat` means the cutover is inactive
   and the legacy `spec/` layout is still the write target.
2. Write every artifact under `$AGENT_ARTIFACT_OUTPUT_DIR/spec/...`; never
   write to a legacy top-level bucket while the cutover is active, never write
   under `shared/`.
3. Pass the exported `AGENT_ARTIFACT_*` variables to every stage dispatch
   (the adapters forward them); stage workers call `begin --node <id>` and
   join the same cycle.
4. Complete the terminal node using the verified cycle-local PRD as evidence. The runtime completion controller owns registered route closure and producer finalization; return the exact handoff without manually closing or finalizing the route.
5. Shared admission follows the capability's separate admission contract when applicable.
