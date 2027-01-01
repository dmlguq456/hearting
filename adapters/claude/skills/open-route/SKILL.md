---
# GENERATED METADATA — edit harness-manifest.json, then run tools/generate.py.
description: "Use FIRST, before reading or writing anything, when the person asks for a result to keep: an analysis, a report or other draft, an evaluation or experiment, research, a spec, a release, or a change larger than one small edit. Opens it as a Hearting route, so later sessions find the result. Not for a question one or two files answer, or for one small edit."
argument-hint: "none"
user-invocable: false
metadata:
  group: pre
  fam: pre
  invocation_class: model-entry
  modes: []
  blurb: "The opening session's first step for work whose result is kept: open it as a route instead of doing it there."
  use_when: "Use FIRST, before reading or writing anything, when the person asks for a result to keep: an analysis, a report or other draft, an evaluation or experiment, research, a spec, a release, or a change larger than one small edit. Opens it as a Hearting route, so later sessions find the result."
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
6. Before unapproved material work present the start card (§0.4) and register it (진행(권장) / 수정 / 중단)
   with `hearting run questions ask`. Requests from another session need only compose's `[경로]` and scope
   unless destructive or external-facing.
7. Start it, then follow `next:` in what it prints.

```
hearting run capability-route compose --start --prompt-file <task> …
```

`utilities/artifact-root.sh` resolves the artifact root for plans, reviews, versions and target references.
