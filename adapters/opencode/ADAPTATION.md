# OpenCode Adaptation

This adapter maps the common agent harness onto OpenCode. It targets harness
parity on OpenCode, not Claude surface parity.

OpenCode has a richer native surface than an instruction-only runtime: it
ships native commands, skills, agents, MCP, and a JS/TS plugin hook system.
This adapter prefers those native surfaces first, then adds shell preflight
wrappers only for harness-specific signals that OpenCode does not expose
directly. Claude files are implementation references, not files to port
wholesale.

## Canonical artifact and cleanup boundary (2026-07-14)

- **Runtime support:** official OpenCode agent/permission documentation exposes
  scoped `permission.external_directory` rules, and plugin lifecycle events
  expose session state but not Git merge/push completion.
- **Adapter realization:** dispatch injects `AGENT_ARTIFACT_ROOT` and merges
  exact canonical-root allow patterns into `OPENCODE_CONFIG_CONTENT` while
  preserving other settings. Shared guards reject worker-local artifact writes.
- **Parity gap/fallback:** `session.idle` never deletes worktrees. Main uses
  `preflight.sh worktree-cleanup` after integrated verification and push.

## Worker bootstrap realization (2026-07-16)

The OpenCode wrapper now renders the portable minimal kernel plus one worker
type around both generated and custom assignments. It does not add the full
main bootstrap or return a prose report; details stay in the artifact and the
terminal envelope is three lines. New launches use a role home with the small
global attach template and retained provider settings, login, guard plugins and
permission rules. Hearting main-bootstrap instruction entries are removed from
the copied config, and unrelated skills are hidden with native skill permission
rules. Claude global prompt/skill compatibility is disabled. Project instructions
and managed policy remain runtime-owned input, rather than a universal masking
claim. [Native rules](https://opencode.ai/docs/rules/),
[skill permissions](https://opencode.ai/docs/skills/).

## Design Principle

Start from the portable invariant in `core/`, then map it onto OpenCode-native
features where they exist. Use OpenCode-native surfaces first for instructions,
commands, skills, agents, model/session/context management, approvals, MCP,
and plugin hooks. Add adapter wrappers only for harness-specific signals that
OpenCode does not provide directly.

Keep the workflow/capability meaning canonical, describe OpenCode artifact
layout and config surfaces as adapter data, prove the runtime discovers
adapter-owned artifacts before claiming support, and fail closed when a
runtime feature is undocumented or missing.

## Investigated OpenCode Native Surfaces

V2 contracts
are compared against official V2 CLI, config, permissions, providers, API,
Promise plugin, and CLI plugin documentation plus the pinned
`anomalyco/opencode@v2.0.32` implementation. This source inspection is not
native installed-runtime execution; the 2.0.32 service, guard, and resume
results remain a supervisor verification item.

| OpenCode runtime surface | Native? | Adapter source / projection |
|---|---|---|
| `run` CLI and model syntax | yes | V1 uses `--dir` / `--variant`; V2 uses process cwd, `--format json`, and `provider/model#variant`; `--pure` is V1-only |
| Background service and session environment | yes | V2 local clients discover the shared service, which owns sessions, credentials, config, permissions, and tools; `run` forwards its environment to the exact session |
| Session persistence and event observation | yes | V1 session/message tables remain supported; V2 uses `session_v2` and ordered `session_message.seq`; Hearting reads exact sids through bounded read-only queries and preserves unknown on ambiguity |
| Credential store | yes | CLI version selects V1/V2 behavior independently of database schema; V1 reads legacy auth.json, while V2 reads active opencode OAuth for Go usage first, then an opencode-go key only if OAuth is absent, and legacy auth as the final compatibility tier. Rejected active credentials do not fall through. Reads are bounded/read-only; worker homes never link or copy opencode.db |
| Project config (`opencode.json` / `opencode.jsonc` / `.opencode/opencode.json`) | yes | user-owned; adapter merges `skills.paths`, and the bootstrap `instructions` entry only when the config-home `AGENTS.md` auto-load is absent |
| Global config (`~/.config/opencode/opencode.json`) | yes | user-owned; adapter documents projection entries |
| Bootstrap auto-load (`<config-home>/AGENTS.md`) | yes | `adapters/opencode/AGENTS.md`, linked by `harness runtime activate`; the single bootstrap carrier (`core/ADAPTATION.md §6.1`). OpenCode has no user-owned global rule file, so when the user keeps Claude user rules (`$CLAUDE_CONFIG_DIR/rules/*.md`, default `~/.claude/rules`), activation writes this file as those rules in one marked block followed by the bootstrap (`tools/install/user_rules.py`); a v1 worker home lists the same block as an instruction file. On by default; `opencode: off` on its own line under `user_rules:` in `~/.config/hearting/dispatch-defaults.yaml` stops it, and the next install, update, or refresh restores the plain link |
| Instruction files (`instructions` array in config) | yes | user-owned; carries `adapters/opencode/AGENTS.md` through `opencode_setting/AGENTS.md` only as the fallback carrier when the auto-load link is absent — never alongside it |
| Commands (`.opencode/command/<name>.md` or `.opencode/commands/<name>.md`) | yes | `adapters/opencode/commands/<name>.md` generated from `capabilities/` |
| Skills (`.opencode/skill/<name>/SKILL.md` or `.opencode/skills/<name>/SKILL.md`) | yes | `adapters/opencode/skills/<name>/SKILL.md` generated from `capabilities/` |
| External skill autoload (`~/.claude/skills/<name>/SKILL.md`, `~/.agents/skills/<name>/SKILL.md`) | yes (compat) | not relied on; adapter must generate its own skills, not depend on Claude skill autoload |
| Agents (`.opencode/agent/<name>.md` or `.opencode/agents/<name>.md`) | yes | `adapters/opencode/agents/<name>/<name>.md` generated by `adapters/opencode/bin/sync-native-agents.py` from the `CFG_NATIVE_AGENT_CATALOG` depth names (`light`, `balanced`, `deep`, `general-purpose`), with `mode: subagent`; activation renders them with the shared `utilities/native_agents.py` from the `models.conf` the runtime home selects |
| Server plugin hooks | yes | V1 returned hook map at `plugins/hearting-guards.js`; V2 Promise setup at `plugins/hearting-guards/index.ts` ports tool, shell, session, and event hooks |
| Permission model | versioned | V1 uses `permission` tool maps; V2 uses ordered `permissions` and policy rules. `dispatch-headless.py` translates the existing scoped grant into V2 actions |
| Permission contract wrapper | yes | `adapters/opencode/bin/preflight.sh permissions` reports native permission surfaces and rejects Claude `allowedTools` as a portable contract |
| MCP servers (`mcp` config: local/remote) | yes | `adapters/opencode/bin/preflight.sh mcp` reports native MCP surfaces and rejects Claude `settings.json` MCP payloads as a portable contract |
| Model selection (`model`, per-agent `model`, variant) | yes | `adapters/opencode/bin/role-map.sh` resolves portable roles; V2 provider/model suffix syntax and scoped eligibility are normalized by `utilities/opencode_runtime.py` |
| Statusline / footer | V2 TUI slot | TUI footer is native; outside the session shell the `prompt.footer.status` slot shows the answer wait, open route and waiting tidy result (`tui/hearting-route-status.tsx`); no user shell statusline script |
| Shell hooks (Claude-style `settings.json` hook events) | no | harness guards run as explicit preflight wrappers |

## Native Skill, Command, And Agent Surface Debt

OpenCode has native skill, command, and agent surfaces. This adapter now
materializes native Skills from `capabilities/*.md` and native Agents from
`roles/README.md`, plus native Commands from `capabilities/*.md`. Current
support still runs through explicit preflight wrappers for guard and
tool-contract reporting.

Activation renders the native agents with the shared `utilities/native_agents.py` from
the `models.conf` the OpenCode home selects: a render equal to the shipped file stays a
symlink, a differing one is written as an activation-owned regular file, and an agent
whose model is main-session-only in that config gets no file. Keep your own agents
under other names.

Registered workers reach the `light`, `balanced` and `deep` agents by name. A V2
worker's shared service owns config, so it reads the agents the user's home
already holds (measured on OpenCode 2.0.32 with `subagent-model`: each named
spawn asked for its file's model). A V1 worker reads only its own config home,
so `tools/profile/build-home.py` writes the three there as regular files from
the same renderer and selected `models.conf` (structural test only; no V1
binary was run). `general-purpose` is not added to a V1 worker home.

Sub-agent role default (PG-13, limit). OpenCode gives a subagent with no
configured model the parent session's model, and its `subagent` tool takes no
model (https://opencode.ai/docs/agents/, https://opencode.ai/docs/tools/).
Hearting's catalog agents carry their model in the file; the built-in `general`
and `explore` keep the parent's model. The only places a plugin can give them a
model, the V2 `ctx.agent.transform` and the V1 `config` hook, apply to the whole
process, and the plugin cannot see the parent session's actual model there: the
`model` in the config files is not it when the run selects another one
(`--model`), and a built-in pinned to the file's provider then fails with
`Model unavailable` where inheriting worked (measured on OpenCode 2.0.32).

Before adding or changing OpenCode-native skills, commands, or agents:

1. Use `capabilities/<name>.md` and `roles/` as source, not
   `skills/<name>/SKILL.md` or `adapters/claude/skills/`.
2. Generate or maintain concrete adapter-owned output under an explicit
   OpenCode adapter path, for example `adapters/opencode/skills/<name>/SKILL.md`,
   `adapters/opencode/commands/<name>.md`, or `adapters/opencode/agents/<name>/<name>.md`.
3. Keep OpenCode frontmatter (`name`, `description`, `mode`, `model`,
   `permission`, `variant`), command argument passthrough (`$ARGUMENTS`), and
   permission assumptions in the OpenCode adapter.
4. Skill and command generation are guarded by `check_opencode_native_skill_projection`
   / `check_opencode_native_command_projection`. Agent-generation completeness is
   guarded too: `check_opencode_native_agent_projection` requires every generated
   `adapters/opencode/agents/<name>/` directory to be in an approved set (the
   `CFG_NATIVE_AGENT_CATALOG` depth names), and `check_claude_native_agent_projection` cross-checks that every
   `adapters/claude/agents/*.md` has a corresponding OpenCode (and Codex) projection.
   No Claude-native file may be exposed as OpenCode-native.
5. Verify discoverability using the OpenCode runtime contract (`opencode debug
   skill`, `opencode debug agent`, or TUI invocation), not byte parity with
   Claude files. Use `OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1` during this check
   so OpenCode's `~/.claude/skills/` compatibility autoload cannot produce a
   false pass.

Design capabilities are a tool-contract exception: OpenCode has native Skill
guidance for them, but must run the adapter visual harness before claiming full
support. `capability-info` reports `status=tool-contract` for those capability
entries. This does not make `roles/units/design/*` native OpenCode modes; those
mode fragments remain `mode-info status=unsupported` / `fallback=reference-only`
because they are adapter-coupled persona fragments, while the concrete
capability path is `autopilot-design` plus the visual harness contract.

`roles/units/material/browser-fetch.md` has an OpenCode-owned executable
tool-contract surface:
`adapters/opencode/bin/preflight.sh browser-fetch --check <url>` verifies
rendered browser access through `adapters/opencode/tools/material/` and reports
exit 69 when the local Playwright browser stack is unavailable.

`roles/units/material/data-script.md` is the first material mode with an
OpenCode-owned executable tool-contract surface:
`adapters/opencode/bin/preflight.sh data-script --check <script.py>` verifies
generated Python analysis scripts through `adapters/opencode/tools/material/`.

`roles/units/material/figure-gen.md` has an OpenCode-owned executable
tool-contract surface:
`adapters/opencode/bin/preflight.sh figure-gen --check <script.py>` verifies
generated matplotlib/seaborn figure scripts through
`adapters/opencode/tools/material/`. Report spectrograms additionally run
`figure-gen --verify-report <manifest.json> <report.md>` and fail closed on
metadata, scale, claim-evidence, or hash-bound visual-review drift.

`roles/units/material/pdf-extract.md` has an OpenCode-owned executable
tool-contract surface:
`adapters/opencode/bin/preflight.sh pdf-extract --check <file.pdf>` verifies
local PDF text extraction through `adapters/opencode/tools/material/` and
reports exit 69 when the local extractor is unavailable.

`roles/units/material/web-image-search.md` has an OpenCode-owned executable
tool-contract surface:
`adapters/opencode/bin/preflight.sh web-image-search --check <query>` verifies
a configured image-search provider command through
`adapters/opencode/tools/material/` and reports exit 69 when no provider is
configured.

`roles/units/qa/security-review.md` is portable read-only mode guidance for
OpenCode. It is consumed with OpenCode file and git diff tools and does not
project or invoke Claude's `/security-review` slash command.

`roles/units/research/claim-verify.md` has an OpenCode-owned executable
tool-contract surface:
`adapters/opencode/bin/preflight.sh claim-verify --check <claim>` verifies a
configured external verification provider command through
`adapters/opencode/tools/research/` and reports exit 69 when no provider is
configured.

`roles/units/qa/test.md` has an OpenCode-owned executable tool-contract
surface:
`adapters/opencode/bin/preflight.sh verification-runner --check -- <command>`
checks explicit verification commands and the same wrapper can execute them
with a bounded timeout.

## Native Plugin Hook Surface

When changing the plugin:

1. Keep it under `adapters/opencode/plugins/` as adapter-owned JS/TS.
2. Bridge to `adapters/opencode/bin/preflight.sh`, not to Claude hook files.
3. Prove discovery with `opencode debug config`.
4. Keep shell preflight wrappers as fallback so the adapter remains usable
   when plugins are disabled.

The plugin covers prompt lifecycle context, spec
read observations, and design post-write console checks. Memory has no idle
or session-end step (D-82, D-78: no automatic distiller); `mem.py` exchanges in
the background after writes and stale reads. A compaction keeps the session's
candidate display history; a new session ID starts empty on its own.

### OpenCode V2 server plugin

The legacy hook table below describes the V1 `server()` entrypoint. V2 loads
`adapters/opencode/plugins/hearting-guards/index.ts`, whose default definition
uses the Promise API `setup(ctx)` and registers `ctx.tool`, `ctx.shell`,
`ctx.session`, and `ctx.event` hooks. The flat `hearting-guards.js` file keeps
the V1 `server()` export. The global installer projects both paths so OpenCode
V2's package-directory discovery can find the V2 entrypoint. OpenCode V2 skips a
package whose entry resolves outside the package directory, so runtime
activation writes `plugins/hearting-guards/index.ts` as an owned regular file
that imports the activated bundle's `hearting-guards.js` by absolute path,
rather than a link into the bundle. Plugins load in the OpenCode server; a
TUI relaunch alone does not attach a plugin the server has not loaded.

V2 worker sessions are identified from their exact native session title/agent;
the shared service process environment is not treated as worker identity.
Worker prompt, context, idle, and delete lifecycle hooks are silent no-ops.
The V2 tool-before hook still applies the common core-write and route-presence
guards. Successful and typed provider HTTP outcomes feed the existing scoped
eligibility cache without storing response bodies or credentials.

The terminal client plugin API is separate (`cli.json`, `@opencode/plugin/tui`).
V2 skips a `tui.json`/`cli.json` plugin entry that names a plain file, so the
Hearting TUI identity plugin loads as the discovered package
`plugins/hearting-tui-identity/`, whose `tui.ts` entry activation renders as an
owned regular file importing the activated bundle's
`tui/hearting-tui-identity.ts`; the V1 file entry stays for V1 clients.
That TUI entry also projects the pane header (number and title) through the shared
`tools/fleet/herdr_projection.py`: once when its selection moves and once per
turn end (V1 `session.idle`; V2 the data stream's `session.execution.*` end, as
its bus carries no `session.idle`); the V2 server plugin skips `projectPane`, which it cannot prove.
The current adapter does not port external Herdr TUI code to that API. V2
session/environment forwarding and native permission enforcement still need
same-head verification by the supervisor; fixture registration is not native
guard evidence.

## Parity Status vs Claude

Goal of this adapter is harness behavior parity on OpenCode. The table records
the retained V1 hook-map path. V2 uses the Promise plugin realization above;
the harness does not claim V2 TUI/status parity before native verification.

Registered headless launches allow native reads of the sealed agent home's
`capabilities/` directory (including its canonical symlink target), while
denying native edits there and retaining the existing worker write guards.
This is tool permission, not an OS filesystem sandbox. `preflight.sh read`
only records an already completed PRD read; it prints no document body and is
a no-op for capability files. Read the assigned portable contract with the
native `read` tool; a successful marker command is not evidence of its contents.

| Claude `settings.json` hook | OpenCode realization | Parity |
|---|---|---|
| `PreToolUse[Skill]` SD-11 stage-dispatch reminder (Claude has no Skill spec gate any more) | plugin `tool.execute.before` on `skill` (V2 input `id`, V1 `name`) runs the shared `hooks/stage-dispatch-reminder.sh --skill <id>` with the session's `AGENT_DISPATCH_DEPTH`/`AGENT_DISPATCH_INTENSITY`; `tool.execute.before` has no context channel, so the reminder is appended to that skill's completed result in `tool.execute.after` (main and worker sessions) | full — measured `skill-stage-reminder` pass on Claude and OpenCode 2.0.32 (Codex: no skill tool). Stage skills are withheld from every native skill list, so the reminder fires only where a profile exposes the stage skill, on every harness alike |
| `PostToolUse[Skill]` + `UserPromptSubmit` capability grounding | plugin `tool.execute.after` on a completed `skill` load of an `autopilot-*` entry, and `chat.message` on the generated `/autopilot-*` command body (`portable capability \`<name>\``; mode/intensity from its `User arguments from OpenCode` line) → detached `utilities/capability-grounding.sh record`; main sessions only | full — measured `skill-grounding` pass on all three harnesses |
| `PostToolUse[Read]` spec-read marker | plugin `tool.execute.after` on `read` → `preflight read` | full — auto enforced |
| `PostToolUse[Edit|apply_patch]` spec sync nudge | plugin `tool.execute.after` passes native input to shared `hooks/spec-sync-nudge.sh --format text`; V1 appends to tool output and V2 appends a native `event.result.content` text part for main and worker sessions, preserving existing parts and metadata | full — automatic, fail-open; fixture-verified, live V2 model delivery unobserved |
| `PostToolUse` design post-write | plugin `tool.execute.after` → `preflight design` | full — auto enforced |
| `SessionStart`-equivalent memory inject | plugin `experimental.chat.system.transform` → `memory`, computed once per session, again after a compaction, and re-emitted on every model call | full — auto injected, persists for the whole session |
| `UserPromptSubmit` capsule candidates / routing-contract signal / briefing | plugin `chat.message` → prompt/turn capture, then `experimental.chat.system.transform` → `candidates` / `prompt-signal` / `briefing`, computed once per user turn and re-emitted on every model call of that turn | full — candidate output is active current-project/global capsule-only, maximum three / 600 UTF-8 bytes; the prompt is held in plugin memory only (never written) and dropped at `session.deleted` |
| `SessionEnd` memory sync | none — `session.idle` keeps summary, pane, heartbeat and the cycle checkpoint observation only (D-82); `mem.py` exchanges after writes and reads | n/a — no session-end memory step on any adapter |
| `Stop` cycle checkpoint (`open-cycle-checkpoint.py`) | plugin `session.idle` → detached `utilities/artifact_checkpoint_trigger.py turn-end --harness opencode` with `{sessionID}` on stdin and the session's own environment (a worker's `AGENT_ARTIFACT_ROOT`/`AGENT_ARTIFACT_CYCLE_ID` included); main and worker both run it; `AGENT_ARTIFACT_CHECKPOINT=off` starts nothing | full — same launcher, interval and checkpoint child as Claude and Codex Stop (§45 D-124); no hook trust or user config is changed |
| `PreToolUse[AskUserQuestion]` native question → Hearting question (deny after registering) | plugin `tool.execute.before` on a root session's `question` runs `utilities/native_question_redirect.py --opencode` (8 s cap) and reads its three outcomes: exit 1 with a line is thrown (each question registered or the same open question, the ids in the call's order and "end your turn"; unknown); exit 0 lets the `question` run (registration failed before any write; `question.asked` publishes its wait as before). A check that dies or runs past 8 s after it printed that registering began is refused once as unknown; one that dies before then lets the question run. A worker or a child (task) session's `question` stays native | Same outcomes as Claude/Codex; the frame-answer `tool.execute.after` bridge is retired |
| `PreToolUse[Agent|Task]` native subagent call → unit route (H1; deny once registered) | not intercepted: a `subagent` (V1 `task`) call runs natively | parity gap (measured on OpenCode 2.0.32, 12-13). Claude and Codex take the call as a unit route only when, before anything is registered, no other decision on it can follow. On V2 the effective agent list and its merged permission rules are readable (`ctx.agent.list()`; `opencode debug agents` shows them live), and the config sources are listable, but the permission outcome still is not certain in advance: `ctx.permission.assert` prompts when a rule resolves to `ask` instead of answering silently, saved approvals are only exposed over the HTTP API, and organization policies (`opencode.config.policy`) hard-deny after the rules without showing as rules. Plugin order is readable (`ctx.plugin.list()`; hooks run in plugin order), but which plugins register `execute.before`/`evaluate` hooks is not exposed, so the plugin cannot prove it decides last. The helper-stream risk is already covered by the `spawnSync` question-redirect pattern. Starting the route from the plugin could still do work the native call would have asked about or refused, so the native call keeps it. The retired `memory-scout` is not shipped here either, so a call naming it finds no Hearting agent |
| `PreToolUse[Edit|Write|MultiEdit|NotebookEdit|Bash]` route presence gate (deny) | plugin `tool.execute.before` on `write`, `edit`, `multiedit`, `patch`, `apply_patch`, `bash` (V2: `shell`) → `utilities/route_presence_gate.py --opencode` with `{tool, args, sessionID, cwd}`; exit 1 throws the one-line compose instruction. The session id is the plugin's `input.sessionID`, the same id `shell.env` exports as `OPENCODE_SESSION_ID`, which the route-chain writer records. For a subagent (task tool) child `shell.env` also exports its root session, walking `parentID`, as `OPENCODE_ROOT_SESSION_ID`, so a dispatch or report the child starts names and wakes the root, as a Claude subagent's does | full — auto enforced |
| `UserPromptSubmit`/`Stop` automatic change record | plugin `chat.message` → detached `utilities/turn_change_record.py start --harness opencode --session <id> --cwd <dir>`; `session.idle` → the same with `end`; main sessions only: a child session (`parentID`, the task tool's subagent) is skipped because its work falls inside the parent's turn, as a Claude subagent's does; the step applies the shared exemptions itself. V2 delivers `session.execution.succeeded`, `.failed` and `.interrupted` as `session.idle`, so a turn the person interrupts (Esc twice in the 2.0 TUI) also closes its record | full — the same shared step as Claude and Codex; an interrupted turn: OpenCode and Codex record it (`interrupt-change-record` pass), Claude runs no hook on a user interrupt (PG-36) |
| `PostToolUse`/`PostToolUseFailure`/`Stop` Fleet wait clear (`fleet-interaction-state.py clear`) | plugin `tool.execute.after` (any tool, a failed shell included) and `session.idle` clear this session's wait sidecar only when it has no request id or its request id was seen closed (`*.replied`/`*.rejected`, V2 `form.replied`/`form.cancelled`); a request still open, or one the plugin never saw, keeps its wait until its own reply clears it by request id | full — `failed-shell-hint` pass on OpenCode 2.0.32 (fail before) |
| `PostToolUse`/`PostToolUseFailure[Bash]` Git index-lock hint (`git-index-lock-context.py`) | plugin `tool.execute.after` on `bash` (V1) or `shell` (V2) with a non-zero exit (V1 `metadata.exit`, V2 `result.output.exit`; a failed command is a completed result) → `utilities/git_index_lock.py --harness opencode`; the diagnosis is appended to the tool result | full — `failed-shell-hint` pass on OpenCode 2.0.32 (fail before) |
| `PreToolUse[Bash]` worktree-path guard (deny) | retired with the write gates; the `preflight worktree-path`/`material-route` no-op aliases are removed, so either name is now an unknown command | none — the portable `git worktree add` path check is no longer enforced (`core/HOOKS.md:45`) |

Two items remain that cannot reach byte-for-byte Claude parity; they are
OpenCode runtime surface limits, not adapter debt:

1. **Partial persistent statusline.** OpenCode has a native TUI footer (model,
   context, tokens, session) and no user shell statusline script. On OpenCode 2
   the official `prompt.footer.status` slot shows Hearting's answer wait, open
   route and waiting tidy result outside the session shell (PG-20); git risk
   and headless jobs are still injected per prompt through the plugin
   transform, and V1 draws no badge.
2. **Prompt-lifecycle injection rides a runtime plugin hook.** V1 reaches it
   through `experimental.chat.system.transform`, in OpenCode's
   `experimental.*` namespace; V2 through the documented `context` session
   hook (https://opencode.ai/docs/build/plugins/migrate-v1). If an OpenCode
   update renames or drops it, lifecycle injection stops. The `boot` behaviour
   scenario (`utilities/harness_behavior_scenarios.py --scenario boot`) now
   fails when Hearting's hook-injected memory-candidate block is missing from the
   first model request — measured: a copy whose plugin registers the hook under
   another name fails `boot` — and the explicit preflight wrappers
   (`memory` / `prompt-signal` / `briefing`) remain the manual fallback.

### Delivery channel — why every model call is re-decorated

Claude and Codex deliver prompt-lifecycle context as
`hookSpecificOutput.additionalContext`, which merges into the user turn and
therefore stays in conversation history for the rest of the session. OpenCode
has no equivalent: `experimental.chat.system.transform` decorates the system
prompt of exactly one model call.

Measured on opencode 1.17.13 (probe plugin, one `balanced-deep`-profile model
from `adapters/opencode/config/models.conf`): the transform fires once
per model call — the session-title generation call, the answering call, and each
tool-loop continuation. A block injected once per session therefore lands on the
**title call** and never reaches the answering model. A probe token injected
under the old once-per-session rule came back `no` from the model; the same
token injected on every call came back `yes` with the third call's value.

That is why `memoryBySession` / `turnContextBySession` cache the computed blocks
and re-emit them on every call instead of injecting once. The probe/preflight
work still runs once per session (memory) or once per user turn (candidates,
prompt-signal, briefing), so this changes emission, not the `core/MEMORY.md`
caps or the process count per turn. Regression evidence: the original
`mm`-access failure — the model concluded "no mmctl, no MCP server, no API
token" while the matching capsule candidate existed — reproduces before the fix
and disappears after it (`mem show` → `mm me/teams/channels/read`).

## Behavior carriers (Claude parity, measured 2026-11-10)

Claude keeps the next action in the runtime through hook carriers: the `Stop` and
`PostToolUse(Bash)` `asyncRewake` hooks (`dispatch-owner-rewake.py`,
`peer-steward-rewake.py`) wake an idle session when a registered child finishes,
`PostToolUse` `peer-message-record.py` puts a report into the working turn, and the
`UserPromptSubmit` sweeps re-deliver whatever is still owed. The plugin realizes the
same meanings with no extra process or input:

| Claude carrier | OpenCode realization |
|---|---|
| completion receipt, human-gate and supervision notice wake (`asyncRewake` exit 2) | `opencode-turn` completion carrier: at `session.idle` and every 5 s while idle it asks the shared sweep (`dispatch_session_sweep.py recipients/deliver/settle`) for records owed to the exact session, starts the next turn with the shared `delivery_context` text, and acks once that exact text is in the native user history with a model reply after it |
| steward periodic check and other `session_notice` records | the same carrier (a notice is an SD-111 record of kind `opencode-turn`) |
| idle peer report | idle courier: reserve, begin-write, one native prompt, then queued against the one persisted user message and received at the next idle pass |
| report during work (`PostToolUse` `additionalContext`) | `tool.execute.after` appends `peer-message.py context --event PostToolUse --native-delivery` (an asynchronous child) to a completed tool result; the shared writer records the receipt after the flush; an error-status tool does not run it, and an open question or permission keeps bodies pending |
| booked session-tidy continue (no-trailer row) | idle courier, with the existing no-trailer time bound |

**OpenCode 2 hosting.** OpenCode 2.0.32 runs server plugins inside its shared
background service (`opencode serve --service`, started by the first TUI with the
service's own argv, pid and cwd), not inside the TUI process, and gives plugins no
host logger. The TUI-process origin proof (argv selector, TUI selection record keyed
by pid) therefore never matched, and every wake above was withheld. A V2 context now
admits the exact session the record names when the native session is a root session
located in that plugin instance's directory and is natively idle (`session.wait`).
Diagnostics that V1 sent to `app.log` go to a capped per-service file,
`$XDG_STATE_HOME/hearting/opencode-plugin-log/<pid>.jsonl`. The hearting session shell
(`utilities/session-shell/entry.py`) wraps only the TUI, so the same carriers apply.

**A project OpenCode unloaded.** OpenCode 2.0.32 unloads a project after 60 minutes without a
turn, and its plugin instance with it, while the windows stay open; it first ends any turn still
waiting on a question or a permission. Only the plugin's 30 s rearm look outlives that. When it
finds a `pending` peer row that nobody has claimed and that is still to be sent to a session of
that project, it loads the project again on the same server (`GET /api/location`, never a CLI
call, which could start a server; log `reopen`), and the plugin instance that comes up delivers it
through the checks above (measured: sent 21-38 s after the row was written, in one turn). Rows already
sent, and rows whose duty has ended, load nothing. The look ends with that load, with the next
plugin instance of the project, or with the server, so a removed plugin asks at most once.

**Session shell panel.** In a shell window OpenCode gets the same right (left
or bottom by choice) HEARTING panel as Claude and Codex, folding into the same
eight-cell strip that widens the native area (by hand, or by itself where the
open panel would leave under 60 native columns; spec E9 rule 49): same
renderer, settings (layout, position, width, theme, shade) and content order. OpenCode's own sidebar is
hidden there through its documented CLI settings: `session.sidebar` is `auto`
("Shows the sidebar when space permits") or `hide` ("always hides it"), and
"OpenCode merges the inline settings over the global `cli.json`" from
`OPENCODE_CLI_CONFIG_CONTENT`, which stays authoritative while set
([CLI config](https://opencode.ai/v2/docs/cli/config)). `entry.py` adds
`{"session":{"sidebar":"hide"}}` to that variable, keeping any other inline
settings and leaving an explicit `session.sidebar` or unreadable value alone;
`pty_owner.py` gives it only to the started shell's native child, so a fallback
start keeps the user's sidebar. OpenCode's palette command (Ctrl+P, *Show
sidebar*) still opens the sidebar on demand. Context remains in OpenCode's
footer; `tui/hearting-session-shell.js` reports the MCP server counts from
`ctx.data.location.mcp.server.list` with the selected model as display-only
observations, painted as `MCP connected/total` in the compact status row. No
`sidebar.content` slot is used. OpenCode 1.x has no such variable; its sidebar
still auto-hides below 121 native columns, which the open side panel leaves at
terminal widths up to 162 (folded, the strip leaves them up to 129).

**Measured** (real OpenCode 2.0.32 TUI in an isolated HOME, private tmux socket and
private service port, synthetic records only):

| scenario | before | after |
|---|---|---|
| completion receipt to an idle session | pending after 63 s, no turn | new turn, record acked in 4 s |
| peer report to an idle session | pending after 84 s | answered, `received` (exact native history) in 7 s |
| peer report while a 20 s tool runs | pending after 97 s, model saw nothing | appended to the tool result, model reported it, `received` in 16 s |
| booked continue (no trailer) | pending after 85 s | answered, `received` in 7 s |
| periodic check notice | pending after 63 s | new turn, acked in 4 s |
| completion receipt through the session shell | — | acked in 4–7 s |

**Shared-service cost** (PR #1436 review, fixed the same day). One OpenCode 2 service
hosts every attached TUI's sessions, so a synchronous helper in a plugin callback stalls
every window. The idle peer courier now reads its rows through an asynchronous child,
one idle session after another per 5 s pass, after the in-process native root check; a
session known to belong to another directory, or a child session, spawns nothing more.
The post-tool context helper is asynchronous too. Service `/global/health` latency over
40 s, isolated service with idle root sessions:

| idle sessions | before the fix | after the fix | base (carriers withheld) |
|---|---|---|---|
| 9 | p95 1060 ms, max 1188 ms | p95 1.1 ms, max 28.7 ms, 0 over 200 ms | p95 1.2 ms |
| 21 | p50 2333 ms, 25 samples in 40 s | p50 0.9 ms, p95 1.1 ms, 511 samples | — |

A completion prompt that OpenCode accepted but whose exact text did not appear in the
native history keeps its claim (log `sent-unobserved-held`): a later idle pass settles it
from history, and only the existing 120 s claim lease, once expired, makes it deliverable
again. After `CARRIER_UNOBSERVED_SEND_LIMIT` (2) such sends of the same record in a row the
carrier opens no further turn for it (log `resend_limit_reached`, then
`resend-limit-deferred`): the record stays owed, and the session's next natural turn
carries it (Claude's `Stop` and `UserPromptSubmit` carry what its rewake did not deliver in the
same way: one send, one supplement): a user prompt puts it in that turn's context, a completed
tool of a running turn appends it to the result, and either acks it there. A natural turn that comes while the limited send's claim is
still live takes that exact claim over (the shared `settle` revalidates owner, lease and
recipient) instead of claiming anew, which the live lease would refuse. The count lives in the plugin, so a service restart allows the
limit again; nothing is dropped. Measured with the history read forced empty: before the
limit, one turn per expired lease without end (300 s: 3, 450 s: 4); after it, 2 turns and
then none (450 s: 2), the next user prompt carried and acked it. A receipt that is only
late (history hidden for 8 s) still settles at the next pass with one turn.

**Open differences from Claude** (not closed by this measurement):

- A record owed to a task (child) session is delivered to nobody: the carriers admit root
  sessions only, while a Claude subagent's work rides its parent's hooks. A known child
  session's tool commands carry no `AGENT_PARENT_COMPLETION_CARRIER`, so a launch there
  keeps `poll-fallback` instead of yielding for a wake that never comes.
- A report that arrives while the session works rides the next completed tool; Claude's
  `PostToolUse` also carries it on a failed tool.
- The herdr pane status projection (`recordNativeTurnStatus`, the pane publisher) still
  assumes the V1 TUI-process origin; under the OpenCode 2 service its pane state is not
  re-measured here.
- Each 5 s pass still starts two asynchronous helpers per idle root session (the idle
  peer courier's `pending` read and the completion carrier's `recipients` look, which the
  base already had): no service stall, but CPU on the host, linear in idle root sessions;
  every plugin instance of the service evaluates its own directory's sessions. Measured at
  40 idle root sessions: about 960 helpers a minute, about 1.9 cores of helper CPU (base
  before the carriers: about 2.2).

## Explicit Non-Support

OpenCode must not consume these Claude-native files as native configuration:

| Claude-native surface | OpenCode status |
|---|---|
| `adapters/claude/settings.json` | Not consumable; OpenCode uses `opencode.json` config + plugin hooks |
| `skills/*/SKILL.md` | Compatibility reference only; OpenCode should start from `capabilities/README.md`. The `~/.claude/skills/` autoload path is a compat convenience, not an adapter projection. |
| `adapters/claude/statusline.sh` | Not consumable; OpenCode has no user shell statusline surface |
| `adapters/claude/CLAUDE.md` | Reference only; not bootstrap |
| `adapters/claude/agents/*.md` | Reference only; OpenCode should start from `roles/README.md`. Claude Agent frontmatter is not OpenCode agent frontmatter. |
| `adapters/claude/hooks/*.sh` | Reference only; OpenCode has no shell hook event schema. Guards run as explicit preflight. |
| `roles/units/design/*` | Reference-only adapter-coupled mode fragments; concrete design work uses `autopilot-design` capability guidance plus `preflight.sh visual-harness` |

## Status Surface Boundary

OpenCode has a native TUI footer that shows model, context, tokens, and
session state. There is no user-customizable shell statusline script
(`statusline.sh` equivalent) in the OpenCode config schema. Do not attempt to
replace the native footer, and do not project `adapters/claude/statusline.sh`.
OpenCode 2 appends to it through the official `prompt.footer.status` slot
(https://opencode.ai/docs/build/plugins/cli/): outside the session shell
`tui/hearting-route-status.tsx` shows the answer wait, the open route and a
waiting session-tidy result from `utilities/human_wait_state.py --statusline
opencode <sid> --with-tidy-notice`, the helper and cache Claude's status line,
the shell panel and Fleet read; it shows no session id.

Harness-specific status signals need OpenCode-native realization:

| Harness signal | OpenCode direction |
|---|---|
| routing-contract signal | OpenCode plugin system transform runs `preflight.sh prompt-signal`; explicit preflight remains fallback when plugins are unavailable or untrusted |
| artifact/notes/git-risk snapshot | explicit `preflight.sh status`; keep OpenCode native UI/config for model/context/session fields |
| artifact root detection | shared `utilities/artifact-root.sh` helper |
| headless/autopilot/background jobs | `preflight.sh headless` / `dispatch` / `liveness` / `harvest` provide the tool-contract path over `opencode run`; `preflight.sh status` surfaces in-flight jobs as `headless_open_jobs` / `headless_open_slugs` from the dispatch registry. A native graphical display remains optional polish |
| sibling `-wt/<slug>` dispatch detection | preserve the worktree naming invariant; choose an OpenCode-native display surface later |
| pipeline stage nudges | preflight/AGENTS instructions first; UI only when OpenCode exposes a suitable surface |
| oncall/note/study/drill/runtime-watch loop nudges | `preflight.sh briefing` plus `preflight.sh loop-info <loop>` for loop-specific support/fallback status |
| merge/rebase/merged-branch risk | `preflight.sh status` reports git operation, branch and worktree risks without blocking writes. |

## Required OpenCode Mappings

| Portable invariant | OpenCode adaptation requirement |
|---|---|
| design post-write verification | Run `adapters/opencode/bin/preflight.sh design <file>` after design HTML writes |
| routing-contract signal | OpenCode plugin system transform runs `adapters/opencode/bin/preflight.sh prompt-signal [cwd] [session-id]`; no statusline assumption |
| memory inject | OpenCode plugin system transform runs `adapters/opencode/bin/preflight.sh memory [cwd] [session-id]` once per session, again after a compaction, and re-emits that cached block on every model call; run it manually when plugins are unavailable |
| memory candidate exposure / recall | The plugin captures the current user prompt in memory, runs `preflight.sh candidates <prompt> <cwd> <session-id> [turn-id]` once for that turn, and re-emits the result on every model call of the turn; the prompt is never written to disk and is dropped at `session.deleted`. It injects only bounded active capsule headlines/IDs and publishes the same-turn receipt; it does not inspect bodies or classify relevance. The model reads relevant records in full. Explicit `recall` provides deeper search, including when the probe is unavailable; `recall-gate` can record that decision. |
| oncall briefing | OpenCode plugin system transform runs `adapters/opencode/bin/preflight.sh briefing [cwd]`; run it manually when plugins are unavailable |
| loop guidance | Run `adapters/opencode/bin/preflight.sh loop-info <oncall|note|study|drill|runtime-watch>` before following loop guides; OpenCode reports manual contracts, missing implementations, and drill auto-run restrictions without executing loop scripts. The `note` loop and note semantics are application-owned; the harness exposes only the optional app-neutral `artifact-sink` port |
| worklog state signal | Run `adapters/opencode/bin/preflight.sh worklog [cwd]` to inspect configured `<agent-notes-root>` / `<worklog-board-app>` paths read-only before OpenCode updates notes or diagnoses board state |
| role profiles | Read `roles/README.md`, then run `adapters/opencode/bin/preflight.sh role <portable-role>` to resolve OpenCode model/variant settings |
| permission mapping | Run `adapters/opencode/bin/preflight.sh permissions` to inspect V1 `permission` or V2 ordered `permissions` and confirm Claude `allowedTools` is unsupported |
| MCP mapping | Run `adapters/opencode/bin/preflight.sh mcp --check` to inspect OpenCode's native MCP CLI/config surface; do not copy Claude `settings.json` MCP registrations or project `tools/design-mcp` wholesale |
| headless dispatch | Run `adapters/opencode/bin/preflight.sh headless --check <worktree>` to verify the worktree, command availability, and both guard entrypoints. V1 retains `--dir`/`--variant`; V2 uses process cwd, JSON events, exact `--session` resume, and `provider/model#variant`. `runtime-default` omits the V1 flag or V2 suffix. Route pins stay exact in provider and model identity; automatic provider fallback consumes scoped eligibility. V2 fits the model id and variant to the service catalog observation at launch and records the original request in the receipt. |
| QA policy mapping | `adapters/opencode/bin/preflight.sh qa-policy <level> [code|research|doc|general]` maps the shared QA assurance budget to OpenCode role checks and fallback reporting. `stage_graph_selector=explicit-graph-or-intensity-default` preserves the core split: an explicit graph takes precedence over the default recipe; QA only scales selected checks |
| role modes | Read `roles/MODES.md`, then run `adapters/opencode/bin/preflight.sh mode-info <family/mode>`; treat adapter-coupled modes as unsupported unless wrappers exist, obey `fallback=reference-only`, and satisfy any named `tool_contract` / `tool_contract_check` before claiming tool-contract modes |
| capabilities | Read `capabilities/README.md`, then run `adapters/opencode/bin/preflight.sh capability-info <capability>`; do not assume Claude Skill invocation |
| runtime qualifiers (unverified/unsupported) | V2 Promise server hooks and session-message reads are implemented from the pinned API, but same-head service resume, worker environment propagation, native permission enforcement, and observer/liveness behavior still need supervisor evidence. The V2 server plugin has no TUI/pane publisher API; external Herdr TUI compatibility is not claimed. Missing API/DB rows and absent plugin markers remain unknown, never dead evidence |

## Model Mapping

OpenCode exposes concrete choices through environment or config and resolves
them with `adapters/opencode/bin/preflight.sh role <portable-role>`:

```text
AGENT_MODEL_FAST
AGENT_MODEL_BALANCED
AGENT_MODEL_DEEP
AGENT_MODEL_EXTERNAL
AGENT_VARIANT_FAST
AGENT_VARIANT_BALANCED
AGENT_VARIANT_DEEP
AGENT_VARIANT_EXTERNAL
AGENT_MODEL_ORCHESTRATOR
AGENT_VARIANT_ORCHESTRATOR
AGENT_EXTERNAL_CMD
```

OpenCode uses `provider/model-id` strings and an optional `variant`. The shipped
default is `adapters/opencode/config/models.conf`; install seeds the user-owned
`agent-config/models.conf` once. Runtime consumers select one complete file and
fall back to the shipped file when the user file is invalid. Registered profiles
resolve to `deep=balanced-deep-tier` (reported as `collapsed-deep-to-balanced-deep`;
OpenCode declares no deep tier and the shipped `dispatch-defaults.yaml` keeps it out
of the deep band), `balanced-deep=balanced-deep-tier`,
`light=light-tier`, and
`mini=mini-tier` (lifecycle/micro-only), each with its declared variant. The wrapper
omits `--variant` only for `runtime-default`. `external adversary` remains unavailable
unless `AGENT_MODEL_EXTERNAL` or `AGENT_EXTERNAL_CMD` is configured.

## Current Projection Boundary

`opencode_setting/` should remain minimal and explicit. It may expose
`AGENTS.md`, `README.md`, `core/`, `capabilities/`, `roles/`, `bin/`,
`opencode-skills`, `opencode-agents`, `opencode-commands`, `opencode-plugins`,
selected tools, and selected utilities, but must not expose Claude-native
`settings.json`, `commands/`, `skills/`, `statusline.sh`, or `hooks/` as if
OpenCode could consume them.

`opencode_setting/tools` points at `adapters/opencode/tools/`, not the entire
shared `tools/` directory. The current allowlist is:

- `memory/mem.py` (OpenCode-owned launcher for the shared memory CLI)
- `memory/recall.sh` (OpenCode-owned launcher for recall)
- `material/browser-fetch.sh` (OpenCode-owned launcher for rendered web page extraction)
- `material/data-script.sh` (OpenCode-owned launcher for Python data-analysis scripts)
- `material/figure-gen.sh` (OpenCode-owned launcher for generated matplotlib figure scripts)
- `material/pdf-extract.sh` (OpenCode-owned launcher for local PDF text extraction)
- `material/web-image-search.sh` (OpenCode-owned launcher for configured image search providers)
- `qa/verification-runner.sh` (OpenCode-owned launcher for explicit verification commands)
- `research/claim-verify.sh` (OpenCode-owned launcher for configured external claim verification providers)
- `design/visual-harness.sh` (OpenCode-owned launcher for render/screenshot/console checks)

Do not project `build-manifest.py`: it is a harness development tool that reads
Claude adapter skills, agents, and settings. Do not project `web-bundle` until
OpenCode has a documented design/tooling realization that uses it directly. The
shared `design-mcp` package is not projected wholesale; OpenCode exposes only
the adapter-owned visual harness launcher.

`opencode_setting/utilities` points at `adapters/opencode/utilities/`, not the
entire shared `utilities/` directory. The current allowlist is:

- `agent-home.sh` (OpenCode-owned wrapper; no Claude runtime-home fallback)
- `artifact-root.sh`
- `agent-worklog-state.sh`
- `harness-status.sh`

Do not project the shared `dispatch-liveness.sh`; it is the cross-harness
registry/wait fallback, while OpenCode uses the adapter-owned
`adapters/opencode/bin/dispatch-liveness.py`, exposed as
`adapters/opencode/bin/preflight.sh liveness [jobs.log]`, and maps open
dispatch jobs to `~/.local/share/opencode/opencode.db` sessions by
`session.directory`. OpenCode harvest is adapter-owned under
`adapters/opencode/bin/preflight.sh harvest` and only updates the portable jobs
registry from `open` to `done`; it never performs merge or worktree cleanup. Do
not project material/design helpers such as `extract_web_figures.py` until an
OpenCode capability uses them directly.

OpenCode summary production is independent of Fleet. Registered dispatch starts
an exact-attempt supervisor before worker fence release and records its identity
in the same registry transaction; the supervisor parses the attempt JSONL and
owns early, debounced, and final sidecars. Interactive `chat.message` and
`session.idle`/deletion events trigger the shared producer against an exact
session DB cursor. `dispatch-reconcile --apply` may restore only a missing owner
for one exact live attempt. Fleet merely reads the resulting sidecars.

Token self-regulation v2 (Phase 1 directive and Phase 2 accounting) runs from
the plugin: `chat.message` reads the latest assistant request of the exact main
session (V1 `session.messages`, V2 `session.context`; a child session is
skipped) and the `limit.context` last seen for that same provider/model (V1
`chat.params`, V2 `context` resolved through `model.list`), and runs the shared
`utilities/token-budget.py --adapter opencode --format hook --message-stdin
--record-accounting`. The shared code keeps the band rule, transition state and
bounded accounting; the plugin appends the directive to that turn's system
context and copies no rule. The 500K/700K notice reads the same record (before
this, V2 read user rows only and the notice never fired). There is no projected
`token-budget-experiment.py` and no production dynamic-policy import,
activation flag or config mutation. A timed-out helper records nothing, where
the Codex parent counts `timeout_or_error`.

### SD-15 limit-death detection (OPERATIONS §5.10 ⑨) — parity: partial (disclosed)

`adapters/opencode/bin/dispatch-headless.py` ports the Claude wrapper's SD-15 early-limit-death
detection: `--early-exit-watch <secs>` watches a just-launched `opencode run` child; on a
clean exit within the window whose log tail matches a limit/auth `DEATH_PATTERN`, the wrapper
closes its own `jobs.log` row to `done,note=dead-<reason>[,reset=<x>]`, writes
`usage-reset.opencode` under the canonical dispatch state root (the
registry's parent directory, SD-112 §13.33.2 — never a release-relative path;
SD-16 cache), and surfaces `early_death=`/`row_closed=`. The window ends early once
the log shows the model answering: a `text`, `reasoning` or `tool_use` part (`step_start`
precedes the answer), or a supervised owner's `dispatch.supervisor.model-response` line. It
also adds a `jobs_lock` flock so the SD-15 row-rewrite and concurrent appends cannot interleave.
No retry — detection/closure/surfacing only.

**Worker retry bound (V2)**: OpenCode 2.0.32 `opencode run` exits at once on a terminal quota
error (`provider.quota`, measured 0.9 s) but follows a retryable 429's back-off: with a one-hour
`retry-after` it proposes a 900 s delay and stays silent (measured: still running at 90 s). The
plugin's V2 `retry` session hook (https://opencode.ai/docs/build/plugins/server, Retry policy)
vetoes a proposed retry longer than 60 s only inside a registered dispatch's own process
(`AGENT_DISPATCH_REGISTERED_WORKER=1`, which `dispatch-headless` exports to each standalone V2
worker), so the run prints the provider error line and exits 1 within about a second, and the
launch watch and terminal row see it. A session title or agent name alone does not qualify: an
ordinary `opencode run --title hearting-worker-notes` keeps OpenCode's retry (measured: still
waiting at 20 s). Shorter
retries keep OpenCode's own policy and its attempt ceiling (2 s back-off: 11 attempts, exit at
82 s); interactive sessions are unchanged.

**Service restart and workers (V2)**: a session is marked `session_v2.time_suspended` while it works,
and every start of the shared service resumes each root session still marked, whatever process was
running it (measured on 2.0.32: a killed worker ran again; a worker still running got a second
runner, which also overwrote its running tool's result with "interrupted"). A registered worker's own
process therefore clears its mark before the turn's first model request
(`opencode_runtime.py release-restart-claim`; a failed try is repeated at the next request), and its `subagent` calls run in the foreground, because
a background child is resumed from a separate job record and then wakes its parent. Only Hearting
continues a worker: the owner's next turn (`run --session`) or a replacement. A person's
conversations keep their mark and continue as before. A separate worker database (`OPENCODE_DB`) is
not used: V2 keeps logins in that database, so a worker there would have none. Regression against the
installed CLI: `utilities/opencode_worker_restart.test.py`.

**Hearting runs never start the shared service (V2)**: a CLI call that finds no shared service starts
it, and the service keeps that call's config home for every window opened later. On 2026-12-19 a Fleet
title run came first after the service had stopped; the person's window then had only `glob` and `grep`
and lost its instructions for three days. So `opencode_runtime.run_argv` always adds `--standalone` on
V2 (workers, titles, summaries, and the loop runners through `opencode_runtime.py run`), and the two lookups whose subcommands have no such option read the
database instead of the CLI: the stored-login check (no login value is read) and the check that a
session still exists. Measured on 2.0.32: `run`, `models`, `auth list`, `session list|export|delete`,
`mcp list` and `debug config` start the service; `--version`, `--help` and any `--standalone` call do
not. Killing a standalone run ends its private server too.

**Disclosed structural constraint (V1)**: `opencode run` V1 has a known bug
(anomalyco/opencode#8203) where it **hangs indefinitely on API errors** (rate limit / 429)
instead of exiting, and V1 has no retry hook. The launch early-exit-watch requires the child to *exit*, so a hang-on-limit
escapes it and the row stays `open`. That case is instead caught by **axis 6** — 
`adapters/opencode/bin/dispatch-liveness.py`'s shared `route_authority.scan_anchored_death` log-tail scan (SD-15b) judges the open
row DEAD from the `Rate limited`/`Provider Rate Limit exceeded`/`429` line the hung child leaves
in its log, independent of the SQLite session mtime. So OpenCode realizes: clean-exit-on-limit →
launch watch; hang-on-limit → liveness log scan. (Claude and Codex realize both axes because
their runtimes exit on limit.) Patterns are conservative per 2026-07 issue evidence
(#8203·#34886·#15890) and kept in sync with the shared list. Conformance (incl. the hang case):
`adapters/opencode/bin/dispatch-headless.sd15.test.sh`.

### SD-48~50 nested dispatch recovery — parity: full

OpenCode participates in the inherited canonical global attempt registry for
quick and registered dispatch-depth-1 work, and now satisfies the registered
standard+ dispatch-depth-2 contract: exact parent binding and supervisor
snapshot parity are implemented. The wrapper realizes the shared
pre-registration lifecycle recheck for dispatch-depth-1 work: a
transient scope promotes provisional `detached` to `foreground-scoped`, keeps
the wrapper alive through child exit, and records requested/effective selection
plus bounded namespace evidence. At dispatch-depth-2 it additionally resolves
exactly one open, live dispatch-depth-1 owner row (`resolve_live_parent_attempt`,
ported from the Claude wrapper) before any registry claim or runtime probe;
a missing or ambiguous live parent fails closed with `live-parent-not-found`
or `parent-attempt-not-found` and starts zero children. The shared
eligibility probe now reaches the same `command_check` runtime probe used by
every other harness instead of a blanket `opencode-standard-depth2-unsupported`
refusal. The adapter's `nested-headless` diagnostic establishes dispatch-depth-2
parity together with this binding. A route-less standard+ depth-1 owner is
the exception: without a route binding it starts one-shot (`opencode run`,
`completion_delivery=one-shot`, no supervisor lease or correction input)
rather than supervised — `_supervised_owner` in
`adapters/opencode/bin/dispatch-headless.py` (parity register PG-60 in
`core/ADAPTATION.md`).
The parent-bound foreground branch (`wait_foreground(..., parent_is_live=…)`) is
byte-identical to the Claude wrapper's. A 2026-08-10 acceptance cell now exercises
all three wrappers with the callback enabled and also runs the OpenCode wrapper in
a real bubblewrap PID namespace. The remounted `/proc` selects
`foreground-scoped` through the conservative `pid1-class` signal; an exact-parent
callback failure terminates and reaps the child group and records
`dead-parent-terminated`. Ordinary host-visible runs still select `detached` when
the host-like evidence permits it; this verification does not force foreground
lifecycles outside a transient namespace.
`nested-dispatch-eligibility.py --prospective-standard-owner --jobs <canonical-jobs.log>` is a Codex-only probe
(`failure_class=prospective-owner-codex-only` under any other parent harness, including
OpenCode); it does not check OpenCode owner eligibility.

### SD-62 direct headless delegation — realized

OpenCode consumes the v3 direct `dispatch-chain` contract for its supported
dispatch-depth-1 target surface. A conductor invokes the checked target adapter itself,
while the canonical registry first records the stable attempt as registered-only;
the shared launch fence publishes complete process identity with the claim and
records payload start before exec. Standard+ dispatch-depth-2 stages under an
OpenCode owner follow SD-48~50 above (same eligibility probe, live-parent binding
and registry as Claude and Codex).
The launch broker is retired and removed; v1/v2 broker routes remain
inspectable but cannot register or start new workers.

## Worklog Boundary

OpenCode must treat `<agent-notes-root>` as mutable continuity state, not as
harness source. Before changing notes/routing state, run normal `write`
preflight for the target file and inspect `preflight.sh worklog` output.
OpenCode may read/write notes-root files only when the task is explicitly about
notes, triage, feedback, or worklog routing. It must not copy worklog-board
DBs, caches, `.env*`, build output, dispatch logs, or worktrees into this repo.

## Stage-session capacity contract (2026-08-06)

- **Runtime support:** the plugin API exposes `experimental.session.compacting`
  and the `session.compacted` event; OpenCode also exposes native agents.
- **Adapter realization:** the wrapper records the same phase brief, fixed-file
  digest, ledger, chain identity, and `stage_authority=0` axes as Claude/Codex.
  Plugin compact events flush/re-read the ledger and structured writes transit
  the enforcing preflight.
- **Stage surface:** a standard+ stage runs as a registered dispatch-depth-2
  headless child (SD-48~50), as on Claude and Codex; where the shared eligibility
  probe refuses, the recorded inline fallback applies. OpenCode native agents are
  not a stage surface and carry no gate authority. The one stage gate is unchanged.

## SD-110 stage advance — same controller as Claude

Registered owners use the shared CLI completion controller
(`utilities/claude-session-supervisor.py --runtime-harness opencode`, retained
compatibility filename), the same process and code path as a Claude owner.
The native driver runs `opencode run --format json`, binds the observed
`sessionID` to the exact attempt, and resumes with `--session`. The controller
owns the live lease, exact child join, completion commit, receipt consumption,
and next model turn. A registered parent without that live lease receives the
printed bounded-wait fallback; registration alone never promises a wake.

Every registered dispatch-depth-1 owner, including quick and solo, uses this
controller (no probe; route binding and execution supervision are separate), so
`capability-route.py correct` is accepted from registration and a correction is
delivered as the next `--session` turn of the same native session, not inside the
running turn (why: `core/ADAPTATION.md` §7.1). One sent after the
owner ended BLOCKED continues the route through a replacement owner (shared
`dispatch_replacement`). The first
turn runs under a placeholder session that binds to the observed `sessionID`.

What moves an owner to its next stage is the same on all three harnesses: the
controller joins the finished stage child and resumes the owner's own native
session with the receipt, and the owner runs the next printed start. Measured
2026-11-11 on OpenCode 2.0.32 and Claude Code with the real binaries on the
loopback model: the receipt reached the same session (its first prompt still in
the request) and the next start ran, on both. The runtime-owned advance
of SD-110 (`attempt_stage_advance`) sits at the same call site for an OpenCode
owner; its `--enable-stage-advance` flag is off by default and no wrapper of any
harness passes it, so no harness advances without the owner's turn. The SD-119
serial sub-session chain advance is in the same controller with no harness
condition, so it applies to an OpenCode owner too (not measured here). Interactive OpenCode
depth-0 parent completion follows the `opencode-turn` carrier (bounded wait only
for a parent running the pre-carrier plugin).

## Execution access request

`dispatch-headless.py --execution-access-file <execution_access_v1.json>` (or
`AGENT_DISPATCH_EXECUTION_ACCESS_FILE`) adds validated writable roots to the
per-launch `permission.external_directory` rules. This is
`tool-permission`, not an OS filesystem sandbox; network enforcement is
`none`. Consequently an `any` network request is `granted-unenforced`, while
`enforcement_required=os-sandbox` is refused before registration/model spawn.
Depth-1 OpenCode owners and units use the network available in their launch
environment under the existing tool permissions.
The adapter never reports `enforced`, edits global configuration, or weakens
approval defaults. Cross-launch propagation is not implemented by this slice.

## Runtime compaction tidy

- **Runtime surface:** the existing compacting/compacted plugin events observe native compaction.
- **Adapter realization:** the shared hook records the exact native session's compaction boundary only; it adds no card instructions, card or memory request, clear, or automatic continuation. The compacting event of a main session appends at most one line asking for the summary in the declared non-English language, when there is one. Registered worker stage-ledger handling remains separate.
- **Fallback:** missing native identity leaves observation unverified without blocking native compaction. Manual `정리만` / `--no-clear` saves the card and queues memory work while retaining the conversation. It does not shrink context or prevent native automatic compaction.

## Idle tidy

- **Runtime support:** the existing `session.idle` event carries a session id. The shared observer reads the latest completed assistant message for that exact id from the OpenCode database, using its reported context tokens, provider and model.
- **Adapter realization:** the shared observer uses the configured last-activity wait and token threshold. The existing memory helper writes an external card from the original transcript and prior card, then the guarded exact-session writer sends the native compact command once when the pane is idle, its input is empty and no question or confirmation is open. The session and readable conversation remain; the main session receives no card-writing request, clear or continuation prompt.

- **Cache evidence:** the local OpenCode config sets no explicit model or provider. The selected provider/model and cache lifetime come from the completed message only where reported; no generic OpenCode cache TTL is assumed, and the current idle event path uses the configured wait.

## Parent authority and peer transport

Parent-only route actions use the shared current `effective_parent`. A readable handover chain grants them to its last confirmed recipient; an unreadable one grants them to nobody until it can be read (`handover-unreadable`). The OpenCode plugin reserves a pending delivery under its verified process identity, rechecks the native root, then marks the exact claim unverified immediately before `client.prompt(noReply: true)`. Each transition has its own 1500 ms subprocess bound; exact native history remains the only response-loss reconciliation.

## Resume and model fallback

- **Resume:** every owner turn is its own `opencode run --format json` process. The first binds the observed `sessionID` in `<lease>.opencode-session.json`, later turns pass `--session <id>`, and a restarted supervisor reads that binding back (`utilities/opencode_session_runtime.py`: `command`, `read_binding`).
- **Model fallback:** OpenCode v2.0.32 `run` offers no fallback-model option. A dispatched stage that dies of capacity gets the one shared SD-59 retry on the next model of `CFG_TIER_DEEP_FAILOVER_CASCADE` in `config/models.conf` (`utilities/stage-dispatch-fallback.py`: `capacity_retry`); a `top` stage takes no cascade step there.
