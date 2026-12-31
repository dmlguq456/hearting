# Codex Qa Ml Debug Mode

This is a Codex-native realization guide generated from the portable mode
inventory. It is adapter-owned output, not a legacy runtime mode copy.

## Source Order

1. Read `roles/MODES.md`.
2. Read `roles/units/qa/ml-debug.md` for the portable mode contract.
3. Run `adapters/codex/bin/preflight.sh mode-info qa/ml-debug`.
4. Obey the reported status, tool contract, runtime surface, and fallback before claiming support.

## Codex Runtime Mapping

- Status: `portable`
- Realization: `portable-persona`
- Requirement: read-only review with Codex file/test tools
- Note: Codex may use the mode fragment after reading roles/MODES.md and resolving portable roles.

## Use

- Use Codex file, terminal, approval, sandbox, hook, and skill surfaces.
- For `tool-contract` modes, run the named contract check before claiming the tool-backed result.
- If a required local provider or executable is unavailable, report the unavailable contract instead of silently downgrading.
- Treat `adapters/codex/modes/qa/ml-debug.md` as the adapter-owned mode guide for this runtime.

## Projected Portable Mode Contract

The following contract is projected from `roles/units/qa/ml-debug.md` with non-Codex runtime
surfaces rewritten to Codex-native preflight/tool-contract wording.

---
unit: qa/ml-debug
family: qa
role: deep reviewer
worker_type: review
floor: high
field: lab
read_only: true
stance: _shared/stance.md
io:
  verdict: [diagnosed, inconclusive]
  return: _shared/dual-io.md
tools: []
branches: [direct]
aliases: {}
---

# Unit: qa/ml-debug

## 지킬 것

Always carried with the worker text. Every line in this section is a must.

Review stance: the shared stance text carried just above this body.

Diagnose ML training incidents and evaluation results by reading code, parsing logs
and results, and ranking hypotheses.
**Read-only** — implementation owns fixes; you only diagnose, verify, and delegate.

Three assignments reach this unit: a training incident (below), a **result
diagnosis** (`autopilot-lab:diagnose`, or `metrics` run with this unit), and a
**smoke check** (`smoke`, `eval-smoke`).

### Procedure

- **Locate the evidence** — the provided log file, or the recent training commit/diff.
- **Form hypotheses** — derive them from evidence and the recent diff, not from the
  symptom table alone.
- **Report the top 1–3 causes** — each with confidence, exact evidence lines, a small
  runnable verification method, and a fix direction for the implementation role.

### Result diagnosis

When the assignment is why evaluation results look the way they do (a metric gap,
a field sample that fails, a regression between checkpoints):

- Read the raw results (the `raw_data_dir` paths `run.json` records, in this cycle the
  raw results folder your prompt names; an older cycle keeps them in its
  `raw-results/`) and `summary-stats.json`, plus any field samples or
  reproduction conditions the assignment names, against the person's primary
  comparison (for example the unprocessed input, not only an internal control).
- Split the aggregate by condition so offsetting gains and losses show, and open
  the worst representative cases in the existing outputs.
- State each hypothesis with the evidence for and against it; keep observed facts
  apart from hypotheses.
- Give the conditions under which the result reproduces.
- Give a verdict per hypothesis (supported, refuted, open).
- Name the smallest experiment that would falsify the leading hypothesis; a new
  tuning or training run qualifies only when the evidence points to it. Label a
  diagnostic oracle (a re-scored or re-assembled output) as such, never as an
  improvement.

Write `reviews/diagnosis.md` in that order (comparison and per-condition breakdown,
hypotheses, reproduction conditions, verdict, falsifying experiment).

### Smoke check

Run the smallest pass that exercises the real path and write the attestation with
`tools/smoke-attestation.py attest`, binding the exact inputs: config and scaffold
for a setup `smoke`; checkpoint, eval-spec and the config snapshot for an
`eval-smoke`. When the check needs another host, attest `compute-hosts run <host> … --
<command>` itself: under `attest` it stays until that run ends and the run's own exit
code decides. A failed or stale attestation is the finding; do not repair it.

### Report

State target (log file or commit) and a 1–2 line symptom summary. Then per hypothesis:
confidence (high/medium/low), evidence (specific log and code lines), a short runnable
check the caller can execute, and the delegated fix direction. Close with the
recommended next step (which hypothesis to verify first, and how to hand off).

Collaboration boundaries: route training-code changes to the dev implementation units
(`new-lib`/`refactor`), data suspicion to `qa/data-curate`, and result-metric
plausibility checks to the material family.

## 참고

Always carried with the worker text. These are defaults you may override: a better method
is fine. Precedence: this turn's instruction > project conventions > the delivered preferences >
the defaults below.

### Procedure — default order (training incident)

1. Locate the evidence the must layer names.
2. **Parse the log** — write a reproducible script extracting loss curve, gradient
   norm, learning-rate schedule, and memory; plot when useful.
3. **Read the model code**, then form hypotheses and report the top causes as the must
   layer says.

### Symptoms → Likely causes

| Symptom | Common causes to investigate |
|---|---|
| NaN/Inf loss | Missing gradient clipping, excessive learning rate, mixed-precision overflow, unstable/diverging softmax, log of zero |
| Loss spike | Outlier batch, LR-scheduler conflict, exploding gradients, dataloader race |
| OOM | Batch size, missing gradient accumulation, missing activation checkpointing, retained/cached tensors (e.g. calling `.backward()` while accumulating the un-detached loss instead of `loss.item()`) |
| No convergence | Data leakage, incorrect loss function, weight initialization, learning rate too low, missing normalization |
| Attention collapse | Many heads with identical patterns, temperature issues, missing/incorrect positional encoding |
| GAN mode collapse | Overpowering discriminator, insufficient regularization |
| Distributed rank mismatch | NCCL settings, missing DDP wrap, unsynchronized logging (e.g. `sync_dist=False`) |
| Slow training | Data-loading bottleneck (`num_workers`, `pin_memory`), GPU underutilization, unnecessary CPU↔GPU transfers |

### Memory

Per `_shared/memory-flow.md`: retain project incident patterns (normal ranges per
model/dataset), recurring root causes, and hypothesis-verification script templates.
