# Procedure

The full cycle is **setup** → approved `full-run` → **eval**. With `--mode auto`, infer the branch from the request. Each mode is an independent invocation and persists state in `pipeline_state.yaml`.

> **Stage-dispatch contract for a `team` route:** dispatch durable setup, eval, and report stages as separate dispatch-depth-2 headless sessions under OPERATIONS §5.10. Units run inside their assigned stage session. Use file-only handoff: read inputs from artifacts and never rely on earlier conversational context. The dispatch-depth-1 conductor passes paths and collects only verdicts and status. **Run the experiment only when the route-start approval includes the `full-run` part and the selected environment is executable.** The resource runner handles the long asynchronous run and records it in `_RUNLOG.md`; otherwise leave this part out and provide its command for a later compose. Direct, quick, and one-off run guidance remain inline. Stage sessions never redispatch; dispatch depth 3+ is forbidden.

#### Setup steps and their parts

The stage list lives in one place: `capabilities/topologies.json` (recipe plus `part_catalog`), printed by `capability-route.py stages --capability autopilot-lab`. Units, inputs, outputs, write scope, and gates come from there; this table only maps the procedure steps below to part ids.

| Procedure step | Part | What the step adds to the part contract |
|---|---|---|
| S1 spec | owner step (the `research/plan-review` unit reviews the draft at standard+) | Writes the setup node's declared experiment-spec output from recent `_RUNLOG.md` rows and research artifacts; it is the `setup-contract` input of `scaffold` |
| S2 scaffold | `autopilot-lab:scaffold` | `train.py`, `eval.py`, `config.yaml`, and the `metrics.jsonl` logger from `experiment_spec.md` plus the reference or parent config |
| S3 run | `autopilot-lab:smoke` → `autopilot-lab:full-run` → `autopilot-lab:run-verify` → `autopilot-lab:handoff` | S3-3 hash-bound smoke, then the detached full run when its part is included in start approval; otherwise provide the command and compose this part later, followed by verification and handoff |

See `eval-procedure.md` for E2, E3-2, and E3-3.

## Setup mode

### S1 — One-screen specification

**S1-0. Secure a worktree and experiment branch.** Never begin from main. Reuse `<repo>-wt/<slug>` when it exists; otherwise run `git worktree add <repo>-wt/<slug> -b exp/<slug> <base>`, omitting `-b` for an existing branch. Perform every edit, scaffold, config change, and commit inside that worktree. Main only coordinates.

**S1-1. Auto-read Step 0 context.** Report one concise line, such as the previous experiment, validation metric, convention readiness, and recommended similar model. With `--parent`, include one line for parent result and config.

**S1-2. Draft from the user's requested change.** Combine the auto-loaded context with the one-line experiment request.

**S1-3. Confirm in one screen.** Localize prose to the user's communication language while preserving this schema:

```text
=== Experiment Spec (setup) ===
Project:        <name>
Experiment:     <date>_<slug>
mode:           setup
Reference:      model/ExampleModel from similar_models.md
                or parent: <slug> with checkpoint continuation
Motivation:     <derived from the previous or parent result>
This attempt:   <one line from the request>

Dataset:        <reference or parent data plus fine-tuning additions>
Metric:         <PSNR, SSIM, SI-SDR, ...>
Ablation grid:  <inferred or explicit>

Experiment ready:  ✓ or ❌
Conventions ready: ✓
Research plan-review: on or off

Proceed? (continue / revise / stop)
```

Keep a reference tied to the source document or revision, model description,
checkpoint and comparison condition in the existing Reference, Motivation, This
attempt, Dataset and Ablation grid values. For example, distinguish a fixed
two-speaker, multi-reference run without dropout (E2 best48) from a
0–3-speaker variable run with reference dropout and fine-tuning (var03 FT LAST3);
retain the original labels as references and leave an unexplained label unresolved.

Register the same Ablation grid in the project's experiment catalog so every later
report calls each condition by the name the user just saw: put the conditions, the
goal, the deciding metric with its split and scoring, and the baseline into one spec and run
`python3 utilities/experiment_catalog.py register --file <spec.json>`
(`status`, `show`, `rename` and `lint` read and fix it). Name each condition so the name alone
says what was changed, with a number only this session knows (`plan 2`) after it in parentheses. Give every condition why it is tried
(`problem`), and when its scoring ends record the value with `experiment_catalog.py result`, not in
`changes`: a scoring run is a result of the condition that made its checkpoint, not a new condition.
The user reads and corrects the names on
this same screen; there is no new question. A `lint` warning names its place in the catalog and
never blocks the start; fill the gaps before the first result report. An unexplained label is
left empty, not guessed.

**S1-4. Invoke research plan-review only at standard+.** Dispatch the `research/plan-review` unit and provide the latest five RUNLOG rows, the draft `experiment_spec.md`, and any research directory. Ask it to check:

- whether a completed or pending row already represents the same ablation;
- whether motivation follows from the previous or parent result;
- whether the grid changes one variable at a time; and
- whether expected metrics are plausible against the prior baseline.

Have it add `<!-- review: ... -->` comments to `experiment_spec.md` and return the file plus a one-line summary. Skip this review at quick and light.

**S1-5. Save** the experiment spec to the supplied output path in 7–12 lines. Include `parent:` when applicable.

### S2 — Scaffold with development/new-lib

**S2-1. Choose the base.**

- With `--parent`, copy the parent config into a new `_ftNN_` branch, preserve the parent config and model, set `init_ckpt` to the parent checkpoint, and add the new dataset. This is a config branch, not a model-code rewrite.
- For a new reference, copy the `--ref` model or the recommendation from `similar_models.md`, then vary it.
- Obtain one-line user confirmation.

**S2-2. Dispatch the `dev/new-lib` unit.** Provide the reference or parent checkpoint/config, experiment directory, and spec. Enforce four rules:

1. Make the smallest change by copying and varying the reference or parent; do not introduce a new layer by default.
2. Prefer layers listed in `experiment_conventions.md`.
3. Express minor changes in `config.yaml`; do not modify `model.py`. New setup configs belong under `configs_exp/<slug>/` unless the repository declares another layout.
4. Name fine-tuning variants beside the base with `_ft01_`-style prefixes.

Required outputs:

- `experiments/{date}_{slug}/train.py`, copied from the reference with only the variation points changed
- `experiments/{date}_{slug}/eval.py`, copied from the reference
- `experiments/{date}_{slug}/config.yaml`, copied from the reference or parent with the current ablation marked
- A `metrics.jsonl` logger in train/eval that appends `{step,split,name,value,ts}` to the root experiment stream once per step. Follow the data contract exactly; never create `metrics.json(l)` under `runs/`, and use `eval_result.json` for one-off per-run blobs.
- For parent fine-tuning, a new `_ftNN_` config with parent checkpoint and new data, without overwriting the parent config or model
- Or a `_ft01_` file under the base-model directory when project convention requires it

Matrix plans default to queueing each completed row's decision-metric evaluation
on the existing approved queue while the next row trains, then updating the
leaderboard artifact (`python3 utilities/experiment_catalog.py leaderboard`); successive halving is a default option for many rows.
Known metric/proxy/rules/time budget/baselines are optional. A long CPU scoring or
inference stage may call `write_progress(done, "item", total=n)` for an earlier ETA.
New per-epoch JSON output folders belong beneath a folder containing `CACHEDIR.TAG`;
running experiments stay in place.

Do not introduce new layers, modify in-use layers in the parent/reference model directory, or perform library refactoring; those belong to autopilot-code. Return the created-file list and a concise variation summary.

**S2-3. Confirm in one screen:** list scaffold files, logger inclusion, optional variant path, parent checkpoint when applicable, and the one-line changed surface. Offer continue to run, revise scaffold, or stop.

### S3 — Run guidance and pending RUNLOG

**S3-1. Provide the command for a later compose when `full-run` is not included:**

```bash
cd experiments/{date}_{slug}
python train.py --config config.yaml
```

The user may submit it to a cluster instead when that environment is outside the approved execution scope. The user returns through eval mode afterward.

**Choose the host from the inventory, not by habit.** When
`${XDG_CONFIG_HOME:-$HOME/.config}/hearting/compute-hosts.yaml` exists, read
`compute-hosts list` before proposing the command: it reports which machines
are reachable and how much GPU memory each has free right now. Propose the host
whose free memory and idle load fit the run, and say why — the session host is
a default, not an answer. This selects a host; it does not start anything.
Launching requires the route-start approval to include this environment and part; `compute-hosts run <host> --env <conda> --cwd <dir> [--total-epochs <N>] -- <cmd>` starts it detached and returns a run id that outlives this session.

**S3-2. Append one pending row before the run** to `<artifact-root>/experiments/_RUNLOG.md`, leaving the result as `—`. This makes in-flight work and duplicate setup visible during long queues and mirrors `pipeline_state.run: in_progress`.

At the same point, create `experiments/{date}_{slug}/run.json` with `status: "running"`, `skill_mode: "setup"` from `pipeline_state.mode`, `parent`, current ISO 8601 `started_at`, scaffold config path in `config_ref`, and the expected best-checkpoint path in `ckpt_path` under `$AGENT_RAW_DATA_DIR/experiments/{slug}/runs/{run}/ckpt/`. Omit `best`, `ended_at`, `ckpt_sha256` and `ckpt_byte_size` while running. Once the checkpoint exists, record its optional SHA256 and byte size and verify its digest at handoff and parent evaluation. E3-4 updates completion fields.

```markdown
| 2026-05-26 | lr_sweep | ExampleModel base, lr 1e-3→3e-4 | ⏳ 대기 | — |
```

**S3-2b. Seal config provenance before smoke.** Resolve the config, compute a collision-safe `run_id`, seal the exact snapshot and manifest under the artifact root, and write `config_ref`, `config_sha256`, `source_commit`, `source_dirty`, `run_id`, and `config_layout` into the new `run.json`. Only then create the smoke attestation with `--config-manifest`; an attestation without the matching config hash is rejected.

**S3-3. Mandatory hash-bound smoke before full-run entry.** Run one epoch or the minimum batch through `tools/smoke-attestation.py attest`, binding the exact config, source, input/checkpoint signature, working directory, and command. Validate data loading, forward/backward, loss, and optimizer step, not convergence. On another host the attested command is `compute-hosts run <host> … -- <cmd>`; `attest` stays until that run ends and takes its exit code. A detached full run must verify that attestation immediately before launch and reject missing, failed, or stale hashes. If a one-batch probe is impossible, the capability registry must name the bounded substitute; there is no free-form skip. Smoke is a deterministic check, not a model review: when its registered review rounds are spent, run it yourself through the refusal's printed `run-deterministic-check` commands and complete inline with the fresh attestation (independence recorded as degraded); never report it passed without that attestation.

**S3-3b. Verify Fleet visibility after full-run start.** Setup is not complete
until the newly started `resource-runner` row appears in Fleet JSON and TUI as
`job_type=resource`, `resource_class=lab`, with the expected `run_id`,
`liveness=working`, route/node, log, and config/source provenance. Verify the
exact PID/starttime/command hash; do not restart an existing run to repair
visibility. If the run predates automatic indexing, import its registry with
`resource-runner index --registry <existing-resource-runs.json>` and repeat
the visibility check.

A full run on another host is launched as the resource job's command
(`resource-runner start … -- compute-hosts run <host> … -- <cmd>`): the row works
until that run ends and takes its exit code.

A run started there directly with `compute-hosts` has no local PID or Fleet
row. Its run id is only a candidate. To connect it to a failed supervised
resource, invoke the existing `resource-runner start --compute-run <run-id>`
path from the same open route. That path checks the sealed contract, recorded
route and input provenance, exact exit and outputs, and a fresh remote process
group observation before the owner starts verification. Do not treat
`compute-hosts runs` or `compute-hosts tail <run-id>` as a substitute for that
handoff or for the independent verifier.

The receiving session reads the run's configuration and, with `experiment_catalog.py register` and
`link --run <run-id>`, gives the run its condition name in the catalog, one that says
what was changed; a name the configuration does not explain stays empty.

**S3-4. Escalate convergence failures on user request.** For prompts such as `loss 가 안 떨어져`, `NaN`, or `수렴 이상`, dispatch the `qa/ml-debug` unit. Provide the experiment directory, symptom, available logs, and `experiment_spec.md`. Check data shape/range/NaN/balance, model initialization/freezing/gradient flow, loss scale/sign/stability, optimizer learning rate/weight decay/warmup, and batch/device/mixed precision. Return the one or two most likely causes plus commands that distinguish them.

After `experiment_spec.md`, scaffold files, pending `_RUNLOG.md`, and running `run.json` are durable, the owner evaluates the route-sealed optional artifact-sink extension. An available registered sink receives the canonical experiment artifact through the app-neutral receipt contract; an unavailable probe records `skipped/extension-unavailable`. Eval repeats the same extension check at its durable terminal.

After training, continue with `/autopilot-lab "결과 평가"` in eval mode.
