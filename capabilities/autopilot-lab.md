# Capability: autopilot-lab

This is the portable capability contract for `autopilot-lab`. It defines runtime-neutral meaning and adapter obligations. It is not a Claude Skill file.

Write raw experiment data under `$AGENT_RAW_DATA_DIR`, outside artifacts (it is the
runtime dir when no data folder is set, so paths stay unchanged): new training
checkpoints in `experiments/<slug>/runs/<run>/ckpt/`; per-sample outputs, raw results
and array or audio dumps in `campaigns/<campaign>/<cycle>/<path below artifacts>`.
Keep `run.json.ckpt_path` as the compatible pointer; once a checkpoint exists,
record optional `ckpt_sha256` and `ckpt_byte_size` and verify the digest at
handoff and parent evaluation. While training is running, the expected path is
valid without a hash or size. Keep configs, logs, reports, tables, figures and
summary numbers in artifacts; `run.json` records the raw paths. The dispatch prompt gives
both folders as whole paths: copy them. Without a raw data root they are below the
runtime dir and the close lists no raw files, so `run.json` is their only record.
A runner takes its output folder as an argument, never a fixed path in its config;
give the start that folder too, as `--output-dir`, so its curves are found.
Never mix in one file results that can become invalid separately.

## Contract
<!-- GENERATED: harness-manifest.json -->

| Field | Value |
|---|---|
| Identifier | `autopilot-lab` |
| Group | `entry` |
| Supported modes | `setup, eval` |
| Portable meaning | Set up experiments, evaluate, and report results, including fixed results. |
| Argument shape | `<task description> [--mode setup\|eval\|auto] [--parent <slug>] [--ref <similar-model-path>] [--intensity direct\|quick\|standard\|strong\|thorough\|adversarial] [--report] [--from spec\|scaffold\|run\|eval\|summary]` |
| Execution topology | `staged+resource`; registry `capabilities/topologies.json` |
| Entry load phase | `post-approval`; owner contract `capabilities/autopilot-lab.md` |

## Invocation Semantics

Rapid experiment prototype entrypoint. `setup` prepares an experiment from spec
through scaffold, smoke, and the full run when the execution environment and
`full-run` part are included in the approval obtained at route start. Otherwise,
report the run command and leave the part out for a later compose. `eval` owns
experiment evaluation, synthetic failure reproduction, model comparison, and the resulting analysis and report,
including interpretation of already fixed metrics without new measurements.
Prose and HTML reports remain lab outputs; audio/media uses playback HTML.
Reuse sufficient existing results and select only the needed stages. Extension
cases use `--parent <slug>` rather than new modes: fine-tuning creates a setup
config branch, and reevaluation uses eval. Enforce per-experiment folders, a
STORY narrative, and an append-only `_RUNLOG` timeline with pending/completed
state and parent links to prevent overwrites and ad hoc loss. Automatically read
`experiment_conventions.md` and `similar_models.md` from analyze-project, giving
the user's existing layer, prefix, and config patterns priority. Graduate
refinement or library work to autopilot-code.

Within `eval`, the named **Existing-result analysis** default composes
`metrics → diagnose → report`. At strong or higher, include `independent-verify`
with its declared two-way group and automatic owner close. For one requested
new measurement, add `eval-run` with its existing inputs and write scope. The
mode-specific examples below cover both compositions.

Adapters may expose this capability through native commands, skill files, prompt instructions, or explicit wrappers. The adapter must report unsupported runtime mechanics instead of silently treating another runtime's native file format as portable.

## Artifact Ownership

Artifact root: `core/CONVENTIONS.md §5.1`; output placement: `§5`.

## Artifact Producer Lifecycle

The deliverable is the published report bundle, or the run outputs if no report
exists; configurations, smoke runs and raw material remain work material. See
`core/CORE.md` §3.

W7C write-cutover contract (`utilities/artifact_producer.py`, registry table
`producer_lifecycle` in `capabilities/topologies.json`). The same lifecycle
binds `direct`, `quick`, and `standard+`; only the acting owner differs.

1. The launcher prepares the route's cycle and carries its exact context.
2. **write only inside the open cycle.** Every durable artifact uses the
   selected node's declared outputs under `AGENT_ARTIFACT_OUTPUT_DIR`.
   `artifact_producer.py` owns cycle output paths and shared revisions.
3. The runtime carries the same producer context through stage dispatch.
4. **runtime-owned closure.** A new registered owner returns its final report;
   the shared completion controller owns workflow/route closure and exact-cycle
   sealing after PASS and process cleanup. Interrupted closure retains the
   result and transaction, retries without a model turn, and carries a recovery
   notice. `roles/worker-types/owner.md` defines this shared contract. Explicit
   close/finalize commands remain for inline work and legacy recovery.
5. **shared admission.** This capability's output is cycle-local; it is never admitted to `shared/` (only `spec`, `analysis`, and explicitly promoted `research` are shared kinds).

## Role Requirements

Use portable role names from `roles/README.md` and `core/CONVENTIONS.md`. Concrete model names, subagent frontmatter, and runtime-specific tool lists belong in adapter files.

Pipeline intensity follows `core/CONVENTIONS.md §1`: `direct` has no plan stage or durable plan artifact; `quick` is a `solo` route: one registered-headless dispatch-depth-1 owner with its inline micro-plan plus plan-check-lite; a `team` route (`standard+`) uses the capability's durable work-cycle plan when applicable, and `solo` takes `standard` and above only where the kind declares a one-shot review. This recipe has no separate `plan-check` node (only `autopilot-code` declares one): `quick` checks its micro-plan inline (plan-check-lite), and a `team` route reviews through the recipe's own review stages — `smoke` and `run-verify` (setup) and `independent-verify` (eval), plus the optional `diagnose` part — rather than after every stage. Verification rigor for those reviews and final verify is derived from intensity; it does not name a model or introduce a separate stage graph. `capabilities/topologies.json` (recipe plus `part_catalog`) is the one stage list; `capability-route.py stages --capability autopilot-lab` prints it.

## Guard Requirements

Adapters must preserve the portable invariants relevant to this capability:

- resolve artifact root through `utilities/artifact-root.sh` or equivalent logic;
- use DB memory paths, not runtime-native memory files.

An owner route that contains a registered stage whose part catalog row declares
the `compute-hosts` execution need prepares the existing execution access
request with the initialized inventory's exact `run_root`. The declaration is
on the origin stage's row in the `part_catalog` of
`capabilities/topologies.json`; native and borrowed sealed nodes resolve it by
stage identity. It is not copied into each sealed node. This covers the
lab stages that execute or verify compute work, including when code borrows one.
Frame sessions and routes without such a stage do not receive this default.
External data roots come from the approved
task: a folder the start card's `범위:` field names is the owner's write root, and
other folders the task names are read roots. An explicit `execution_access_v1`
file through `AGENT_DISPATCH_EXECUTION_ACCESS_FILE` or the existing dispatch
`--execution-access-file` option still works and wins. The request is validated and
delivered through the existing owner/child path; children cannot exceed the
parent's effective access, and user permissions are never widened.
[Lab execution access](../docs/lab-execution-access.md) documents the request
shape, the derivation and current runtime limits.

## Mode-Specific Semantics

| Mode | Required coverage |
|---|---|
| `setup` | Experiment spec, scaffold, run commands, pending `_RUNLOG` row, birth `run.json`, post-run verification, and a recorded handoff naming the successor workflow. |
| `eval` | Eval spec, evaluation execution or guidance, metrics and per-array analysis, figures/media, report, `_RUNLOG` completion, lineage finalization. |

**Interpret a result before the next run.** Whoever receives an experiment
result (owner or supervising session) relates it to the person's primary
comparison, splits it by condition so offsetting gains and losses show, opens the
worst cases in the existing outputs (facts apart from hypotheses), and proposes
the smallest check of the leading cause (`references/eval-procedure.md` E3-1,
`qa/ml-debug` Result diagnosis). Another tuning or training run is not the
default next step. Completion, ETA, or a total score alone is not an
interpretation, a diagnostic oracle is not an improvement, and a repeated
completion notice is not a new result.

### Existing-result analysis (eval default composition)

For a request that analyzes existing results without a new measurement, default
to the named **Existing-result analysis** composition: `metrics → diagnose → report`.
At `strong` or higher, include `independent-verify`; its declared two-way group
feeds the automatic owner close, which reconciles both verdicts in one summary.
This uses the existing `eval` recipe and `--graph`, with the same `setup`/`eval`
modes. A frame uses this default when assembling that work; an already decided
route can use this team example:

```sh
hearting run capability-route compose --prompt-file <task> \
  --shape team --capability autopilot-lab --capability-mode eval \
  --intensity strong --graph metrics,diagnose,report,independent-verify --explain
```

Reuse the existing raw results (the paths `run.json` records, or an older cycle's `raw-results/**`) and `run.json`; omit already completed
aggregation when its metrics are sufficient. At standard or lower, the default
graph is `metrics,diagnose,report`. Selected inputs, report provenance and
completion contracts still apply.

For **analysis plus one small measurement**, add the existing `eval-run` before
metrics. With the required checkpoint, eval spec, smoke attestation and config
provenance already available, use the same command with
`--graph eval-run,metrics,diagnose,report,independent-verify`. If the measurement
needs a new contract or smoke attestation, use
`--graph eval-spec,eval-smoke,eval-run,metrics,diagnose,report,independent-verify`.
Both strong graphs retain the two-way verification and automatic owner close.

Bound a single CPU inference by its sample, checkpoint, count and output paths
in the eval spec and approved task. Run it through `eval-run`, whose write scope
already covers `run.json` and `logs/**` (raw results go to the cycle's folder under
`raw_data_dir`); it retains the registry
resource class, hash-bound smoke/config requirements and supervised continuation.
The `metrics` stage, including `metrics:qa/ml-debug`, writes only `metrics.jsonl`
and `summary-stats.json`. It cannot create the new raw results.

### Setup does not end at the training process

The existing start choice may select `report`, which ends successfully after
scaffold, smoke, and the existing hash-bound attestation; it omits full-run and
all later work. `complete` retains the supervised resource run, verification,
and recorded handoff. Smoke attestation, config provenance, and supervision
remain required.

The `setup` stage graph is `scaffold → smoke → full-run → run-verify → handoff`.
`full-run` is a detached resource run, so it declares the `supervised`
continuation and can never be the workflow terminal. A successful resource exit
is delivered to the same owner as execution evidence; polling does not complete
the logical `full-run` stage or claim `run-verify`, even when `run.json` and
other declared outputs already exist. The owner may continue with another
approved resource in `full-run`. After the owner finishes the approved scope,
its existing `start` of `run-verify` passes through the shared admission gate,
which rechecks the live owner, exact resource result, pending corrections, and
declared outputs before completing the stage and claiming `run-verify` once.
A run handed to a new owner, before or after `full-run` was settled, is
reviewed on the `smoke` its launch already passed: once it has ended
successfully, inputs changed since then do not call for a new `smoke`. They are
facts for the reviewer, whose assignment names each
changed input, its digest at the start and now, and a start-time copy when one
exists. A changed or missing start-bound record is refused by name, and a
`smoke` finished after the handover, whatever its verdict, is still compared
with the run.
The new owner's `handoff` closes on the same record. A `smoke` that owner never
ran is not missing once `full-run` is settled and an independent `run-verify`
passed that run in this route, provided the `smoke` the run was started after
had been completed. No `smoke` completion is written for it: the completion
summary says in one line that the record passed at the start stood in. Until
then the handoff's refusal names what is still missing.
There is no separate close command or proof input. Only `handoff` is terminal.
`handoff`'s gate is satisfied by *recording the successor* — a
registered evaluation route or attempt, or an explicit human gate — so a run that
finishes with "evaluate it later" written in prose is not complete. The
`full-run` carries `start_approval: full-run`; the route card obtains approval
for this part before the route starts. Leave `full-run` out when the approval
or executable environment is absent, and compose it separately after approval.
The resource runner continues to enforce route verification, hash-bound smoke
attestation, config provenance, the governor, and its `supervised` continuation.
The owner's Route steps, the receipt after `smoke`, `complete --check`, the
stage-start refusal and `workflow-supervisor status` print `full-run`'s exact
`resource-runner.py start` only when this route's own cycle is bound, its
declared smoke attestation passes the runner's `verify` and records its
execution environment, no `<slug>/_internal/configs` is one level below the
cycle's `experiments` or the `experiments` where `config-seal` writes for this
route (S3-2b), and the run registry holds no run
of this route node (matched as the runner matches it) or only runs that ended
failed: then it prints the next `__a<N>` attempt. Otherwise one line names
what is missing: the attestation path or a new smoke, a smoke bound to a sealed
manifest that may exist and then its run id and `--config-manifest`, or the
existing run's id, state and registry. A GPU-free `host-run` needs no attestation or
sealed config, so its start is printed once the cycle is bound.

On a GPU holding only waiting reservations, a sole measurement starts at once:
compose it as its own eval route
(`--graph eval-spec,eval-smoke,eval-run,metrics,diagnose,report,independent-verify`)
and start its `eval-run` node without `--share`. The GPU lease is exclusive by
default (a busy GPU is refused), and a waiting reservation holds no lease, so
the measurement runs alone; on a refusal, read the free GPUs it names and
retry. An existing-run line on the `full-run` node names that run; it is not
a path for the measurement, and the measurement never stands in for it.

For a failed resource run, use `<manifest_run_id>__a<N>` (N starts at 1) on the same route; reusing the previous run ID with a new owner conflicts with its existing watch binding (`resource-watch-binding-conflict`). When a completed `compute-hosts` run is offered instead, pass its id once to the existing `resource-runner start --compute-run <run-id>` surface. The runtime accepts only same-route (or its verified owner-pin-handoff successor) and sealed-contract evidence, a zero exit, declared outputs, and a fresh remote quiescence observation. The handoff creates the next `__aN` resource row and preserves the failed row; it does not start a payload or replace independent `run-verify` judgment. A run id alone is not evidence. A run this route's own owner launched directly with `compute-hosts run` (route provenance only, no resource row) is adopted by the same command as `<node>__aN` when it is this route's finished (exit 0, no process) run that no other row holds; command, inputs and outputs are recorded as matched or unverified, not required.
For a retryable nonzero exit, the existing declared verifier may start from the
same run's saved outputs after the ordinary owner gate rechecks the failed row,
sentinel, quiescence, run/config receipt and exact output bytes. This is
saved-only input admission: the resource remains failed and no success marker
is minted before the verifier finishes. The existing independent-PASS
settlement records downstream consumption afterward.
`compute-hosts run` resolves the selected devices to host GPU indices and sets `CUDA_VISIBLE_DEVICES` to those indices (for example `0`), so owner scaffolds must not require that value to be a GPU UUID. Explicit `CUDA_VISIBLE_DEVICES=` or `CUDA_VISIBLE_DEVICES=-1` selects CPU-only execution without GPU admission.

A graph ending at training without a completion callback cannot advance evaluation after the session ends. See
`core/WORKFLOW.md §0.6` and `core/OPERATIONS.md §5.12`.

For `eval`, `eval-run` is likewise a supervised detached run whose termination
advances `metrics`, and `sync` is the terminal node.

No stage of the `eval` graph writes the evaluation runner, its input list or the
config snapshot, and the `eval-smoke` worker only runs and checks: the owner has
them ready, with any record `eval-spec.md` asks of it, before that stage starts.
When another run is still making a file the smoke stage needs (a checkpoint and
its `.sha256`), no smoke worker starts yet. The owner runs the `await-files` line
its Route steps print right before that stage, once, and ends the turn. An owner
that makes the whole evaluation alone (`one-shot`) is told the same line. The
owner's own supervisor reads the files and wakes the same owner when all are
out (present, not empty, unchanged between two looks), when the run named by
`--producer` ends without them, or at the limit. The wait holds no GPU, needs no
attestation or sealed config, and completes no stage: the smoke, config and GPU
rules follow as before.

Release activation attaches checks to existing runs without restarting them;
`hearting run resource-observers` repeats this operation. That observer renews its claim
on a run every 20 seconds, ahead of a supervisor's minute, so the installed release judges
and notifies even for a route sealed on an older one; judging and metric reads stay together
once a minute, for a run with source bindings too, a changed status is judged and read at once,
and a run's last look is judged in full. If one turn plus its 20-second sleep passes
a minute, the older release may read once and the next turn takes the run back. An
unconfirmed notice returns no sooner than a minute later, except for a new event or a final
look. A run that declares source bindings may still be judged by that older release. For scoring alongside
a live resource, `resource-runner observe` takes the usual start arguments and
its own run id/log. It inherits the resource's route/node and recipients, records
its own exit, and leaves the stage predecessor unchanged.
Workload progress is optional. The resource runner supplies
`AGENT_RESOURCE_PROGRESS_FILE`, `AGENT_RESOURCE_RUN_ID`, and `AGENT_RESOURCE_NODE`;
`resource_progress.write_progress(done, "item", total=n)` atomically publishes an
optional counter. Detached training, CPU scoring, and inference get default checks
from fixed `logs/epochs.jsonl`, root `valid/train-epoch-NNNN.json` plus
`progress.json`, and `tensorboard/` event files. The first checkpoint is the
earlier of 10% of planned time or two hours, then 25/50/75% or a 12-hour interval;
without a plan it is two hours, then every 12 hours. Known metrics, rules, baselines,
and time budgets are optional. Missing sources or ETA stay explicit and do not
interrupt a run or change exit, sentinel, verification, or approval state. Notices
carry the run id and stable public run-record path when available.

Call an experiment condition by the name in the project catalog
(`python3 utilities/experiment_catalog.py status` or `show`), not by a run id, a config name,
or a private label. A condition the catalog does not list is registered first
(`experiment_catalog.py register`); a missing goal or baseline there is a warning and does not
stop the run. Write why each condition is tried when you register it (`--why`, stored as `problem`),
and when its scoring ends record the value with `experiment_catalog.py result`, not in the change
text: a scoring run is a result of the condition that made its checkpoint, not a new condition.
Run ids stay as references next to the name. Report results with the table
`hearting run experiment_catalog leaderboard` prints, pasted as printed (in a stage report
too, so the parent pastes it instead of drawing another); it shows what each condition changed,
why, and the values measured the same way.

Admission is another optional observation axis, independent of metric progress.
The shared observer can use bounded records tied to exact run provenance when
the output root is absent; evidence must also match an exact row when it is
row-specific, and ambiguous evidence remains unknown. Public records and notices
can summarize valid, denied and unknown admission samples, their observed sample
ratio, freshness, and bounded reasons. A sample ratio is not a duration or a
compute-time ratio; without explicit measured wait boundaries, wait duration
stays unknown. Admission does not imply resumed work or supply a progress counter.

Stagnation is based on strict increases in the same comparable counter or metric
stream. Repeated fresh samples at the same value refresh observation age but do
not reset the last-increase clock. The existing two-hour advisory can describe
time since the last increase, or time since the first comparable observation
when no increase has been observed. It stretches to 1.5x the longest stretch the
same comparison already went without an increase before one came, or, before any,
to 1.5x the longer of the plan's time per unit (planned time / total) and the run's
own time per value recorded when it was first seen, and is never shorter than
two hours. A run first observed partway through a step learns that partial stretch
as its step, which then replaces the plan; an increase another reader of the record wrote
teaches it the same way. The ETA is the units left times the run's own time per unit between its
last two increases (at any look, not only when one was just seen; unknown before two increases). No progress
signal means stagnation and ETA are unknown. A new run, row, or source generation starts a new comparison. Do not
subtract admission samples or spans from elapsed time, or infer a rate or ETA
from them. Existing lifecycle, optional-failure, recipient, and delivery-receipt
semantics remain authoritative.

The normal observer may additionally receive bounded optional `source_bindings`
metadata for an independently written raw counter. A binding names its exact
target run and row separately from the writer identity, source path, timestamp
and counter JSON pointers, comparison eligibility, and bounded proof files with
exact assertions. The common reader revalidates the proof on later polls and
reattachment, and resumes legacy cursors without a manual recovery step. Partial
listing/time slices continue on later polls; unrelated sibling changes leave a
still-valid target binding intact. Public observation preserves the raw
name, value, scope, source, writer, target, timestamp, and freshness. A
non-comparable shared-results counter never supplies canonical progress, unit,
total, rate, ETA, stagnation, or completion. Invalid or stale proof makes that
source unknown while the existing lifecycle and outbox authority remains in
force.

For matrix plans, the default is to queue each completed row's decision-metric
evaluation on the existing approved queue while the next row trains, then update
the leaderboard artifact (`python3 utilities/experiment_catalog.py leaderboard`); successive halving is a default option for many rows.
Known metric/proxy/rules/time budget/baselines remain optional. A long CPU scoring
or inference stage may publish `write_progress(done, "item", total=n)`; new
per-epoch JSON output folders belong beneath a directory with `CACHEDIR.TAG`, while
running output folders stay in place.

The same separation applies to GPU monitoring. Generated execution bridges
read the payload's terminal evidence before sampling again and retain partial
samples plus a warning when a probe fails. `compute-hosts probe --json` returns
availability in the snapshot; a zero command exit does not prove GPU identity
or headroom. Optional monitoring never raises the payload's exit code, and
prelaunch identity/headroom requirements remain explicit checks. A required
during-run sample belongs to the existing `run-verify`/evaluation verification
check: missing evidence can fail that check without changing resource success.

### Parts (SD-165)

For an already verified run's same-code/config resume, epoch extension or repeat,
select `--capability autopilot-lab --shape direct|solo --graph resume-run,run-verify`. This starts no frame,
scaffold, smoke, pre-run owner or new approval. Use the route's `resource-runner
start` instruction once with the approved command; the runtime connects its
sentinel and supervisor to the independent verification after exit. The small
graph realizes only that verifier as a depth-1 one-shot and preserves the
requested shape separately. It does not authorize new code/data/model work.
`full-run` retains its smoke requirements; `resume-run` records the explicitly
approved verified-run scope and preserves any supplied config provenance.
Parent completion uses the existing registered delivery surface, with queued,
received and unsupported results kept distinct. A bare process exit is not
verification or workflow completion.

Every stage above is a part `autopilot-lab:<stage>`; `capabilities/topologies.json`
(recipes plus `part_catalog`) is the one stage list and
`capability-route.py stages --capability autopilot-lab` prints it. The presets
stay as they are; the following appear only in an explicit `--graph`:

| Part | Kind / unit | What it adds |
|---|---|---|
| `autopilot-lab:eval-spec` | pipeline-stage, `plan/plan-author` | Writes the evaluation contract `eval-spec.md` (data, checkpoint, metrics, comparison baseline) inside the eval route. |
| `autopilot-lab:eval-smoke` | review-worker, `qa/ml-debug` | Small evaluation pass that writes `reviews/smoke-attestation.json` with `tools/smoke-attestation.py`, hash-bound to checkpoint, eval-spec and the config snapshot; the route links it to `eval-run`'s `smoke-attestation` input as `part_io`. |
| `autopilot-lab:diagnose` | review-worker, `qa/ml-debug` | After `metrics`: `reviews/diagnosis.md` with hypotheses, reproduction conditions, verdict and a falsifying experiment. Optional external inputs (field samples, reproduction conditions) are named in the assignment. Shareable. |
| `metrics:qa/ml-debug` | unit choice | Runs `metrics` with the diagnosing unit instead of `material/data-script`. |

The analysis and new-measurement examples above use these existing parts. When
`eval-spec` or `eval-smoke` is left out of a partial graph, `eval-run`'s
`eval-spec` and `smoke-attestation` inputs are filled from the prior cycle under
the catalog's name mapping (`eval-spec.md`, `reviews/smoke-attestation.json`);
nothing found leaves the route as before.

`autopilot-lab:smoke` and `autopilot-lab:full-run` are shareable to
`autopilot-code` and `autopilot-lab` routes, so a code route can run training
or a benchmark without leaving its cycle. The resource runner's conditions are
unchanged: a verified route, a hash-bound smoke attestation, config-manifest
provenance, the governor, and the `supervised` continuation. The detached
resource's exit is not stage completion; the owner's ordinary successor start
completes the resource stage after its evidence is rechecked. The same rule
applies when code borrows `full-run`. `full-run` carries
the declared mark `start_approval: full-run`; it is data for the route card and
the frame catalog, not a gate.

`autopilot-lab:host-run` is the GPU-free counterpart: a shareable optional part
(`setup` and `eval` graphs, also `autopilot-code`) for a long measurement, benchmark,
browser test or memory-capped command. It is the same detached `supervised`
resource-runner (`_kernel/resource`, `resource-exit`) but declares
`execution_needs: host-process`, so it takes no GPU lease, no compute-hosts scope, no
smoke or config attestation and no `start_approval`. Name it in the graph after the
preparing stage and before the model verify/report successor, for example
`--graph plan,plan-check,execute,autopilot-lab:host-run,impl-review,test,report`; the
successor, never the resource exit, completes the stage. Its payload command owns the
memory cap (`systemd-run --user --scope -p MemoryMax=… -p MemorySwapMax=0 …`). On a
Codex owner only that node's controller-built payload runs as a host process without
OS file or network enforcement; the owner and model children stay `workspace-write`
(see `docs/lab-execution-access.md`). It differs from `smoke`, `full-run` and
`eval-run`, which keep the hash-bound attestation and provenance requirements.

### Eval execution topology (`team`)

The full recipe's separable stages of a `team` eval are: (1) context and experiment
contract, (2) evaluation harness preparation, (3) checkpoint evaluation run,
(4) metrics and per-array analysis, (5) figures, audio, and playback HTML,
(6) canonical report-bundle assembly, (7) independent verification, (8)
atomic publication to the installed report-bundle root, and (9) spec sync
when applicable followed by the optional identity-only artifact-sink extension. Group stages into workers by file ownership and dependency rather than
opening one session per stage:

| Worker | Owns (write) | Typical stages |
|---|---|---|
| eval worker | eval harness, raw metrics (`metrics.jsonl`, `run.json`), `_RUNLOG` row | 2–4 |
| media worker | `figures/`, audio segments, playback `report/*.html` | 5 |
| report worker | staged `report/{index.html,REPORT.md,report_manifest.json,logs/,media/}`, `STORY.md`, `summary.md` | 6 |
| verification worker | read-only checks; verdict artifact only | 7 |
| publication stage | `report-bundle publish` with explicit project/experiment/version, then destination verification; writes only the installed bundle root and `bundle-publication.json` | 8 |
| closing stage | `autopilot-spec` update when applicable (a research-mode blueprint advances as a roadmap: close the step with its verdict and evidence, re-plan the tail), then offer only `bundle_id`, version, and `report/index.html` to the optional app-neutral sink; unavailable records `skipped/extension-unavailable` | 9 |

This is a stage catalog, not a requirement to repeat completed computation.
Browser verification writes its screenshots, logs and verdict in its review
folder, using a process-owned temporary Chromium profile outside cycle
`artifacts/`. Existing `reviews/**/browser/profile/` and `profile-*/` runtime
directories are left in place and excluded by the producer on close and refresh.
For reporting or media work on fixed results, use `WORKFLOW §0.2.1` to select
the needed subgraph (for example `report,independent-verify,publish,sync` for a publishable
report from existing inputs). Reuse metrics, checkpoints, and media; omit
training, inference, and metric computation when the request does not need
them. Keep the selected stages' intensity, verification, provenance, and
completion contracts. The existing `report` stage uses `editorial/report`;
its prose does not require a draft primary or a new cycle. Do not fabricate
run state or rewrite a completed run merely to report its results.

The main session or its dispatch-depth-1 conductor applies the `WORKFLOW §0.3`
pre-execution gate before the checkpoint evaluation run, dispatches workers
under `OPERATIONS §5.10`, and stays in the flow: liveness watching and harvest
are part of the same work, not a fire-and-forget dispatch. Reevaluation always
uses `--parent <slug>` lineage and the append-only `_RUNLOG`. Running a
separable stage inline requires the recorded reason in the experiment
`_RUNLOG` or `_internal/`.

## Config Lifecycle and Provenance

Keep adopted, rejected, and historical reproduction settings distinct, and preserve a stable snapshot or hash for reproducibility.

### Lifecycle roots

Unless a repository declares another layout, `configs/` contains adopted public
defaults, `configs_exp/<experiment-slug>/` contains active or unadopted
experiments, and `configs_legacy/` is reserved for historical
model-shape/checkpoint reproduction. New setup configs go under
`configs_exp/<slug>/`.

A repository declares a genuinely different physical layout with a
`.lab-config-layout.json` root declaration (`{"schema_version": 1, "layout":
"<name>", "roots": {"default": "<dir>", "exp": "<dir>", "legacy": "<dir>"}}`);
`tools/lab-config-provenance.py resolve` then resolves bare, `config:`, `exp:`,
and `legacy:` references against those declared physical roots, not the fixed
defaults. Root directories may nest (e.g. an `exp` root inside the `default`
root); attribution uses longest-match on the resolved path. An explicitly
prefixed `config:`/`exp:`/`legacy:` reference must canonicalize into its own
namespace — a nested-root crossover (e.g. a `config:` reference that
longest-match-attributes into a nested `exp` root) is rejected; an explicit
physical path may still reach any nested root. A plain-text
`.lab-config-layout` file or an `experiment_conventions.md` label declares only
the `config_layout` label, not physical roots — the tool's `resolve` output
always exposes the *actually used* `roots` alongside `layout_declaration`
(`json-roots`/`label-only`/`conventions-label`/`none`), so a label-only
declaration that never remapped the physical roots is visible to any caller,
not silently assumed.

### Resolution

Bare names, `config:<name>`, `exp:<slug>/<name>`, `legacy:<name>`, and explicit
physical paths all resolve to a normalized `config_ref` (e.g. `config:a.yaml`)
independent of which input form was used. There is no implicit root fallback
and traversal or symlink escape is rejected, including within a declared
custom layout. An unstructured repository is not rewritten: use an explicit
path, require an exact snapshot, and record `legacy/unstructured`.
Case-insensitive filesystems are an explicit non-goal (Linux-only harness).

### Sealing before a full run

Before a full run, seal the resolved path, normalized `config_ref`, a required
`--slug` and derived collision-safe run ID, config SHA256, execution-worktree
HEAD, and source git state (`source_git_state`; `source_dirty` is
`source_git_state != "clean"`). Routed `seal` resolves its repository, artifact
root, and config-support subtree from the validated dispatch context; standalone
use retains explicit repository and artifact-root arguments. Config snapshots
and manifests keep the `experiments/<slug>/_internal/configs/` suffix beneath
that selected subtree.
The manifest fields are named by `capabilities/lab-config-manifest.schema.json`
(`schema_version` 2; v1 manifests are rejected without migration) and enforced
by `tools/lab-config-provenance.py`. Same-input retries are idempotent; a
hash-named snapshot with mismatched content fails closed.

### Smoke binding

A current, verified smoke PASS is reused without launching another reviewer or
spending another verdict round. If a deterministic recheck is needed after the
reviewer budget is spent, replay the recorded smoke command on the current
inputs through the existing verification runner; keep owner-run independence
degraded and require fresh passing evidence before proceeding.

The hash-bound smoke attestation binds *both* the config snapshot and its
source: `config_sha256`/`config_source_sha256`/`config_source_path` are
top-level fields, and `verify()` requires an input row whose path matches
`config_source_path` and whose digest matches `config_source_sha256` — a
snapshot-only match cannot satisfy this, since source and snapshot bytes are
identical by construction. `verify()` requires `attestation_hash`; config
provenance may be absent as a whole but not partially — if any of the three
config fields is present, all three must be. The snapshot row itself is
proven by a distinct input row carrying the config hash, unless the source's
own real bytes already are the claimed snapshot bytes
(`config_source_sha256 == config_sha256`); genuine binding to the snapshot's
*path* still only happens at `resource-runner start`, which cross-checks the
attestation against the sealed manifest. Any post-smoke config mutation
invalidates it. `_RUNLOG` and existing provenance manifests are append-only.

Smoke and resource launch also bind the same normalized execution choices:
cwd, interpreter, the selected local environment, and any compute-host and
explicit remote environment selectors. Local payloads inherit the selected
values captured by smoke, and an explicit assignment is still compared. The
launcher checks before reservation and before a queued controller releases the
payload. Changed or unbound smoke input cannot authorize a launch. Legacy
attestations remain inspectable, but cannot authorize a new payload; secrets and
the full ambient environment are not copied into the attestation.

**Limits (by design):** attestation requires the source file to exist *at
attest time* — a manifest whose source was later deleted stays
`verify`-valid and snapshot-reproducible, but cannot back a *new* attestation.
A sealed manifest is not portable on its own: `verify` re-proves the sealed
identity, not just field shapes — it requires the full
`experiments/<slug>/_internal/configs` directory chain (not just the
hash-named snapshot beside it), the exact `<run_id>.manifest.json` filename,
and that the slug recovered from that chain, together with `config_ref` and
`source_sha256`, recomputes the same `run_id`. The manifest and its snapshot
directory must therefore move together *and* keep their `experiments/<slug>`
parents intact. Historical top-level manifests and routed support-subtree
manifests retain this suffix and remain verifiable.

### Execution and evaluation lineage

`config_ref`, `config_sha256`, `source_commit`, `source_dirty`,
`source_git_state`, `run_id`, and `config_layout` are exposed in run metadata
and registered resource-run rows. Run IDs include the experiment slug.
Evaluation uses the runtime snapshot or manifest and never infers current
config from checkpoint directory names; historical compatibility requires an
explicit migration map or provenance manifest. Config lineage is visible
through the resource-run registry JSON and `resource-runner status`/`tail`,
plus lab-owned `run.json`/`_RUNLOG`. Fleet consumes the harness-owned
resource-run global index as a first-class source and renders each exact
`resource-runner` row as a separate `LAB resource` job with config/source
provenance. It recomputes liveness from `pid+starttime+command_hash`; ordinary
unregistered processes are never presented as training runs.

### In-flight compatibility, termination, and promotion

Existing processes are not restarted or altered: preserve their worktree,
command, config path, and run ID. New policy applies to new runs or explicit
restarts, with an `existing_run_exception` object in `run.json`; existing rows
are not rewritten. Recommend winning configs for handoff to the code/spec owner
without overwriting `configs/` without user approval. Keep unadopted configs in
their experiment root; move to legacy only for historical reproduction.
`package-data` has two modes: the default static-declaration check reports
whether the three config roots are named in `pyproject.toml`/`setup.py`/
`setup.cfg`/`MANIFEST.in` (a pre-build declaration, not proof of packaging);
`--archive <path>` verifies an actual built `.whl`/`.zip`/`.tar.gz`/`.tgz`/
`.tar` contains a file under each declared root (symlink and hardlink members
count), exposing the matched member path per root.

## Routing Boundary

Full-run entry is gated by a current hash-bound smoke attestation and detached
resource-run identity. Evaluation reports use one `report_manifest.json`. New
publishable bundles use schema v2 from
`capabilities/report-bundle-manifest.schema.json`, permitting prose-only
reports while requiring a closed file/hash/link inventory. Declared media
additionally requires WAV/MP3/OGG parity through actual bounded ffmpeg decode,
scriptless DOM-bound playback, and the 1:1 evidence set. Exact experiment and
evaluation logs needed for reproduction live under `report/logs/` as ordinary
v2 `files[]` members; log/report/media bytes and absolute bundle paths are never
uploaded to Turso. All active HTML fails closed and Cairn serves only verified
bundles under CSP `script-src 'none'; form-action 'none'`. Only `<a href>` is
remote navigation; every other resource link is inventory-local. Audio must
expose `0:a:0`; waveform/spectrogram must be PNG/JPEG/GIF/WebP with image magic
and an image stream; each sample kind occurs exactly once. Serialized manifests
are at most 1,048,576 bytes and each of `files`/`media` is capped at 10,000 rows.
Publication is sibling-stage,
same-descriptor hash verified, and atomic no-replace; consumers mount the root
read-only. Periodic validation records per-bundle health transitions only while
one bounded global heartbeat proves monitor liveness. Existing-note backfill is
limited to the authoritative 38-bundle census and ordered IDs-only dry-run
mappings; ambiguity, hierarchy/order drift, source hash drift, or canonical
project-root aliasing rejects the whole candidate without changing `l2_notes`.
Legacy
schema v1 remains validated by `tools/report-manifest-verify.py` for 48 kHz/full-band media, summary statistics, hashes,
1:1 audio/waveform/spectrogram/playback sets, and visual evidence. Its optional `bundle`
block declares each representation's `format`, `roles`, and file binding plus one shared
`title` and one `primary_representation_id`; for audio/media evaluations the playback HTML
is the primary `interactive` representation and `REPORT.md` is its `summary`/`navigation`
companion, not an interchangeable equivalent format. A manifest without `bundle` stays
readable and is classified `legacy/unspecified`. The legacy figure-semantic verifier
remains a compatibility checker, not a second report manifest.

`autopilot-lab` owns experiment evaluation and its result report, with or
without new empirical work. Under `WORKFLOW §0.2`, comparisons, interpretation,
limitations, listening examples, and conclusions stay lab/eval even when the
request names a report or HTML. New inference or synthetic failure reproduction
also belongs here; fixed-data font, size, layout, caption, or table-order edits
do not become empirical work merely because a figure is rendered again.
`autopilot-refine`/`autopilot-apply` own document correction, including putting
finalized metrics into an existing paper; `autopilot-draft` owns independent
paper, presentation, proposal, or other document goals. Internal evaluation
writing uses the existing lab report/editorial stage. `autopilot-spec` records
evaluation-policy or blueprint changes without executing them. Reusable
evaluation-driver or HTML-generator implementation/debugging belongs to
`autopilot-code`; small support scripts can stay in the lab implementation
stage without a separate code cycle. A
completed eval that published a report bundle evaluates the route-sealed optional
artifact-sink extension under `WORKFLOW §0.2`: after atomic bundle publication,
an available sink receives receipt v2 identity (`bundle_id`, `version`, and
`report/index.html`) without an absolute bundle path or upload, while unavailable
state records `skipped/extension-unavailable` and preserves lab completion.
The extension remains separate from lab execution and other secondary
ownership. None of these secondaries replaces the lab execution, and lab does
not absorb their artifact ownership.

## Adapter Realization

| Adapter | Realization |
|---|---|
| Claude Code | `adapters/claude/skills/autopilot-lab/SKILL.md` and `skills/autopilot-lab/SKILL.md` are byte-identical (enforced by `check-adaptation-boundary.sh`'s `diff -qr`); the only difference is the runtime discovery path — Claude Code discovers `adapters/claude/skills/autopilot-lab/SKILL.md`, while `skills/autopilot-lab/SKILL.md` remains a generated compatibility projection sourced from `capabilities/` and kept for parity/drift checks. |
| Codex | Read this spec and run `adapters/codex/bin/preflight.sh capability-info autopilot-lab`. Use `adapters/codex/skills/autopilot-lab/SKILL.md` as the native Codex Skill projection; do not consume `skills/autopilot-lab/SKILL.md` or Claude command files as native Codex configuration. |
| OpenCode | Read this spec and run `adapters/opencode/bin/preflight.sh capability-info autopilot-lab`. Use `adapters/opencode/skills/autopilot-lab/SKILL.md` and `adapters/opencode/commands/autopilot-lab.md` as native OpenCode projections; do not consume `skills/autopilot-lab/SKILL.md` or Claude command files as native OpenCode configuration. |

## Compatibility Reference

`skills/autopilot-lab/SKILL.md` and `adapters/claude/skills/autopilot-lab/SKILL.md` are byte-identical (enforced by `check-adaptation-boundary.sh`'s `diff -qr`); the only difference is the runtime discovery path — Claude Code discovers `adapters/claude/skills/autopilot-lab/SKILL.md`, while `skills/autopilot-lab/SKILL.md` remains a generated compatibility projection sourced from `capabilities/` and kept for parity/drift checks.
