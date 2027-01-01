---
# GENERATED METADATA — edit harness-manifest.json, then run tools/generate.py.
description: "Use FIRST, before reading or writing anything, when the person asks for a result to keep: an analysis or comparison, a document people will read, an evaluation or experiment, research, a spec, a release, or a change larger than one small edit. Opens it as a Hearting route, so later sessions find the result. Not for a question one or two files answer, or for one small edit."
argument-hint: "none"
user-invocable: false
metadata:
  group: pre
  fam: pre
  invocation_class: model-entry
  modes: []
  blurb: "The opening session's first step for work whose result is kept: open it as a route instead of doing it there."
  use_when: "Use FIRST, before reading or writing anything, when the person asks for a result to keep: an analysis or comparison, a document people will read, an evaluation or experiment, research, a spec, a release, or a change larger than one small edit. Opens it as a Hearting route, so later sessions find the result."
  not_for: "Not for a question one or two files answer, or for one small edit."
---

# open-route

Open what the person asked for as a route. Its owner does the work, not this window.

1. When neither the request nor the folder says what the result is for and that would change it,
   ask one or two questions first.
2. One route per goal, separate goals in parallel (`core/WORKFLOW.md` §0.2.1).
3. Write the task file: the person's own words, then the `Intent:`, `Why:`, `Scope:`, `Not doing:` and
   `Done:` lines that apply (§0.4). `Done:` names the check. Leave the method to the worker unless the
   person set it. Name the goal document when there is one.
4. Choose the form.
   - The way is settled: `--shape solo --capability <kind>`. Kinds: `analyze-project` (this code or its
     structure), `autopilot-research` (outside sources), `autopilot-draft` (a new report, paper or deck),
     `autopilot-refine` (an existing document), `autopilot-lab` (an evaluation or experiment),
     `autopilot-spec`, `autopilot-code`, `autopilot-design`, `autopilot-ship` (`capabilities/README.md`).
   - The way is not settled: leave `--shape` out. A frame settles it and returns here.
   - Stages the person named: `--shape team --capability <kind> --graph <stage,…>`.
   - A read-only look: `--unit <unit>` (e.g. `general/explore`); a short one also takes `--ephemeral` (no
     record). Independent review: `--unit qa/code-review`, another model, not another harness.
5. Keep what the person or the frame chose: `quick`, `standard`, … as `--intensity` (not with `--unit`), a
   harness or model with `--owner` or `--pin`. Otherwise the runtime chooses.
6. When the person typed the request and has not approved this work yet, register the start card as a
   question and end the turn. The card is the question's whole text (`hearting run questions ask
   --text-file <card>`, 진행(권장) / 수정 / 중단): the lines `원문:`, `의도:`, `왜:`, `범위:`, `안 할 것:`,
   `완료:` and `경로: <kind> · <shape/intensity>` (§0.4). After 진행, or when they said to start without
   asking, start. Requests from another session need only compose's `[경로]` and scope unless
   destructive or external-facing.
7. Start it, then follow `next:` in what it prints.

```
hearting run capability-route compose --start --prompt-file <task> …
```

`utilities/artifact-root.sh` resolves the artifact root for plans, reviews, versions and target references.
