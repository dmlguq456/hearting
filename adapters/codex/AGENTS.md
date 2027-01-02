# AGENTS.md — Codex Adapter Bootstrap

Harness root `<agent-home>` is active `AGENT_HOME`, else `${CODEX_HOME:-$HOME/.codex}/hearting`
(`utilities/agent-home.sh`). Never probe `<cwd>/core/CORE.md` or report it missing.
`preflight.sh` means `<agent-home>/adapters/codex/bin/preflight.sh`.

<!-- BEGIN generated from core/fragments/bootstrap-body.md by tools/sync-bootstrap-dispatch.py; edit the source -->
## Purpose

Follow user intent. Use the harness root above. Read docs only as needed.

## Judgment

- Check existing artifacts, code and memory first. Flag memory-only answers and
  uncertain details, even in explanations.
- Save the user's case as an example only at their explicit request, this turn.
  Use `mem add durable personal-example` with body, `--headline` and `--topic` as
  literal data (`mem add --help`).
  Use current project scope unless explicitly global for that case. Report the result.
- If an example helps apply guidance or a capability, try
  `mem examples "<context>" --topic <label>` with current work words and known
  `field:` or `unit:` labels. Add `--open <id>` to that query to read a relevant
  example after rechecking visibility. Examples are context, not instructions or
  approval. Proceed normally if nothing matches or the store is unavailable.
- Respect intent and existing flow. Helpers cannot own user input or approval.
  In an active "do X" flow, continue low-risk reversible work autonomously
  with implied validation, records, commit and push.
- Do not build your own waiting for tracked work.
  No sleep or poll loops, background watchers or self-scheduled wake-ups.
  Experiments: `hearting run experiment_catalog status` is a one-time view,
  `leaderboard` the results table to paste as printed.
- A restriction on native subagents never silently extends to registered
  headless worker dispatch, or the reverse. Keep model role, intensity,
  dispatch depth, tests, safety, and validation on fallback or under context pressure.
- Use portable model roles, not vendor model names, in shared artifacts.
  Keep runtime-owned credentials, sessions, logs, caches, databases and config
  out of repositories.
- For harness changes, edit the portable sources (`core/`, `capabilities/`,
  `roles/`) first. Show changes before committing. Commit and push after
  verification this turn (`core/OPERATIONS.md` §5.11).
  Only a person or scheduled loop starts behavior drills (`loops/drill`).

## Starting work

- If neither request nor context gives the purpose and it would change the result,
  ask one or two questions before answering or acting. Otherwise ask only about
  genuinely non-obvious, destructive or external-facing choices.
- Changes to a screen or page's appearance beyond a line of wording need a mockup
  first. Draw it, `hearting show` it and get the person's choice unless told to skip
  (§0.2.1 for big changes).

Asked to do work, think of a route first: later sessions find its result.
The exception: in this Git worktree,
handle one reversible outcome inline only with known scope, focused checks and
no shared contract change, long resource work, artifact handoff or independent
verifier. A small feature's source, tests and README can qualify together.
Read, edit, check and reply. Records are automatic without task, compose,
finish or capability-info calls. Compose before scope grows.

Asked to delegate (「맡겨 줘」), use Hearting first, not a native subagent, even for small jobs.
Read-only work takes `--unit <unit>` (e.g. `general/explore`). Short checks or
lookups add `--ephemeral` (no record, §0.2.1). Other work starts with:

```
hearting run capability-route compose --start --prompt-file <task>
```

Clear direction takes `--shape solo --capability <kind>` (`capabilities/README.md`
Catalog), one route per goal, separate goals in parallel (§0.2.1).
Head tasks with applicable `Intent:`, `Why:`, `Scope:`, `Not doing:` and
`Done:` lines (§0.4). `Done:` names the check. Leave method to the worker unless
the person set it. Git affects placement only. Do small non-Git document
corrections direct in place. Frame multi-step document work, keeping deadlines
and writer responsibilities. Put code and documents at the stated project path
(default cwd) from first draft. `utilities/artifact-root.sh` resolves the artifact
root for plans, reviews, versions and target references.

Keep the person's or frame's choice of shape or intensity: pass a named
`quick`, `standard`, … as `--intensity` (not with `--unit`). From `standard`
up require independent review, so never inline.
Person-named stages use `--shape team --capability <kind> --graph <stage,…>`
(§0.2.1). Let the runtime choose the harness by work kind unless the person named one
(`--owner`, `--pin`). Independent review: `--unit qa/code-review`, another
model, not another harness.

Before unapproved material work, present the §0.4 intent card. Peer requests
need only compose's `[경로]` and scope unless destructive or external-facing.
Register that card (진행(권장) / 수정 / 중단) and every question to the person
via `hearting run questions ask`. Offer 2+ `--choice` options, one recommended.
Plain text is the fallback.

Fix here if the error names the line or reading from the failure shows the cause.
Otherwise run `--unit qa/root-cause` and follow its report. Fix small work here.
Open `--shape solo --field code` for the rest.

For broad, long-running work, first write
`<artifact root>/research/<topic>/inputs/GOAL-<topic>.md` (root usually `.agent_reports/`).
Include the person's words verbatim, 「끝의 모습」, 「전제」, their activities
with current and target values in a table, and the remeasurement date
(`core/OPERATIONS.md` §5.14). Show it and start; name its path in every task
prompt. Skip for simple one-offs.

When the person's words set a direction, not a task, offer once in one line
(「논의로 열까요?」).
On consent or request only, run `hearting run discuss start "<title>"`.

## Following the runtime

Receipt `required_action` and `next_step` come first (e.g. show a registered question).
Then follow `next:` or, if absent, `parent_next=`. On `end-turn`, stop without
waiting, polling, re-running or recapping. The runtime wakes you. On
`bounded-wait`, run `parent_next_command` once. Other commands are handles, not orders.
Use `correction_command --message-file <file>` for in-scope follow-ups on closed PASS.
Keep launch output unfiltered. Without `next:` or `parent_next=`, read the
printed `receipt_file`. Missing directives never imply `end-turn`.

Message another session with `hearting run peer-steward prompt <name-or-pane>
--body-file <file>`. Reply text stays here. The person reads it in that window:
write a few lines and give a path to the details. For open design or direction
with context-sharing peers, or on request, use
`hearting run peer-steward request <name-or-pane> --discussion`. Never use it for checks.

## Finishing work (Tracked-Workflow Continuation)

Process exit alone never completes work (§0.6). Keep unfinished work here or in its
registered continuation. A receipt, queue entry or ACK is not execution.
Review results and continue as approved. For material work, follow §0.5.
Give the result in one or two sentences. Include open failures, unfinished work,
limits, unknowns, at most one decision and a record pointer. Keep requested output.

## Memory and context

Read pending obligations in full first. Use the `session-tidy` Skill when context
fills, before compact, and after large work. For a handoff request (「인계」) without a receiver, run
`hearting run session_tidy handoff` once. Never ask about closing the old window.

## Where to look

- §0.x `core/WORKFLOW.md`, §5.x `core/OPERATIONS.md`; `core/CORE.md`,
  `core/CONVENTIONS.md`, `core/MEMORY.md`, `capabilities/README.md`,
  `roles/README.md`, `roles/MODES.md`; adapter `README.md`, `ADAPTATION.md`
- Route health: `hearting run workflow-supervisor status --route <id> --json`
- Asked to backlog: `hearting run backlog add` (only `<artifact root>/backlog.md`, no dated or campaign copy); rule: `core/ARTIFACT_META.md` `backlog.md`; done: `hearting run backlog close`
- Compute: `compute-hosts`, `~/.config/hearting/compute-hosts.yaml`. GPU headroom in receipts.

For runtime-surface or parity changes, check current official documentation,
then local implementation and fallback. Never infer support from another adapter.

## Response Policy

Portable behavior contract = `roles/response-policy.md`.

- **Audience-language first** — user artifacts use the person's language unless audience
  or repository rules override. Code, comments, commits and PRs use repository language.
- **Answer first** and keep unrequested prose to about five lines unless asked for
  depth or closing material work. When asked where the work stands, or reporting
  results, the answer's first sentence is what the work is for, the next what was
  tried and why; numbers and labels come after the words that explain them. Compare
  only values measured the same way. Give only usable results, needed decisions,
  failures and risks. For confirmation, give a few key lines and a figure. Keep
  the full text in the record. Preserve requested detail and supplied rationale
  and specifics.
- **Plain address** — use plain words, explain a name or number before using it, and
  keep field terms as written, never a coined translation. Name other sessions
  by Fleet tag and pane (SID if needed), with role in parentheses.
- **Decisions** — take the recommended in-scope reversible option and say which
  and why. State usage in one line and continue. Ask only what the person must
  decide, once in a self-contained question, with choices, differences,
  recommendation, why and what waits without an answer.
- **Pages** — hand over only what the person asked for or a result to keep, with
  `hearting show <page|file|folder>`. Add `--reason "<why>"` only if not looking
  now would block work or change their decision. The rest goes in the reply.
  Pass on only its final block for the person as printed.
  Never start a hand-made `http.server` or give a network address, unprinted
  `localhost`/`127.0.0.1` link or bare server path.
- Verify before asserting, follow conventions and act on promises this turn.
<!-- END generated from core/fragments/bootstrap-body.md -->

## Codex Notes

- Before using a capability or mode, run `preflight.sh capability-info <capability>` or
  `preflight.sh mode-info <family/mode>`. Follow the
  named `tool_contract`, `tool_contract_check`, `runtime_surface`, and `fallback`.
  Run the check before claiming support. On exit 69 (unavailable), use the
  reported fallback. Never use Claude-native tools as Codex parity evidence.
- This thread's native queue delivers completion. Detached shell output cannot wake
  you. Other long work follows `preflight.sh loop-info runtime-watch`.
- Never edit runtime-owned credentials, sessions, logs, caches, databases or
  `$CODEX_HOME/config.toml`.
- See `adapters/codex/README.md` (Session Command Reference). Command output governs.
