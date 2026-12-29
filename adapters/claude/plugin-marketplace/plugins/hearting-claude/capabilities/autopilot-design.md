# Capability: autopilot-design

This is the portable capability contract for `autopilot-design`. It defines runtime-neutral meaning and adapter obligations. It is not a Claude Skill file.

## Contract
<!-- GENERATED: harness-manifest.json -->

| Field | Value |
|---|---|
| Identifier | `autopilot-design` |
| Group | `entry` |
| Supported modes | `default, media` |
| Portable meaning | Visual-design pipeline coordinating references→tokens→components→review→handoff. |
| Argument shape | `<design task or app path> [--scope ui\|webapp\|slide\|icon\|diagram\|mixed] [--artifact standalone\|project] [--from <phase>] [--intensity direct\|quick\|standard\|strong\|thorough\|adversarial]` |
| Execution topology | `staged`; registry `capabilities/topologies.json` |
| Entry load phase | `post-approval`; owner contract `capabilities/autopilot-design.md` |

## Invocation Semantics

Unified design pipeline — orchestrates design-init → design-refs → design-tokens → design-components → design-review → design-handoff. For visual artifacts across UI/UX, slides, diagrams, icons, logos. Can be invoked standalone or auto-delegated from autopilot-spec Phase 2. Distinct from autopilot-draft (text-only documents) — autopilot-design handles visual deliverables. A runtime design harness must render every output for visual self-verification (preview/screenshot/console/eval_js/view_image where supported), run a separate-context verifier gate for console/layout breakage, apply shared design rules and reusable scaffold assets, and support PDF/PPTX/single-HTML bundle export where available. Outputs can be a self-contained single-file HTML preview viewable without any project stack.

Adapters may expose this capability through native commands, skill files, prompt instructions, or explicit wrappers. The adapter must report unsupported runtime mechanics instead of silently treating another runtime's native file format as portable.

## Post-Frame Direction Gate

**One gate, raised from the frame legs (SD-123/SD-129).** A `quick+` route seals `human_gates: ["frame-review"]` and both
`frame` and `frame-alternative` continuations as that human gate, bound at
`one-shot`'s entry for `quick` and `refs`'s entry for `standard+`. `frame-review` is the recipe's only human gate, because a route
must have exactly one place a person is asked for direction. A route sealed
before this cycle keeps its own generation's gate name, binding and node
shape and is **never retro-fitted** — the entry fence in
`utilities/dispatch_contract.py` reads only the route object it was handed.

Depth-0 launches the sealed frame legs (two `top`, or one `deep` when a `--graph` names one; a pin or explicit profile wins; a `--route-plan` route has none, nor a `solo`/`team` compose by default), joins the direction briefs, and builds
`designs/01_refs/frame-summary.json` (five fields — 방향/대안/위험/범위
변경/비용, ≤1KB) plus the **frame interview**
`designs/01_refs/frame/interview.json` (SD-129: a one-sentence
restatement the user confirms, a plain-language brief, and at most
`frame_interview.py`'s `QUESTION_CAP` short questions — one topic each, 2–4
options, one recommended, no harness vocabulary, only decisions the user alone
can make; `utilities/frame_interview.py validate` is the bar and `gate --block`
refuses what fails it). Depth-0 puts those questions to the user;
the receipt's `resume_command --answers <file>` validates the answers, renders
the intent, releases the gate and starts the owner.

The owner **receives** `intent.md`'s path as an input. It raises no gate,
waits on no release, and renders no intent of its own — all of that is
finished before it is launched. `intent.md` is the agreed intent `refs` reads
first (genre/audience/claim scope collapse to design's own fields — 방향/대안/
위험/범위 변경/비용 — plus recorded Decisions), so a reference brief that
contradicts a recorded decision is a `design-review` blocker; pass its
absolute path in the `refs` prompt as `Intent:`. `revise` re-runs the frame
pair before owner launch and `stop` cancels the prepared workflow,
so neither consumes the owner's retry boundary. A `refs` start whose entry
gate is not released is refused by every launch surface
(`human-gate-unreleased`). `direct` has no gate: the depth-0 session asks its
one question of the same kind inline inside the §0.4 card step — a documented
obligation on the acting session, not a machine-checked cap, since a `direct`
route carries no gate binding.

The declared `confirmation.mode` (default `hybrid`) governs the ordered pair —
blocking direction gate first, route notice after; `core/WORKFLOW.md` §0.4 owns
the user-facing card.

## Ending in a Choice

When the design is the first half of a development job that changes the screen
(`core/WORKFLOW.md` "Screen first"), the route's end product is one to three
options with a comparison for the person to choose from. The choosing is not a
stage and not a unit: it is the conversation between the opening session and
the person. The chosen option goes to the development task with `--chosen <path>`
(and `--parent-cycle` for the design cycle); the list confirms it only when its
sealed finished version matches. Leave the `handoff` stage out of such a route
(`--shape team --graph refs,build,visual-verify,critic-review`, which compose
accepts); the development handoff is packaged after the choice. A route that is
meant to hand over straight away keeps `handoff`. Neither form adds a gate or a
required input.

The `media` mode (video, audio, image sets: `--capability-mode media --shape team
--graph build,render,visual-verify,critic-review`) ends the same way: the opening
session shows the final file and the review verdicts, then asks the one registered
question (`core/WORKFLOW.md` "Screen first": as-is / segment to fix / hold). A fix answer
reopens the same campaign and folder from `render`. `render` is an optional stage that
only this mode offers; it renders into the project's own `out/` or `build/` in place.

## Artifact Ownership

Artifact root: `core/CONVENTIONS.md §5.1`; output placement: `§5`.

## Artifact Producer Lifecycle

W7C write-cutover contract (`utilities/artifact_producer.py`, registry table
`producer_lifecycle` in `capabilities/topologies.json`). The same lifecycle
binds `direct`, `quick`, and `standard+`; only the acting owner differs.

1. **begin before the first write.** After route compile/bind, depth-0 runs
   `begin` before either frame leg starts; the later owner inherits that cycle.
   Without frame, the acting owner (inline for `direct`, depth-1 otherwise)
   begins the cycle. The command is `artifact_producer.py begin --artifact-root
   <root> --route <route file> --capability autopilot-design --intensity <intensity>`.
   While the cutover is inactive this returns `legacy-compat` and the legacy
   `<artifact-root>/designs/` remains the standalone legacy layout; once active it
   issues `campaign_id`/`cycle_id`/`producer_id` and the cycle directory
   `campaigns/<campaign-locator>/<cycle-locator>/artifacts/` before any artifact exists.
2. **write records inside the open cycle.** Design records and cycle copies go under
   `<cycle_dir>/artifacts/designs/...` (`AGENT_ARTIFACT_OUTPUT_DIR`), using
   cycle-local `designs/01_refs`, `02_tokens`, `03_components`, `04_review`,
   and `05_handoff` paths. A handoff or quick owner with `render-output` also
   writes a requested or customary project location when it is not tracked
   source, records `path` and cycle copy `from` in `target.json`, and keeps the
   copy in the cycle. A tracked target stays untouched and is recorded with
   `applied: false`; approved code work replaces it. For a request to replace
   tracked files, seal each as `--replace <path>`; the completion receipt gives
   an informational apply command for those paths only. See `core/CORE.md` §3.
   The producer cycle is already the outer namespace.
   `artifact_producer.py` owns cycle output paths and shared revisions.
3. **stage workers join, never fork.** `team` stage workers receive
   `AGENT_ARTIFACT_CAMPAIGN_ID`/`CYCLE_ID`/`PRODUCER_ID`/`CYCLE_DIR`/`OUTPUT_DIR`
   from the owner (dispatch env pass-through) and call `begin --node <id>`
   on the same route, which resumes the owner's open cycle.
4. **runtime-owned closure.** A new registered owner returns its final report;
   the shared completion controller owns workflow/route closure and exact-cycle
   sealing after PASS and process cleanup. Interrupted closure retains the
   result and transaction, retries without a model turn, and carries a recovery
   notice. `roles/worker-types/owner.md` defines this shared contract. Explicit
   close/finalize commands remain for inline work and legacy recovery.
5. **shared admission.** The cycle's design records and copies are never admitted to `shared/` (only `spec`, `analysis`, and explicitly promoted `research` are shared kinds).

## Role Requirements

Use portable role names from `roles/README.md` and `core/CONVENTIONS.md`. Concrete model names, subagent frontmatter, and runtime-specific tool lists belong in adapter files.

Pipeline intensity follows `core/CONVENTIONS.md §1`: `direct` has no plan stage or durable plan artifact; `quick` is a `solo` route: one registered-headless dispatch-depth-1 owner with its inline micro-plan plus plan-check-lite; a `team` route (`standard+`) uses the capability's durable work-cycle plan when applicable, and `solo` takes `standard` and above only where the kind declares a one-shot review. This recipe has no separate `plan-check` node (only `autopilot-code` declares one): `quick` checks its micro-plan inline (plan-check-lite), and a `team` route reviews through the recipe's own review stages — `visual-verify` and `critic-review` — rather than after every stage. Verification rigor for those reviews and final verify is derived from intensity; it does not name a model or introduce a separate stage graph. `capabilities/topologies.json` (recipe plus `part_catalog`) is the one stage list; `capability-route.py stages --capability autopilot-design` prints it.

## Guard Requirements

Adapters must preserve the portable invariants relevant to this capability:

- resolve artifact root through `utilities/artifact-root.sh` or equivalent logic;
- use DB memory paths, not runtime-native memory files.

## Adapter Realization

| Adapter | Realization |
|---|---|
| Claude Code | `adapters/claude/skills/autopilot-design/SKILL.md` and `skills/autopilot-design/SKILL.md` are byte-identical (enforced by `check-adaptation-boundary.sh`'s `diff -qr`); the only difference is the runtime discovery path — Claude Code discovers `adapters/claude/skills/autopilot-design/SKILL.md`, while `skills/autopilot-design/SKILL.md` remains a generated compatibility projection sourced from `capabilities/` and kept for parity/drift checks. |
| Codex | Read this spec and run `adapters/codex/bin/preflight.sh capability-info autopilot-design`. Use `adapters/codex/skills/autopilot-design/SKILL.md` as the native Codex Skill projection; do not consume `skills/autopilot-design/SKILL.md` or Claude command files as native Codex configuration. |
| OpenCode | Read this spec and run `adapters/opencode/bin/preflight.sh capability-info autopilot-design`. Use `adapters/opencode/skills/autopilot-design/SKILL.md` and `adapters/opencode/commands/autopilot-design.md` as native OpenCode projections; do not consume `skills/autopilot-design/SKILL.md` or Claude command files as native OpenCode configuration. |

## Compatibility Reference

`skills/autopilot-design/SKILL.md` and `adapters/claude/skills/autopilot-design/SKILL.md` are byte-identical (enforced by `check-adaptation-boundary.sh`'s `diff -qr`); the only difference is the runtime discovery path — Claude Code discovers `adapters/claude/skills/autopilot-design/SKILL.md`, while `skills/autopilot-design/SKILL.md` remains a generated compatibility projection sourced from `capabilities/` and kept for parity/drift checks.
