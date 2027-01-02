# Capability: open-route

This is the portable capability contract for `open-route`: the Skill the opening session calls itself, before any other step, when the person asks for a result to keep. It is not a Claude Skill file.

## Contract
<!-- GENERATED: harness-manifest.json -->

| Field | Value |
|---|---|
| Identifier | `open-route` |
| Group | `pre` |
| Supported modes | `none` |
| Portable meaning | The opening session's first step for work whose result is kept: open it as a route instead of doing it there. |
| Argument shape | `none` |

## Invocation Semantics

The model calls it; the person does not. It stays in the model's Skill list in every runtime, because start text alone did not make a session open an analysis, report or evaluation request as a route, and this one line in the list did. It opens a route and chooses its form; it is never a route's own capability, so it has no recipe, owner or artifact.

`## Portable Procedure` below is the whole Skill body in every runtime, word for word: `tools/generate.py` puts nothing before or after it. Its wording and the description were measured as they stand, so measure again before changing either.

## Portable Procedure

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

## Artifact Ownership

None. The task file it writes is the opened route's input; the route owns everything after it.

## Role Requirements

The opening session runs it itself: no worker, unit or owner. Workers and owners do not use it.

## Guard Requirements

It adds no gate, required input or approval step. A question one or two files answer, and one small edit, stay in the opening session (`core/WORKFLOW.md` §0.2.1).

## Adapter Realization

| Adapter | Realization |
|---|---|
| Claude Code | `adapters/claude/skills/open-route/SKILL.md` with `user-invocable: false`: in the model's list, not in the `/` menu. `skills/open-route/SKILL.md` is the generated, byte-identical compatibility copy. |
| Codex | Read this spec and run `adapters/codex/bin/preflight.sh capability-info open-route`. Use `adapters/codex/skills/open-route/SKILL.md` as the native Codex Skill projection, without an `agents/openai.yaml` policy so the model may pick it. Codex 0.177 lists a Skill by name and path only (`features.omit_skill_descriptions`, on by default); its description is read with the file. Codex has no switch that keeps a Skill out of the person's `$` list. |
| OpenCode | Read this spec and run `adapters/opencode/bin/preflight.sh capability-info open-route`. Use `adapters/opencode/skills/open-route/SKILL.md` as the native OpenCode projection; no native command is generated, so it is not in the `/` list. OpenCode has no switch that keeps a Skill out of the person's `@` list. |
