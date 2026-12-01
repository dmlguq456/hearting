---
name: interview
description: "Use when the person asks to settle what a request is for by interview. If multi-step or hard-to-undo work lacks a purpose one or two questions cannot supply, only suggest it in one line; never start it. Not for primary routing, starting the work, frame direction research, outside research or specs."
metadata:
  portable_source: capabilities/interview.md
  adapter: opencode
  invocation_class: model-support
---

# interview

This is an OpenCode-native Skill projection generated from the portable
capability contract. It is adapter-owned output, not a legacy compatibility Skill copy.

## Source

- Portable source: `capabilities/interview.md`
- Runtime check: `adapters/opencode/bin/preflight.sh capability-info interview`
- Bootstrap: `adapters/opencode/AGENTS.md`

## Use

1. Read `capabilities/interview.md` for the runtime-neutral contract.
2. Run `adapters/opencode/bin/preflight.sh capability-info interview`.
3. Obey the reported status:
   - `instruction-only`: use this Skill as OpenCode guidance plus explicit preflight guards.
   - `tool-contract`: report the named `tool_contract`, run any `tool_contract_check`, and obey `runtime_surface` / `fallback` before claiming full support.
   - `unsupported`: stop or use the reported `fallback`.

## Shape

- Identifier: `interview`
- Invocation class: `model-support`
- Supported modes: `none`
- Argument shape: `[<task in one line>]`
- Portable meaning: Ask one question at a time until what to make and what it is for are settled; write a task file a route can take as it is.

## Portable Contract

- Invocation semantics: The person starts it. When multi-step or hard-to-undo work arrives without its purpose and one or two questions cannot supply it, the opening session may suggest an interview in one line; it only suggests and never starts one itself. The interview settles intent and stops: it starts no implementation, so a person can hand over large work without explaining it all up front, and a new session builds from the settled intent. Settling a direction by investigation belongs to the frame (`route-frame`), outside evidence to `autopilot-research`, and requirements written as a document to `autopilot-spec`; the task file it writes can be the input of any of them. Its meaning is the plan field's fundamentals (`roles/fields/plan.md`), which this page points to rather than restates.



## Projected Portable Details

## Artifact Ownership

The task file goes where the person already keeps task files (for example a topic's `inputs/` folder); otherwise to `<artifact root>/plans/<date>_<slug>/task.md`, the root resolved by `utilities/artifact-root.sh` (`core/CONVENTIONS.md §5.1`). The interview writes nothing else.

## Role Requirements

The opening session runs it itself: no worker, unit, owner or route. Concrete model names belong in adapter files.

## Guard Requirements

- No automatic start, gate, required input or approval step: work that skips the interview proceeds as before.
- Questions go through the existing registered question surface; the interview adds no question kind and no answer path.
- It writes only the task file and starts no implementation, dispatch or route.

## Portable Procedure

1. **Find before asking.** What the request, the repository, memory or the earlier conversation already answers is filled in, not asked. Keep what was found apart from what was guessed.
2. **Ask in this order:** the problem and its purpose (whose need), how we will know the result is right, the scope and what will not be done, then the conditions to keep. Do not ask for a solution.
3. **One question at a time**, registered with `hearting run questions ask`: choices and one recommendation when there is something to pick, a free answer always open. Use the person's everyday words, not harness terms.
4. **Limit.** About five questions by default. When the person says that is enough, settle with what is known. An unanswered question waits; elapsed time is not an answer (`roles/response-policy.md`, No answer is not a decision).
5. **Check the understanding once at the end.** Say it back in one sentence with one edge case that follows from it ("in this case I would do this") and ask once whether it is right. If it is not, correct it and ask once more.
6. **Write one task file** and show the person its path. Its first five lines, in the person's language: `의도:` / `Intent:`, `범위:` / `Scope:`, `안 할 것:` / `Not doing:`, `완료:` / `Done:` with the check that will show it, and `왜:` / `Why:` (`core/WORKFLOW.md §0.4`, Sealed intent). A line the person did not confirm ends with `(짐작)` / `(assumed)`, and so does each unconfirmed `안 할 것` item. Below them: what was decided and why; the assumptions not yet confirmed, kept apart from the decisions; and the person's words as `원문: "…"` / `Original: "…"` lines.
7. **Hand on; do not build.** Whether a new session builds it through `compose --start --prompt-file <task file>` or, for small work, this session does it now is the next step, and the existing intent card (`core/WORKFLOW.md §0.4`) confirms it.


## Workflow Evidence

- For workflow state: `adapters/opencode/bin/preflight.sh status [cwd] [session-id]` and `adapters/opencode/bin/preflight.sh prompt-signal [cwd] [session-id]`

Do not use legacy compatibility Skill files or non-native adapter Skill files
as OpenCode-native source. Those files are compatibility/reference surfaces only.
