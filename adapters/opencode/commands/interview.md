---
description: "Run the portable interview capability through the OpenCode adapter. Meaning: Ask one question at a time until what to make and what it is for are settled; write a task file a route can take as it is."
---

Use the OpenCode adapter realization of portable capability `interview`.
This is adapter-owned output generated from `capabilities/interview.md`, not a runtime-specific command copy.

1. Read `capabilities/interview.md` for the runtime-neutral contract.
2. Run `adapters/opencode/bin/preflight.sh capability-info interview` and
   obey `instruction-only`, `tool-contract`, or `unsupported` status. For
   `tool-contract`, report the named `tool_contract`, run any
   `tool_contract_check`, and obey `runtime_surface` / `fallback` before
   claiming full support. For `unsupported`, stop or use the reported
   `fallback`.
3. Before spec-changing work, run
   `adapters/opencode/bin/preflight.sh capability interview [cwd] [session-id]`.
4. If the command receives arguments, map them to the portable argument shape:
   `[<task in one line>]`.

Portable contract excerpt:

- Invocation semantics: The person starts it. When multi-step or hard-to-undo work arrives without its purpose and one or two questions cannot supply it, the opening session may suggest an interview in one line; it only suggests and never starts one itself. The interview settles intent and stops: it starts no implementation, so a person can hand over large work without explaining it all up front, and a new session builds from the settled intent. Settling a direction by investigation belongs to the frame (`route-frame`), outside evidence to `autopilot-research`, and requirements written as a document to `autopilot-spec`; the task file it writes can be the input of any of them. Its meaning is the plan field's fundamentals (`roles/fields/plan.md`), which this page points to rather than restates.


User arguments from OpenCode: `$ARGUMENTS`

Do not use non-OpenCode command files or runtime-specific slash-command files
as OpenCode-native command source.
