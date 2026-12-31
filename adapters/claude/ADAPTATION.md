# Claude Code Adaptation

## Dispatch model realization

`deep maker`, `deep reviewer`, `deep editor`, and `deep orchestrator` map to
`opus`/xhigh (the shipped deep tier equals the user's runtime mapping, 2026-09-09;
the capacity cascade is `opus -> sonnet`). Registered dispatch can use `fable`
through a sealed `top` profile or a pin when the person names the model or asks for `:top`. Retained `orchestrator` is the balanced mechanical role and maps to
`sonnet`/medium; it is not an alias for the standard+ dispatch-depth-1 conductor. Fast
portable roles map to `sonnet`/medium. (Both follow `CFG_TIER_LIGHT_EFFORT`; the
`balanced` profile's `sonnet`/high is the separate route-bound axis.) The adapter mapper normalizes case,
hyphens, and underscores but accepts no undocumented role aliases.

This adapter preserves the previous Claude Code setting behavior while moving
runtime-specific files out of the common root.

## Worker bootstrap realization (2026-07-16)

The wrapper renders `roles/worker-bootstrap.md` plus one deterministic worker
type before the assignment. A masked profile adds only its attach layer and
selected specialization. Changed files, commands, logs, and findings remain in
the canonical artifact; the child returns only artifact path, verdict, and a
one-line blocker. Registered print-mode workers and session-tidy support use a
fresh `CLAUDE_CONFIG_DIR` with the attach template, linked login and copied user
guard hooks/permissions. Claude reads user rules only from its config home
(`rules/*.md`), so the home also gets read-only copies of the user's rule files. `--disable-slash-commands` removes skills and commands;
`--strict-mcp-config` with an empty MCP configuration excludes connectors.
The normal project/local and managed settings remain, as does the native system
prompt. The resumed owner uses the same options on every turn. This headless
surface differs from Claude's internal custom subagent instruction inheritance.

Official surfaces: [CLI flags](https://code.claude.com/docs/en/cli-reference),
[configuration home and settings](https://code.claude.com/docs/en/settings).

## Native Claude Surfaces

| Claude runtime surface | Adapter source | Projection |
|---|---|---|
| Session bootstrap | `adapters/claude/CLAUDE.md` | `claude_setting/CLAUDE.md` |
| Hook and permission config | `adapters/claude/settings.json` | `claude_setting/settings.json` |
| Harness self-identity | `adapters/claude/settings.json` `env` (blank `AGENT_DISPATCH_CALLER_HARNESS` and other harnesses' session IDs, so inherited values are cleared and Claude's own session ID identifies it), installed through `CLAUDE_MANAGED_ENV_KEYS` | the same `settings.json` |
| Keybindings | `adapters/claude/keybindings.json` | `claude_setting/keybindings.json` |
| Runtime worker wrappers | `adapters/claude/bin/` | `claude_setting/bin` |
| Agents | `adapters/claude/agents/` | `claude_setting/agents` |
| Skills | `adapters/claude/skills/` | `claude_setting/skills` |
| Hooks | `adapters/claude/hooks/` | `claude_setting/hooks` |
| Tools | `adapters/claude/tools/` | `claude_setting/tools` |
| Utilities | `adapters/claude/utilities/` | `claude_setting/utilities` |
| Loops | `adapters/claude/loops/` | `claude_setting/loops` |
| Scaffolds | `adapters/claude/scaffolds/` | `claude_setting/scaffolds` |
| Statusline | `adapters/claude/statusline.sh` | `claude_setting/statusline.sh` |

`~/.claude/*` should point at `claude_setting/*`, not directly at common files.

`adapters/claude/mods/emphasis-color/` is the source of the `hearting-emphasis-color` plugin. It
ships in its own generated marketplace, `hearting-mods` (`adapters/claude/mods-marketplace/`,
copied by `sync-native-plugin.py`, compared by `--check`, which also rejects a link or an unexpected
file there). It is a separate marketplace on purpose: `hearting install --runtime claude --plugin`
registers the `hearting` marketplace (with `hearting-claude`) at a numbered release path, and a
shared name would let that command re-point the mod's marketplace. Hearting does not install or
enable the mod and the session shell does not pass it to Claude: the user runs
`claude plugin marketplace add "${XDG_DATA_HOME:-$HOME/.local/share}/hearting/current/adapters/claude/mods-marketplace"`
and `claude plugin install hearting-emphasis-color@hearting-mods` (the standard standalone install;
with `HARNESS_DATA_ROOT`, that store's `current`; the `current` link, so an update brings the new
release's mod). `claude plugin disable hearting-emphasis-color@hearting-mods` turns it off;
`uninstall` removes only the plugin's own entry (the `hearting-mods` marketplace entry, Claude's cache
and backups stay), and removing the `hearting-mods` marketplace removes every plugin of it,
unrelated to `hearting-claude`. It draws
`**strong**` red through the `ui.render` mod hook and leaves other blocks to the engine. It reaches
every Claude process that reads the same Claude settings (shell window, own terminal, `/bg`,
`claude -p`; another `CLAUDE_CONFIG_DIR` is not reached), not Hearting workers (their own HOME
drops enabled plugins). `plugin.json` has no `version`. The `hearting-claude` conflict check in
`runtime_activation.py` looks at that name only.

## Worklog And Agent Notes Realization

Claude Code currently realizes the portable continuity layer through local paths:

| Portable name | Current Claude realization | Classification |
|---|---|---|
| `<agent-notes-root>` | `<nas-or-home>/notes/` | mutable continuity state |
| `<worklog-board-app>` | `~/.claude/worklog-board/` | external/local app workspace |
| `<worklog-board-app>-wt/` | `~/.claude/worklog-board-wt/` | app worktrees |

The Claude adapter keeps note semantics outside the portable harness. A note
application may register the optional app-neutral `artifact-sink` extension;
the application owns ingestion, routing, scheduling, and UI approval
flows. The adapter must not move or delete existing data during harness
migration.

Keep these out of the harness repo: notes data, worklog local DB/cache, `.env*`,
`.next`, `node_modules`, `.dispatch`, app runtime logs, and worktrees. If the
board app source is later made portable, promote it as a separate app/tool with
its own repo or explicit source directory rather than treating the current
`~/.claude` workspace as adapter source.

## Design Harness Realization

Claude Code realizes the portable design harness through the projected
`claude_setting/tools/design-mcp` tree and Claude MCP registration:

```sh
claude mcp add design --scope user -- node ~/.claude/tools/design-mcp/server.js
cd ~/.claude/tools/design-mcp && npm run smoke
```

The install and every update prepare the packages and the browser it needs
(`tools/design-mcp/README.md`); never run `npm install` in this path, which is a
sealed release.

Portable capability specs refer to this as the runtime design harness. The
Claude adapter owns the concrete MCP command, `~/.claude/tools/design-mcp`
runtime path, and any Claude-specific preview/screenshot/console wiring.

## Memory Realization

Claude `UserPromptSubmit` first runs the portable `mem-recall-inject.sh` bridge.
It emits `hookSpecificOutput.additionalContext` only for bounded active
current-project/global capsule headline-and-ID candidates (maximum two and
600 UTF-8 bytes), never record bodies. The bridge is fail-open but publishes
a same-turn recall-opportunity receipt on a successful probe, including a valid
zero-hit probe. No material change waits on that receipt; when the hook is
missing or failed, `recall` searches and `recall-gate` can record the decision.
Registered workers stay silent. Candidate relevance and full-record adoption remain model
judgments.

There is no automatic distiller (D-78). Claude's built-in file memory is
disabled via the top-level `"autoMemoryEnabled": false` setting in
`adapters/claude/settings.json`. SessionEnd runs no memory command (D-82): it
keeps only the Fleet and herdr state hooks, and an install removes the managed
`mem.py sync` SessionEnd entry an older release registered (user-written
SessionEnd and `mem sync` hooks stay). Memory exchanges in the background after
writes and stale reads (`tools/memory/README.md`). `SessionStart` runs
`mem.py inject --hook`, which also reads the hook JSON on stdin: `source` of
`clear` empties that session's candidate display history (a compaction keeps
it), and the summary's own lines are then counted as shown. Hook
registration lives in `adapters/claude/settings.json`, with concrete hook
scripts under `adapters/claude/hooks/`. `MEM_DISTILL=1` is now only an actor
label in `mem.py` and a Fleet/peer classification; no hook tests it.

## Dispatch And Statusline Realization

Claude Code realizes the portable dispatch contract through headless Claude Code
main sessions and the adapter-owned statusline script. Its CLI supports one-off
model/effort overrides, so dispatch model selection follows the core rule:
main/orchestrator chooses per job and the wrapper only reflects that choice:

- Standard+ dispatch-depth-1 owners run under `utilities/claude-session-supervisor.py`:
  the first print turn uses one generated `--session-id`, exact child batches are
  joined outside the model, and each batch resumes once with `--resume`. The
  wrapper suppresses intermediate `result` rows and exposes only the final result
  to the attempt-specific `.claude.jsonl`. A registered quick/solo dispatch-depth-1 owner uses the same
  supervisor when the probe reports support (an explicit `poll`, `unsupported` or `indeterminate` probe keeps
  the one-shot launch without refusal); non-owner and dispatch-depth-2 one-shot workers keep
  `--no-session-persistence`. Owner corrections (`capability-route.py correct`) are accepted from
  registration; one sent while a turn runs joins the result of its current tool call through the same
  `PostToolUse` hook (`hooks/peer-message-record.py post-tool`, skipped for a subagent's `agent_id`), any
  other goes with the next turn of the same `--resume` session. One sent after the
  owner ended BLOCKED continues the route through a replacement owner (shared `dispatch_replacement`). `--completion-delivery auto` probes both CLI flags;
  forced supervised mode fails before registration, and the checked legacy path
  is reported as `poll-fallback`. Before each supervised turn the bridge writes
  an atomic attempt-scoped delivered-set state and supplies a command-scoped
  `--settings` PreToolUse hook. While the batch is undelivered, only another exact
  same-parent dispatch start is admitted, so a first child does not block its
  siblings; once the receipt is delivered, only exact harvest of delivered open
  rows is admitted. Waits and unrelated tools are denied in both phases, invalid
  state is recovery-only harvest, and normal exit or the exact owner watcher
  removes the state. The watcher reconciles every exact owner exit, including a
  model/auth/limit failure before the owner creates a route child, so a dead
  process cannot leave an `open` row that is absent from Fleet but still parks
  the parent. This extra
  settings object applies only to the spawned command and never edits the user's
  Claude settings.
  Its finite continuation ceiling is derived from the verified owner route's
  node count plus one slot per unique `resume_retry_boundaries` node, never below
  the compatibility floor. A positive `--max-continuations` owner-launch value
  replaces that default; missing or mismatched route evidence stays at the floor.
- Every registered `claude -p` turn (one-shot worker, quick owner, and the
  session-resume supervisor's first and resumed turns) pins its starting
  permission mode from `headless.claude_permission_mode` in
  `dispatch-defaults.yaml` (`--permission-mode` / `CLAUDE_DISPATCH_PERMISSION_MODE`
  per launch): `bypass` (shipped default) appends `--permission-mode
  bypassPermissions`; `allowlist` appends `--permission-mode acceptEdits`.
  Both postures append `--allowedTools` naming the harness utilities under the
  sealed `AGENT_HOME`, read-only git (plus `git add`/`git commit` for an
  owner), the harness test runners, and `Edit(//<worktree>/**)` /
  `Edit(//<artifact-root>/**)`. Root/sudo and
  `permissions.disableBypassPermissionsMode: "disable"` in any settings scope
  (managed, project-local, project, user) demote `bypass` to `allowlist`
  automatically. The wrapper prints and records `permission_mode=`,
  `permission_mode_reason=`, and `permission_inherited_mode=` (the settings
  `defaultMode` the turn would otherwise inherit) so the applied posture is
  ledger evidence, and the proven-fatal `--disallowedTools` deny still applies in both postures
  (`core/OPERATIONS.md §5.10` "Registered headless permission posture").
- Direct registered child completion is selected by the parent runtime, not by
  the child wrapper. An interactive Claude parent's `PostToolUse(Bash)` hook
  identifies the exact owner attempt from the start receipt or the registry row
  bound to the session (never from the command text) and arms one native
  `asyncRewake` hook for it, one waiter per attempt. `Stop` and `SessionStart`
  run the same carrier for every attempt of the session no live hook process
  watches (a lapsed arm, an arm whose process died with a reopened
  conversation, or a fresh row no Bash call armed) and wake once for the first
  due; a conversation reopened in a new process carries the wake once its
  launch-time process is provably gone.
  Since SD-122 v56, a separate `asyncRewake` hook watches an exact steward
  watch armed by `peer-steward.py watch`. The completion hook waits for terminal
  quiescence outside the model and wakes once with an exact receipt (a harvest
  command when one is required); an ordinary Bash call arms nothing unless a
  fresh or re-armable row of this session is waiting, and no Background Bash monitor,
  `dispatch-wait`, progress recap, or periodic re-arm is created. Immediately
  before rendering, the hook re-reads the exact row and its sealed completion
  evidence: every terminal receipt, success or attention, exits two — Claude
  Code wakes an idle session for an `asyncRewake` hook only on exit code 2 and
  holds exit-0 output until the next user interaction (success
  still carries its structured notification on stdout). The person sees none of that text, only
  one line fixed in the hook's registration: `rewakeSummary` (Claude Code's own internal field,
  not in its hooks reference; without it the line is `Stop hook feedback`). It cannot say which
  work, or whether it ended. An install writes it in the declared language (`notice.rewake.*` in
  `tools/i18n/messages.json`), and the next `hearting update` follows a changed one. The
  `PostToolUse` carries no completion; the turn's `Stop` carries any the transcript
  does not show received, and the SessionStart/UserPromptSubmit sweep re-delivers any
  SD-111 pending record at the next prompt as the durable backstop (the one way a turn
  Esc cut or an API error ended is made up). The runner holds a completion only for a Hearting
  shell resting with an empty input, which injects it; anywhere else the record stays
  pending for `Stop` and the next prompt. Registered Claude
  owners keep one `--input-format stream-json` process for the route and submit
  each non-terminal joined receipt immediately. When the current rows and exact
  sealed markers prove every declared terminal node complete, the supervisor
  skips the redundant final owner turn and closes the process before terminal
  row reconciliation. An explicit `--claude-command` keeps the checked historical
  `--session-id`/`--resume` per-turn fallback. Monotonic control rows measure every
  turn, join, and terminal teardown without exposing model text. Both paths work
  for either a Claude or Codex child. A Codex parent
  that launches a Claude child uses the checked `codex-managed-gateway` only
  when that parent was created through the explicit managed entry; its
  completion sidecar is control-only and never becomes a Claude or Codex
  approval client. The selector preserves the actual Codex caller independently
  of the chosen Claude owner. A new unmanaged interactive Codex parent then
  fails with `managed-entry-required` before registry mutation or spawn instead
  of entering model-owned polling. Only a human using the low-level wrapper may
  explicitly authorize bounded poll recovery; portable owner/model routes
  cannot select that override.
- A route-bound headless job carries a sealed `model_profile` independently of
  its behavioral `model_role`. The wrapper resolves `deep`, `balanced-deep`,
  `light`, or `mini` through the complete user `agent-config/models.conf` when
  valid and the complete shipped `config/models.conf` otherwise; it rejects caller replacement
  with a trailing concrete model/effort and rejects `mini` for substantive
  registered dispatch-depth-1/2 work. A `_kernel/owner` may therefore be profile-only and
  never needs a stage `worker_mode`. Non-route jobs retain explicit role or
  concrete-model selection. Headless inheritance is rejected because it cannot
  prove that a config-declared interactive-main-only model will not leak into a
  worker; the shipped list names `fable`, so a headless Fable launch is refused.
- Dispatch prompts and jobs.log rows must spell out capability, mode, QA,
  intensity, depth, parent slug/session, worker type, model role/profile,
  profile tier/granularity, owner capability, and owner harness. Route-declared
  parallel groups are bounded 2–4-way atomic batches with sealed perspective and
  leg indexes; cross-harness means at least two realized harness families, with
  typed reduced-independence reporting when auto-selected fallback is allowed.
  Cross-harness launches from Codex pass `CODEX_THREAD_ID` through `parent_sid`,
  so fleet can render the Claude worker under the Codex orchestrator instead of
  as an orphan.
- `utilities/dispatch-liveness.sh` first inspects the exact wrapper JSONL for a
  final Claude `result` envelope, then uses process identity and legacy Claude
  session transcript mtimes as lower-precedence liveness evidence.
- `dispatch-chain` supplies a provisional lifecycle, then the Claude wrapper
  rechecks its actual scope before attempt registration. A transient wrapper
  promotes `detached` to `foreground-scoped`, remains alive with `claude -p`,
  and forwards termination signals. Wrapper output and the exact jobs row record
  requested/effective lifecycle, reselection result, and bounded namespace
  evidence. Outside that scope it keeps `detached`; the explicit
  long-lived-namespace override also remains detached.
- A dispatch-depth-2 claim resolves one live exact dispatch-depth-1 owner and
  seals its `parent_attempt_id`. The row stays registered-only until a blocked
  parent-death-safe fence has a complete PID/start/namespace/leader-PGID
  identity; publication and `launch_claimed=1` share the jobs lock, and the
  fence records `launch_started=1` immediately before exec. Parent identity is
  rechecked before fence release. Foreground fences retain parent-death
  coupling, procfs-incomplete group scans fail closed, and teardown signals
  only a current exact group leader; retries with the same slug are never
  targeted.

- **SD-110 session-resume supervisor call site.** `attempt_stage_advance` runs
  in `claude-session-supervisor.py` immediately before the existing
  `terminal_route_completion` decision, once per just-joined route-bound
  child. Behind `--enable-stage-advance` (off by default), it derives
  `parked`/`running-turn` from the same owned/open-children predicate the
  supervisor already computes, calls `coordinate_stage_advance` with
  `RealStageAdvanceServices`, and never lets a refusal — typed or an
  unexpected exception — propagate past a `dispatch.supervisor.stage-advance`
  or `-refused` canary event. With the flag off, or on any refusal, delivery
  is byte-identical to pre-SD-110. Eligibility negotiation
  (`receipt_schema_negotiated`) and delivery negotiation
  (`receipt_with_stage_advance`'s `negotiated`) are the same
  `--enable-stage-advance` boolean, not two independently toggled ones: the
  durable `stage_advance_record_v1` this function returns for an
  `outcome == "advanced"` boundary is fed straight into
  `receipt_with_stage_advance` before the join receipt is used for the next
  resume, so an advance the model is never told about cannot occur. That
  attachment call is a no-op unless both an actual advance happened and the
  same flag is on, so the ordinary v1/v2 delivery path stays untouched at
  every other boundary and refusal.

Codex and future adapters should preserve the dispatch invariant, but must map
it onto their own thread/subagent/session/status surfaces instead of copying the
Claude statusline or `claude -p` process model.

## Compatibility Realizations

These surfaces are still consumed by Claude Code directly, but their runtime
paths now point at adapter-owned realization files instead of the common root:

| Surface | Current projection | Why compatibility realization is allowed for now | Required split |
|---|---|---|---|
| Skills | `claude_setting/skills -> ../adapters/claude/skills` | Adapter-owned concrete Claude Skill files preserve old behavior while portable specs grow under `capabilities/` | Continue splitting semantics into `capabilities/<name>.md`; keep Claude frontmatter and runtime wording here |
| Hooks | `claude_setting/hooks -> ../adapters/claude/hooks` | Adapter-owned concrete hook projection files preserve current Claude behavior; `core/HOOKS.md` names the invariant layer | Continue splitting Claude payload handling from portable invariant checks as non-Claude adapters implement equivalents |
| Utilities | `claude_setting/utilities -> ../adapters/claude/utilities -> ../../utilities` (whole-layer symlink) | No Claude-only utility files; `agent-worklog-state.sh` local paths come from runtime `settings.json` env (`AGENT_NOTES_ROOT`/`CAIRN_APP`/`CAIRN_WT`; legacy `WORKLOG_BOARD_*` read fallback) | None — a future Claude-only utility delta requires deliberately reintroducing the per-file layer plus an exemptions row |
| Tools | `claude_setting/tools -> ../adapters/claude/tools` | Adapter-owned concrete tool files preserve current Claude helper behavior while tool semantics are split | Isolate Claude session adapters under adapter or tool plugin |
| Loops | `claude_setting/loops -> ../adapters/claude/loops` | Adapter-owned concrete loop files preserve current Claude drill/oncall/study behavior | Split runtime-coupled loop invocation if non-Claude adapters need native loop runners |
| Scaffolds | `claude_setting/scaffolds -> ../adapters/claude/scaffolds` | Adapter-owned concrete scaffold files preserve current Claude design/template behavior | Move Claude-only scaffold assumptions into adapter-native files when found; keep portable scaffold intent in common docs |

Direct symlink passthrough from adapter-owned runtime surfaces back into the
common root is a temporary migration state, not the final adapter shape.

Agent files have completed the first split: portable role meaning is summarized
in `roles/README.md`, while Claude Agent frontmatter, tool lists, and concrete
model mapping live in `adapters/claude/agents/`.

Capability files have started the same split: portable capability meaning lives
in `capabilities/README.md` and `capabilities/<name>.md`, while Claude Skill
mechanics live as concrete adapter projection files under
`adapters/claude/skills/<name>/SKILL.md`. The current projection intentionally
preserves previous Claude behavior; future edits should move invariant meaning
to `capabilities/` first, then adjust the Claude Skill wording here.

Claude has no separate mode projection: dispatch reads unit bodies from the
portable catalog `roles/units/` directly. `roles/MODES.md` classifies which units are portable,
tool-contract-bound, or adapter-coupled.

`fleet-interaction-state.py` is the Claude-native payload wrapper for the
portable interaction-wait invariant. `PermissionRequest(*)` publishes a permission marker, and `PreToolUse(AskUserQuestion)`
publishes a decision marker only when the native question goes through (see below);
`PostToolUse(*)`, `PostToolUseFailure(*)`, `UserPromptSubmit`, `Stop`, and
`SessionEnd` clear only the exact session. The hook stores no question,
choices, command, arguments, reason, model output, or tool payload, emits no
stdout, and is a no-op for registered workers and native subagents. Herdr's
separate hook remains optional corroboration and is not edited.

`native-question-redirect.py` is `PreToolUse(AskUserQuestion)` (it replaces the plain
decision-marker entry) and carries the three outcomes of `utilities/native_question_redirect.py`.
Registered: each question of the call (text, choices, a label ending `(권장)`/`(Recommended)` as
the recommendation, secrecy) becomes this session's Hearting question, or is the same question
already open, whatever else the session waits on; the new ones are written at once and the
native call is refused with one short line (the ids in the call's order, "end your turn"). A
`multiSelect` question keeps its choices as one where several may be chosen (`multi`, 12-11); a
`preview` question is written as a text question listing its options. Pass:
registration failed before any write (a question it cannot carry, no seat, a failed write, the
5 s budget inside the hook's 10 s) and no same question was read for any of them; the whole
native call runs with the decision marker above (a marker that cannot be written does not hold
it back), and the same call again is decided anew. Unknown (the question storage cannot be
read, a lost write result cannot be read back, or some questions are open and another cannot be
registered): the call is refused with that reason once; in the last case the line names the open
ids and asks only the others again. A registered worker or
native subagent runs the native question as before. A hook the harness times out or that dies
lets the native question open (outside Hearting's control). A registered frame question is answered on the question board. Codex has no
`PostToolUseFailure` event; its `PostToolUse` also runs after a Bash command that
exits non-zero (https://learn.chatgpt.com/docs/hooks#posttooluse) and carries the
same wait clear and index-lock hint there, so the adaptation boundary keeps the
event name itself as an explicit exception.

Utility scripts are one whole-layer link: `claude_setting/utilities`
points at `adapters/claude/utilities`, which is itself ONE symlink to the shared
`utilities/` layer. Every shared utility — including a newly added file — resolves
for Claude with zero per-file mirror work; there are no per-file Claude deltas.
Runtime-local worklog discovery paths live in runtime `settings.json` env
(`AGENT_NOTES_ROOT`, `CAIRN_APP`, `CAIRN_WT`; legacy `WORKLOG_BOARD_*` read fallback), not in script copies.

Scaffold assets now follow the same concrete projection pattern:
`claude_setting/scaffolds` points at `adapters/claude/scaffolds/`, whose files
are adapter-owned copies of the current shared `scaffolds/` assets. This keeps
Claude-facing scaffold paths stable while future edits can split portable
template intent from runtime-specific integration.

Loop helpers now follow the same concrete projection pattern:
`claude_setting/loops` points at `adapters/claude/loops/`, whose files are
adapter-owned copies of the current shared `loops/` helpers. This keeps current
Claude loop entry points available without treating the common root as the
runtime projection.

Tooling now follows the same concrete projection pattern:
`claude_setting/tools` points at `adapters/claude/tools/`, whose files are
adapter-owned copies of the current shared `tools/` helpers, excluding local
cache artifacts such as `__pycache__`. This keeps current Claude helper paths
available while future edits can split portable tool logic from runtime-specific
session integration.

The first-level Claude adapter support surfaces above no longer use symlink
passthrough entries back into the common root. `claude_setting/` remains the
runtime projection layer and should continue to point at `adapters/claude/*`.

## Route Presence Gate (2026-10-02)

Ordinary edits and commits in the current Git worktree pass without a route;
the historical /tmp exemption also remains. Turn hooks record real /tmp Git
projects independently of the refusal gate.

`settings.json` `PreToolUse` on `Edit|Write|MultiEdit|NotebookEdit|Bash` runs
`hooks/route-presence-gate.py`, which calls the shared
`utilities/route_presence_gate.py` (`core/HOOKS.md`). A refusal is exit 2 with
the one-line compose instruction on stderr. The payload `session_id` is the
transcript session id, the same value Claude exports to Bash as
`CLAUDE_CODE_SESSION_ID`, which the route-chain writer records when the session
runs `compose`; the gate reads both. Every `Bash` call starts the hook, which
returns at once unless the command is a plain `git commit` or long-run launch.

The native plugin channel (`plugin-marketplace/`) does not carry this hook: it
is a self-contained copy without `utilities/` or `capability-route.py`, so a
session there could never satisfy the gate. `HEARTING_ROUTE_GATE=off` (for
example in `settings.json` `env`) turns the gate off.

## Automatic Change Record (2026-11-03)

`settings.json` `UserPromptSubmit` runs `hooks/turn-change-record.py start` and
`Stop` runs `hooks/turn-change-record.py end`; both start the detached shared
step `utilities/turn_change_record.py` with the payload `session_id` and `cwd`
and return silently (`core/HOOKS.md`). Claude runs no `Stop` after a user
interrupt, so an interrupted turn is not compared: the hooks reference says
`Stop` "Does not run if the stoppage occurred due to a user interrupt", lists
no interrupt event, and a cancelled running tool fires no `PostToolUseFailure`
(https://code.claude.com/docs/en/hooks#stop, #posttoolusefailure; checked
2026-11-11). This is a runtime limit (PG-36); Codex (`Interrupt`) and OpenCode
(`session.execution.interrupted`) record such a turn. The native plugin channel
does not carry it, for the gate's reason above.

## Model Mapping

Claude Code maps portable roles as follows:

| Portable role | Claude mapping |
|---|---|
| `fast reviewer` | `sonnet` |
| `fast fact-checker` | `sonnet` |
| `fast writer` | `sonnet` |
| `fast implementer` | `sonnet` |
| `deep reviewer` | `opus` |
| `deep maker` | `opus` |
| `external adversary` | a different reviewer, engine or harness, proven by the adapter (`CONVENTIONS §1`) |
| `orchestrator` | `sonnet` unless a task explicitly requires deep judgment |

Concrete model names belong here and in Claude-native files only.

## Role Profile Frontmatter Mapping

Behavior personas live in the portable unit catalog `roles/units/` and carry
portable role names only — they have no Claude `model:` frontmatter. The
hand-written `memory-scout` helper was retired on 2026-11-28: `adapters/claude/agents/` holds only the generated depth names
(`light`, `balanced`, `deep`, `general-purpose`). A call naming `memory-scout` starts a
light `general/explore` unit route only under the next section's conditions (a person's
session, nothing defines that name, no other hook or rule decides the call, a hook on every tool
aside); a definition
the user kept under that name, in any YAML form, runs natively. A spawn
that names none of them resolves its model through the native-subagent default below.

## A Native Subagent Call Becomes a Unit Route (H1)

The same `Agent|Task` registration runs `hooks/subagent-model-default.sh --redirect` (timeout
180 s). The model policy below decides first; a call it lets through goes to
`utilities/native_subagent_redirect.py`, which decides once, before anything is registered, whether
Hearting takes it (`capabilities/unit.md`, A native subagent call). Once the start receipt holds it
(running, waiting for a free worker, or ended) the native call is refused with the route's line; Claude
shows it to the model after `PreToolUse:Agent hook error:`. Certain means: the definition Claude picks for
the name is Hearting's shipped one apart from the rendered `model`/`effort`/profile lines, or a built-in (a
project `.claude/agents/` file, found walking up from the working directory, wins over the user's,
https://code.claude.com/docs/en/sub-agents#choose-the-subagent-scope; any other file whose frontmatter
names it, in any YAML form, counts); no other `PreToolUse` hook matches `Agent`/`Task` in the user,
project, local or managed settings or an installed plugin (a group on every tool, with no matcher, an
empty one or `*`, does not count unless a handler's own `if` names the tool or cannot be read as one tool
name), because matching hooks run in parallel
(https://code.claude.com/docs/en/hooks#hook-handler-fields), and Hearting's own command, compared exactly,
is registered once; no deny/ask rule names `Agent`/`Task`, because those apply whatever a hook returns
(https://code.claude.com/docs/en/permissions#precedence-among-rules-hooks-and-mods); and the `claude`
process that runs the hook (read from `/proc`) was started without `--settings`, `--agents`, `--add-dir`,
`--plugin-dir`, `--setting-sources` or a tool rule. Skill or subagent frontmatter hooks and server-managed
settings are not visible to the hook; the hook reads what it can, and a host without `/proc` keeps every
call native. A call naming a `model` is taken the same way when a searched grade of the selected model
config runs that model (deep, balanced-deep, balanced, light, then mini as light; `top` never searched; the
name's own grade when it already runs it) and stays native otherwise, the model policy below still refusing
a main-session-only model first. One script holds the policy and the redirect because how two hooks on one matcher combine a
deny with an `updatedInput` was not verified. A call queued behind a full worker slot (`Queued as …`) starts from the runtime's capacity resume after the
session's turn ended; `dispatch-owner-rewake.py` arms on the attempts that exist at that turn's end, so an
idle session gets the answer with its next turn (measured: the queued worker ran about two minutes after the
line, the answer came with the next prompt). When Hearting does not take the call, nothing is printed by
that step and the model default below applies as before. A session opened before this registration keeps
the old line (no `--redirect`, 15 s) and redirects nothing until Claude's settings watcher reloads the hook
settings. Measured in isolated TUIs (`harness_behavior_cases_subagent_redirect.py`): the hook sees `Agent`
with `description`, `prompt`, `subagent_type`; a hook that exits 1, is killed, prints garbage or runs past
its timeout lets the native call run; exit 2 blocks it (the redirect always exits 0).
A supervised owner's call (K) is judged the same way in its masked home, and only when the hook proves the
owner from its registry row (Claude, owner, detached, live), its current route (`resolve_owner_route_lifecycle`:
the launch route until a child adopts a continuation; an owner with no route binding has none to adopt) and the
Claude session its supervisor bound to that attempt
(`dispatch_owner_input.bound_input_thread`, not the attempt log); a route sealing a native stage fallback, a leg
that would launch foreground-scoped, and a stage, review or sub-session worker keep the call native. The owner launch's own command line layers count
only if they decide the call: its `--settings` is exactly the park hook (`registered-parent-park.py`), outside the
terminal cleanup in which alone it refuses (read with the hook's own `load_active_cleanup_scope`); each `--add-dir`
folder is absolute and holds no `.claude`; `--allowedTools`/`--disallowedTools` hold plain rules naming neither
`Agent` nor `Task`. The start runs in the owner's environment (the leg hangs below it). Its line gives the wait in
the form the launch's allow list names (`parent_next_directive.worker_utility`, which `_allowlist_rules` uses too),
and the call stays native unless that rule is on the launch, the launch's mode and the payload's `permission_mode`
are the same `bypassPermissions` or `acceptEdits`, no deny or ask rule whose tool name or tool-name glob takes Bash
is in the launch or a settings file the hook reads, and no `PreToolUse` hook names or patterns Bash (hooks on every
tool are not counted; Hearting's own pass a worker). The wait's running receipt gives the same string again
(`work_start`, a leg a Claude worker started) and its window (540 s) ends inside the Bash call's default 600 s.

## Native Subagent Default Model (2026-07-23)

Native Claude subagent spawns (Agent/Task tool) no longer silently inherit the
interactive session model. `adapters/claude/settings.json` registers
`hooks/subagent-model-default.sh` on PreToolUse matcher `Agent|Task`; when the
spawn carries no model decision of its own, the hook re-emits the full
`tool_input` with a `model` field added via the PreToolUse `updatedInput`
output. The injected value derives from `adapters/claude/config/models.conf`
(`CFG_NATIVE_SUBAGENT` names a tier; the tier resolves through
`CFG_TIER_<TIER>_MODEL`), so no concrete model ID lives in the hook.

The generated definitions pin model and effort, and the hook leaves a pin alone,
so activation renders them with the shared `utilities/native_agents.py` from the
`models.conf` the Claude home selects: a render equal to the shipped file stays a
symlink, a differing one is written as an activation-owned regular file, and a
definition whose model is main-session-only in that config is not projected. The
hook still decides unpinned spawns and denies main-only models. Keep your own
agents under other names.

A registered worker's config home (`tools/profile/build-home.py`) gets the
`light`, `balanced` and `deep` definitions as regular files under its
`agents/`, rendered by the same renderer from the `models.conf` the user's home
selects, so a worker that names one of them runs that tier (a main-session-only
model gets no file). `general-purpose` and `memory-scout` are not placed: a
worker spawn that names no agent keeps the built-in, and the spawn hook still
sends such a spawn from a worker to `light` (see above). A definition that cannot
be placed (an existing file, link or folder on its path, an unwritable `agents/`)
is skipped without touching what is there; the worker still starts. A profile declaration's
`expose.agents` picks a subset of the three. Measured with
`utilities/harness_behavior_scenarios.py --scenario subagent-model`: the worker
session's start record lists the three, and each named spawn asks for its
definition's model.

An explicit eligible per-invocation model or eligible agent-definition pin is
preserved. A config-declared interactive-main-only model, explicit `inherit`,
fork inheritance, or a missing eligibility policy returns a typed PreToolUse
deny before spawn. Malformed or non-Agent payloads remain silent because they
do not identify an actionable native-worker launch.

Rejected realization — global `CLAUDE_CODE_SUBAGENT_MODEL` env: the official
subagent model precedence is per-invocation `model` param > definition
frontmatter > `CLAUDE_CODE_SUBAGENT_MODEL` > session model (official subagents
doc, "Choose a model", rechecked 2026-11-15 against the docs and an installed
2.1.325). Before v2.1.251 the env var overrode the other two; since then it is
only a default for subagents nothing else names, and it forces a model only
together with `CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1` (v2.1.257+), which also drops
definition pins and per-call models. A frontmatter `inherit` value is treated as
unset (v2.1.196). The original rejection reason (the env hard-overrides the
`memory-scout` pin) therefore no longer holds for the plain variable. The
rejection stands anyway: one global model cannot give each call its own tier, and
the PreToolUse injection sits at the per-invocation level, yielding to
frontmatter pins through its own skip logic.

Runtime limits: the Agent tool input has an optional per-invocation `effort`
field (v2.1.292+; not for forks; it overrides the definition's `effort`, and
`CLAUDE_CODE_EFFORT_LEVEL` overrides both), and a global default exists too
(`CLAUDE_CODE_SUBAGENT_EFFORT`, seen in the installed 2.1.325). Both were
rechecked 2026-11-15. This hook still controls the model tier only; it injects
no effort, and a definition pin remains how a named type fixes its effort.
`CLAUDE_NATIVE_SUBAGENT_MODEL=<eligible-alias>`
forces a different injected model at runtime; `inherit` and main-only aliases
are rejected without touching config.

## Reproduction Contract

The following runtime paths must continue to work:

```text
~/.claude/CLAUDE.md
~/.claude/README.md
~/.claude/settings.json
~/.claude/keybindings.json
~/.claude/statusline.sh
~/.claude/skills/
~/.claude/agents/
~/.claude/hooks/
~/.claude/tools/
~/.claude/utilities/
```

If a future split changes any target path, update `claude_setting/` first and
verify through the runtime path above.

## Canonical artifact and cleanup boundary (2026-07-14)

- **Runtime support:** official Claude worktree documentation says changed
  worktrees require retention/cleanup handling, and noninteractive
  `-p --worktree` sessions are not automatically cleaned. `--add-dir` is the
  native scoped path surface.
- **Adapter realization:** the wrapper resolves the primary checkout's artifact
  root, injects `AGENT_ARTIFACT_ROOT`, and passes that one path through
  `--add-dir`. Shared guards reject worker-local artifact writes.
- **Parity gap/fallback:** SessionEnd cannot prove merge or push and never
  deletes worktrees. The runtime removes finished ones daily
  (`core/OPERATIONS.md §5.10`); `bin/worktree-cleanup.sh` checks or removes one
  on request.

## SD-62 direct headless delegation — realized

Claude conductors launch checked same- or cross-harness dispatch-depth-2 headless
adapters directly. The immutable v3 route binds the checked tuple and stable
attempt identity; register/start are atomically claimed in the canonical
registry. The launch broker is retired and removed; historical v1/v2 broker
routes are read-only.

## Stage-session capacity contract (2026-08-06)

- **Runtime support:** Claude Code exposes native `PreCompact` and `PostCompact`
  hooks and native subagents.
- **Adapter realization:** the wrapper records the portable sub-session identity,
  phase brief, exact fixed files, expected round trips, ledger, and
  `stage_authority=0`. Edit hooks enforce the ledger/file fence; compact hooks
  flush and re-read it. The dispatch-depth-1 owner aggregates all PASS/quiescent attempts
  into the route node's one marker.
- **Parity boundary:** a native Claude helper is allowed only inside its parent
  slice, returns a bounded summary, mutates serially, and never owns the stage
  gate. The registered-headless chain remains the checked fallback.

## Execution access request

`dispatch-headless.py --execution-access-file <execution_access_v1.json>` (or
`AGENT_DISPATCH_EXECUTION_ACCESS_FILE`) projects validated writable roots as
repeated `--add-dir` on both the direct CLI and session-supervisor builders.
That is current tool visibility, graded `tool-permission`; it is not an OS
filesystem boundary. Current network enforcement is `none`, so `any` network
requests are recorded `granted-unenforced` and `os-sandbox` requests are typed
refusals. Depth-1 Claude owners and units use the network available in their
launch environment under the existing tool permissions. The adapter does not
auto-select `bypassPermissions`, disable a sandbox, or edit user settings to
satisfy access. Claude `sandbox.*` wiring,
dependency fail-closed policy, and owner-to-worker propagation remain
unimplemented follow-up work.

## Runtime compaction tidy

- **Runtime surface:** the existing PreCompact/PostCompact hooks observe native compaction.
- **Adapter realization:** the shared hook records the exact native session's compaction boundary only; it adds no card instructions, card or memory request, clear, or automatic continuation. PreCompact adds at most one line asking for the summary in the declared non-English language, when there is one. Registered worker stage-ledger handling remains separate.
- **Fallback:** missing native identity leaves observation unverified without blocking native compaction. Manual `정리만` / `--no-clear` saves the card and queues memory work while retaining the conversation. It does not shrink context or prevent native automatic compaction.

## Idle tidy

- **Runtime support:** the Stop payload carries the main session id and transcript path; the existing latest-request reader returns input plus cache creation/read tokens for that exact session.
- **Adapter realization:** the shared observer uses the configured last-activity wait and token threshold. The existing memory helper writes an external card from the original transcript and prior card, then the guarded exact-session writer sends `/compact` once when the pane is idle, its input is empty and no question or confirmation is open. The session and readable conversation remain; the main session receives no card-writing request, clear or continuation prompt.
- **Cache evidence:** the installed `opus[1m]` model name does not expose the actual request cache policy. No cache expiry is inferred from it; current Stop payloads do not carry a verified expiry, so the configured idle wait is used.

## Parent authority and peer transport

Parent-only route actions use the shared current `effective_parent`. A readable handover chain grants them to its last confirmed recipient; an unreadable one grants them to nobody until it can be read (`handover-unreadable`). Claude PTY and first-input delivery reserve a pending claim, repeat the native pane and draft checks, then mark it unverified immediately before `herdr prompt`. Hook context follows the same boundary immediately before output flush. A write already marked unverified is not sent again.

## Resume and model fallback

- **Resume:** a registered owner keeps one Claude session. Its first turn starts `claude -p --session-id <id>`; later turns run in the same stream-json process or as `claude -p --resume <id>` (`resume-process`), and a supervisor restarted during a resource wait resumes the session id saved in its phase state (`utilities/claude-session-supervisor.py`: `claude_command`, `saved_session`). Codex and OpenCode realize this differently (their ADAPTATION.md).
- **Model fallback:** Hearting does not pass Claude's native `--fallback-model` (offered by Claude Code 2.1.317). A dispatched stage that dies of capacity gets the one shared SD-59 retry on the next model of `CFG_TIER_DEEP_FAILOVER_CASCADE` in `config/models.conf` (`utilities/stage-dispatch-fallback.py`: `capacity_retry`); a `top` stage takes no cascade step there.
