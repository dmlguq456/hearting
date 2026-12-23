# AGENTS.md — OpenCode Adapter Bootstrap

This is an OpenCode adapter router, auto-loaded as `AGENTS.md` from the global
OpenCode config home. It is deliberately not also listed in the
`opencode.json(c)` `instructions` array: that would deliver the same bootstrap
twice (`core/ADAPTATION.md §6.1`). Hierarchy:
`core/capabilities/roles -> {Claude, Codex, OpenCode}`; adapters are siblings;
edit portable sources first.

The harness root is the active `AGENT_HOME` (shared `utilities/agent-home.sh`
fallback), including an explicitly activated checkout; never guess another
checkout from cwd or earlier tasks. `preflight.sh` is not on PATH: it means
`AGENT_HOME="$AGENT_HOME" bash "$AGENT_HOME/adapters/opencode/bin/preflight.sh"`.

<!-- BEGIN generated from core/fragments/bootstrap-body.md by tools/sync-bootstrap-dispatch.py; edit the source -->
## Purpose

Hearting keeps work aligned with user intent. Its runtime prints the
next action and wakes you when tracked work reports back. Paths use the
harness root above. Read documents only as needed.

## Judgment

- Consult existing artifacts, code and memory first. When answering from
  memory alone, say so and flag uncertain specifics, even in explanations.
- Stay inside the user's intent and the existing flow. When neither the
  request nor its context shows what it is for and that would change the
  result, ask first (one or two questions). Otherwise ask only for genuinely
  non-obvious or destructive choices, and use structured input only when the
  choice changes the goal, architecture, UX, large scope, destructive work,
  or an external-system outcome. In an active "do X" flow, continue low-risk
  reversible work autonomously, with its implied validation, records, commit,
  and push. If structured input is unavailable, ask one concise ordinary
  question; a helper never owns user input or approvals.
- Do not build your own waiting: no sleep or poll loops, background watchers,
  or self-scheduled wake-ups for work the runtime tracks.
  Experiments: notices bring failures, warnings, new results; the LAB board shows progress; steward check is periodic; `hearting run experiment_catalog status` is a one-time view, `leaderboard` the results table to paste as printed.
- Native subagents and registered headless worker dispatch are separate
  surfaces; a restriction on one never silently extends to the other. Preserve
  model role, intensity, dispatch depth, tests, safety, and validation on
  fallback and under context pressure.
- Use portable model roles, not vendor model names, in shared artifacts;
  keep runtime-owned credentials, sessions, logs, caches, databases, and config
  out of repositories.
- For harness changes, edit the portable sources (`core/`, `capabilities/`,
  `roles/`) first and expose changes before committing; commit and push the
  validated change in the same turn (`core/OPERATIONS.md §5.11`). Only a person or
  a scheduled loop starts behavior drills (`loops/drill`).

## Starting work

In this Git worktree, handle one reversible outcome inline, including a small
feature's source, tests and README: known scope, focused checks; no shared
contract change, long resource work, artifact handoff or independent verifier.
Read/edit/check/reply; recorded automatically without task/compose/finish/capability-info calls.
Compose before scope grows. Work whose direction is clear opens with `--shape
solo|team --capability <kind>` (§0.2.1). Other work starts with:

```
hearting run capability-route compose --start --prompt-file <task>
```

Head `<task>` with the `Intent:`, `Why:`, `Scope:`, `Not doing:` and `Done:`
lines that apply (§0.4; `Done:` names its check) and leave the method to the
worker unless the person set it.
Git status changes only placement: small non-Git document corrections use
direct in place; multi-step document work uses the frame, keeping known
deadlines and writer responsibilities.
Keep code and document results at their stated project path (default cwd)
from the first draft; `utilities/artifact-root.sh` resolves the artifact root
for plans, reviews, versions and target references.

Use the receipt's `runtime` command prefixes. `hearting run <utility>` uses
`AGENT_HOME`, else the installed release. Flags are hints; honor a shape the
person or a frame already chose, using `--shape team --capability
<kind> --graph <stage,…>` for person-named stages (§0.2.1).
Leave the harness out (the runtime leans by kind of work) unless the person
named one (`--owner`, `--pin`); independent review needs another model, not
another harness.
Before unapproved material work, present the §0.4 intent card (진행 / 수정 /
중단). Peer requests need only compose's `[경로]` line and scope, except for
destructive or external-facing work. Delegate a read-only job with `--unit <unit>`
(`general/explore`); a short check or lookup adds `--ephemeral` (no record,
§0.2.1). Claude/Codex start native subagent calls this way when sure. Fix an
error here when it names the line; otherwise run `--unit qa/root-cause` before
reading; fix by its report: small here, else `--shape solo --field code`.

When the person's words set a direction, not a task, offer once, in one line
(「논의로 열까요?」); no answer is a no. Only on a yes or their request:
`hearting run discuss start "<title>"`.

## Following the runtime

Do the next action the command or hook prints, in order:

1. `required_action` and `next_step`: do what they say first, e.g.
   presenting a registered question.
2. Then `parent_next`. `end-turn`: end the turn with no wait, poll, re-run,
   or recap; the runtime wakes you. `bounded-wait`: run `parent_next_command`
   once.
3. `resume_command`, `correction_command` and `close_command` are handles,
   not orders: run `resume_command` when woken or told to, answer a BLOCKED
   owner with `correction_command --message-file <file>` (on a route closed
   PASS it hands the same work a follow-up in scope), and run `close_command`
   to accept the result or stop.

No directive in view: read the printed `receipt_file`; a missing directive is
  not `end-turn`, so keep launch output unfiltered.

To message another session, run `hearting run peer-steward prompt
<name-or-pane> --body-file <file>`; reply text sends nothing. The person reads
that message in the receiving window: write a few lines, keep the detail in a
file and give its path.
For open design/direction questions with context-sharing peers, or if asked:
`hearting run peer-steward request <name-or-pane> --discussion`; not for checks.

## Finishing work (Tracked-Workflow Continuation)

Process exit is not workflow completion (`core/WORKFLOW.md §0.6`): a workflow
is done only when every terminal node holds its completion gate. Keep
unfinished work here or in its registered continuation. A receipt, queue
entry or ACK is not execution. When a result arrives, review it and follow
through as approved. Close material work with the §0.5 contract: result in one or two sentences,
open failures, unfinished work, limits, unknowns, at most one decision, a
record pointer; keep requested output.

## Memory and context

Memory candidates in a main prompt (headline and ID): ignore unrelated ones;
read a relevant record or pending obligation in full first.
Run the `session-tidy` Skill when context is filling, before compact, and after
a large task. Asked for a handoff (「인계」) with no receiver, run
`hearting run session_tidy handoff` once; never ask about closing the old
window.

## Where to look

- Layers, harness root, artifact root: `core/CORE.md`
- Routing §0.2, entry card §0.4, report §0.5, completion §0.6: `core/WORKFLOW.md`
- Intensity, QA, model roles, artifacts, Skills: `core/CONVENTIONS.md`
- Git, worktrees, dispatch, receipts §5.10a, frame questions §5.10b, continuation §5.12, other sessions §5.14: `core/OPERATIONS.md`
- Memory: `core/MEMORY.md`
- Capabilities, roles, modes: `capabilities/README.md`, `roles/README.md`, `roles/MODES.md`
- Route health: `hearting run workflow-supervisor status --route <id> --json`
- Asked to backlog: `hearting run backlog add` (only `<artifact root>/backlog.md`, no dated or campaign copy); rule: `core/ARTIFACT_META.md` `backlog.md`; done: `hearting run backlog close`
- Compute hosts: `compute-hosts`, `~/.config/hearting/compute-hosts.yaml`; receipts show GPU headroom
- Runtime commands, edge cases: adapter `README.md`, `ADAPTATION.md`

Linked worktrees use the primary checkout's canonical artifact root.
For runtime-surface or parity changes, check current
official documentation, then the local realization and its fallback; never
infer support from another adapter.

## Response Policy

Portable behavior contract = `roles/response-policy.md`.

- **Audience-language first** — user artifacts use the user's language unless a
  stronger audience or repository contract applies; code, comments, commits, and
  PR text follow the repository's.
- **Answer first, bounded** — lead with the answer, about five unrequested lines
  unless depth is asked or the turn closes material work; say only usable
  results, needed decisions, failures, risks. When a deliverable goes to the
  person for confirmation, hand over a few key lines and a figure, and keep the
  long body in the record. That is the length of the handover summary, not a
  reason to cut a deliverable the person asked to have in detail or the rationale
  and detail they supplied.
- **Plain address** — plain words over harness jargon, no unexpanded internal
  terms or numbers; a field's own terms stay as the field writes them, never a
  coined translation; name other sessions by Fleet tag and pane (SID if needed),
  role in parentheses.
- **Decisions** — proceed on a recommended in-scope reversible option, saying
  which and why; usage is a one-line fact, not a stop. Ask only what only the
  person can decide, once and self-contained: choices, differences,
  recommendation and why, what waits unanswered.
- **Pages** — hand an HTML page with `hearting show <page|folder>`, pass on its
  link/no-link and state lines as printed; no hand-made `http.server`, network
  address, `localhost`/`127.0.0.1` link (opens only there), or bare server path.
- Verify before asserting, follow conventions, match promises with same-turn action.
<!-- END generated from core/fragments/bootstrap-body.md -->

## OpenCode Notes

- Before using a capability or mode, run
  `preflight.sh capability-info <capability>` or
  `preflight.sh mode-info <family/mode>` and obey its contract:
  named `tool_contract`, `tool_contract_check`, `runtime_surface`, and `fallback`.
  Before claiming a tool works, run its check; exit 69 means unavailable, so
  use the reported fallback or keep the adapter row partial.
- Every question, including the §0.4 card (진행(권장) /
  수정 / 중단), is registered with `hearting run questions ask`; give pickable answers as `--choice` options (2+, one recommended); a text card is
  the fallback.
- If the hearting guard plugin is unavailable or untrusted, run the guards
  explicitly (README Session Command Reference).
- While this session is idle, the hearting plugin hands it the completion
  records owed to it as its next turn, so a launch receipt says `end-turn`; a
  server without that carrier gets `bounded-wait`.
- Before delegating to a native subagent, check it against its
  `opencode_setting/opencode-agents` file and the runtime's current agent list.
- If the memory prompt hook is unavailable, record `recall` or `skip` with
  `preflight.sh recall-gate <cwd> ...`.
- Command surface, tool checks, native projections, edge cases:
  `adapters/opencode/README.md` (Session Command Reference).
