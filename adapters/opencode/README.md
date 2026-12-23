# OpenCode Adapter

This adapter maps the common agent harness onto OpenCode.

## Status

Experimental. OpenCode has a richer native surface than an instruction-only
runtime: it ships native commands, skills, agents, MCP, a JS/TS plugin hook
system, and a permission model. The portable contract is usable through
instruction-first preflight wrappers. OpenCode does not consume Claude Code's
`adapters/claude/settings.json`, slash command registry, hook event schema, or
statusline contract directly. `adapters/opencode/AGENTS.md` is the current
OpenCode bootstrap, loaded through the `instructions` array in
`opencode.json`/`opencode.jsonc`.

The target is harness parity on OpenCode, not Claude surface parity. Use
OpenCode native features first, including native commands, skills, agents, MCP,
permission config, and plugin hooks; add adapter wrappers only for
harness-specific signals that OpenCode does not already surface.

Native Skill projection is materialized under `adapters/opencode/skills/` from
portable `capabilities/*.md`. Native Agent projection is materialized under
`adapters/opencode/agents/` from `roles/README.md`. Native Command projection
is materialized under `adapters/opencode/commands/` from `capabilities/`.
Native guard plugin projection is materialized under `adapters/opencode/plugins/`.
Capability support still keeps explicit `preflight.sh` wrappers as fallback for
guards and tool-contract reporting.

## OpenCode 1.x and 2.x runtime boundary

The adapter keeps the V1 invocation and legacy `auth.json` path. V2 uses
`opencode run --format json` with the worktree as process cwd and
`provider/model#variant`; it does not pass V1 `--pure`, `--dir`, or
`--variant` flags. At launch V2 fits the model id and variant to the
service catalog observation and records the original request in the receipt.
V2's shared service owns credentials, configuration,
sessions, permissions, and tool execution. Dispatch clients use the normal
service discovery path without linking or copying `opencode.db`; V1 retains
its isolated worker home and read-only legacy auth link. A V1 worker home links
the plugin packages the user's OpenCode home has finished installing
(`node_modules` with a lock that names every declared package), so a launch does
not wait for OpenCode to install them again. For V2 Go usage,
Hearting reads the active OpenCode OAuth first, then an OpenCode Go API key
only when that OAuth credential is absent, with legacy auth.json as the
compatibility tier. A present credential rejection is never bypassed.

The V1 server hook map remains in `plugins/hearting-guards.js`. V2 loads the
Promise server plugin from `plugins/hearting-guards/index.ts`; the two
entrypoints share the guard implementation. V2 worker sessions carry an
internal session title/agent marker so a shared server can suppress worker
lifecycle hooks even though its process environment belongs to the service.
The separate V2 terminal client plugin API (`cli.json` and
`@opencode/plugin/tui`) is not the server plugin API. Compatibility of the
external Herdr TUI plugin remains unverified.

V2 configuration uses `permissions`, `plugins`, and the V2 skill-location
shape. The installer projects both plugin entrypoints, and worker permission
projection translates existing scoped rules into V2 ordered rules. Quota
headroom is separate from provider/account/model execution status. Automatic
fallback uses only source-declared candidates after confirmed unavailability;
explicit model pins remain exact. An expired Go credential or missing Go
entitlement does not mark Zen or OpenAI unavailable.

Fleet's V2 background-shell reader accepts both assistant `shell` tool parts
and native `session_message` rows with `type=shell` and
`metadata.background=true`. These are separate native ID namespaces unless an
explicit ID link is present. A shell row's own status, millisecond lifecycle
times, exit code, and output cursor/size are retained; assistant invocation
completion does not stand in for shell exit. The reader pages through other
message types and refreshes known pending rows by sequence. Output-file lookup
uses an exact `shellID` beneath the configured original OpenCode data directory;
an attempt snapshot's parent directory and retained output files are not
liveness evidence. V1 background-shell rows remain unobserved.

## Worker bootstrap boundary

Headless dispatch wraps generated and caller-supplied assignments with the
portable kernel and exactly one worker type. It keeps verbose evidence in the
artifact and returns only `artifact` / `verdict` / `blocker`. The wrapper does
not manually load the full adapter bootstrap. Because a verified runtime switch
for physical project-instruction masking is not part of this adapter contract,
OpenCode reports prompt isolation as the checked fallback rather than claiming
full masking.

## Entry Points

| Surface | File |
|---|---|
| Adapter bootstrap | `adapters/opencode/AGENTS.md` |
| Core contract | `core/CORE.md` |
| Workflow routing | `core/WORKFLOW.md` |
| Shared conventions | `core/CONVENTIONS.md` |
| Git and dispatch operations | `core/OPERATIONS.md` |
| Memory contract | `core/MEMORY.md` |
| Hook invariants | `core/HOOKS.md` |
| Preflight wrappers | `adapters/opencode/bin/` |
| Native skills | `adapters/opencode/skills/` |
| Native agents | `adapters/opencode/agents/` |
| Native commands | `adapters/opencode/commands/` |
| Native guard plugin | `adapters/opencode/plugins/hearting-guards.js` (V1), `adapters/opencode/plugins/hearting-guards/index.ts` (V2) |
| Capabilities | `capabilities/README.md` |
| Role profiles | `roles/README.md` |
| Hook and guard scripts | `hooks/`, `utilities/` |
| Selected tool projection | `adapters/opencode/tools/` |
| Selected utility projection | `adapters/opencode/utilities/` |

## Session Command Reference

The always-loaded `adapters/opencode/AGENTS.md` keeps purpose, judgment, where
to look, and the instruction to follow the next action the runtime prints.
The command detail lives here. `preflight.sh` below means
`AGENT_HOME="$AGENT_HOME" bash "$AGENT_HOME/adapters/opencode/bin/preflight.sh"`;
no shim is installed at the harness root. Export `AGENT_HOME` to the installed
root for release behavior, or to a checkout/worktree to use that tree as the
active runtime.

If the memory prompt hook is unavailable, search memory with
`preflight.sh recall <query> [cwd] [session-id]`.

| Need | Command |
|---|---|
| lifecycle/workflow | `preflight.sh prompt-signal`, `preflight.sh briefing`, `preflight.sh worklog` |
| memory | `preflight.sh memory`, `preflight.sh recall-gate`, `preflight.sh recall` |
| readiness/loops | `preflight.sh status`, `preflight.sh doctor`, `preflight.sh loop-info <oncall|note|study|drill|runtime-watch>` |
| QA | `preflight.sh qa-policy <level> [code|research|doc|general]` |
| runtime | `preflight.sh permissions`, `preflight.sh mcp [--check]` |
| spec-read evidence | `preflight.sh read <prd.md>` |

Native Skills, commands, agents, and plugins project through
`opencode_setting/opencode-skills`, `opencode_setting/opencode-commands`,
`opencode_setting/opencode-agents`, and `opencode_setting/opencode-plugins`.
Validate native discovery with `OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1`; Claude
compatibility autoload must not mask missing OpenCode output. Use explicit
guards when the OpenCode plugin is unavailable or untrusted, and never port
Claude allowedTools, settings MCP, command, agent, or hook formats. Main
lifecycle does not run for workers.

**Tool checks.** Before claiming support, run:
`preflight.sh visual-harness <file.html>`,
`preflight.sh browser-fetch --check <url>`,
`preflight.sh data-script --check <script.py>`,
`preflight.sh figure-gen --check <script.py>`,
`figure-gen --verify-report <manifest.json> <report.md>`,
`preflight.sh pdf-extract --check <file.pdf>`,
`preflight.sh web-image-search --check <query>`,
`preflight.sh verification-runner --timeout <seconds> -- <command>`, and
`preflight.sh claim-verify --check <claim>`. Exit 69 means unavailable; use the
reported fallback or keep the adapter row partial. OpenCode native UI/config
owns model and context fields.

**Dispatch.** Check `preflight.sh headless [--check] <worktree>`.
`preflight.sh dispatch --dry-run|--register|--start` runs the raw wrapper; the
route commands reach it with the sealed tuple. Monitor `preflight.sh liveness
[jobs.log]` and harvest via `preflight.sh harvest`; for an attempt you
launched, its receipt outranks that general monitoring. OpenCode is eligible
for the registered team dispatch-depth-2 path — exact parent binding,
foreground lifecycle, and supervisor parity are implemented. Dispatch contract
v3 atomically claims one stable attempt row before spawn and starts no child
for a duplicate claim. Broker v1/v2 routes are read-only migration inputs; the
retired broker exposes only legacy `status`/`stop`. The completion carrier is
`opencode-turn` (`core/ADAPTATION.md` §7.4); nested leg receipts remain
evidence and add no child waits. Registered team dispatch-depth-2
continuations use the shared external supervisor rather than a runtime bridge.
`direct` is inline; a `solo` route is one registered-headless dispatch-depth-1 owner that makes the work itself (at `quick` with no child node; from `standard`, where the kind declares a one-shot review, it starts that kind's verification nodes at dispatch depth 2); a `team` route (`standard+`) uses a dispatch-depth-1 capability owner and, when separable, dispatch-depth-2 `code-plan -> code-execute -> code-test -> code-report` stage workers (`core/CONVENTIONS.md §1`). After merge, integrated verification, and
push, use `preflight.sh worktree-cleanup --check` before `--apply`; a
`session.idle` or other session-end event never owns destructive worktree
cleanup. The main/orchestrator chooses portable roles and concrete model
settings per job.

**Token budget.** At each main-session prompt the plugin passes the latest
assistant request's tokens (V1 `session.messages`, V2 `session.context`) and the
`limit.context` of that same model (V1 `chat.params`, V2 `context` + `model.list`)
to the shared `utilities/token-budget.py --adapter opencode`. The shared code
judges the 70/85% band on OpenCode's own footer percentage, emits the canonical
directive only on a band transition, and records the bounded content-free
accounting; the directive rides that turn's system context, like Codex's
`UserPromptSubmit` context. A missing window, another model's window or any
failure is zero bytes. The isolated experiment CLI is not projected and no
runtime config is written.

## Runtime Mapping

| Core Concept | OpenCode Implementation |
|---|---|
| capability | Read `capabilities/README.md` for meaning; run `adapters/opencode/bin/preflight.sh capability-info <capability>` to confirm OpenCode realization; use `adapters/opencode/skills/<capability>/SKILL.md` as OpenCode-native guidance |
| native skill/command/agent surface | Skills are materialized under `adapters/opencode/skills/`; agents are materialized under `adapters/opencode/agents/`; commands are materialized under `adapters/opencode/commands/`. Future output must be generated from portable capability/role sources and verified with OpenCode discoverability (`opencode debug skill`, `opencode debug agent`, `opencode debug config`) |
| stage-session capacity | `dispatch-headless.py` projects the same phase brief, fixed-file fence, ledger, and `stage_authority=0` metadata as Claude/Codex. Stages run as registered dispatch-depth-2 headless children, as on Claude/Codex (inline fallback where the shared probe refuses); OpenCode native agents are not a stage surface. |
| role profile | Use `roles/README.md` for meaning; use `adapters/opencode/agents/<role>/<role>.md` as OpenCode-native role guidance, and use Claude agent files only as compatibility references |
| role mode | Run `adapters/opencode/bin/preflight.sh mode-info <family/mode>` before using a `roles/units/` fragment; portable modes can be used directly, tool-contract modes require equivalent tools, unsupported modes report `fallback=reference-only` when no OpenCode-native runtime surface exists |
| adapter bootstrap | `adapters/opencode/AGENTS.md` reaches a session as the auto-loaded `AGENTS.md` in the global config home, and must not also be listed in `instructions[]` (`core/ADAPTATION.md §6.1`); read `core/CORE.md` and other shared docs when the task needs them; do not treat `CLAUDE.md` as portable bootstrap |
| agent home | Set `AGENT_HOME` to the installed harness directory |
| permission model | Run `adapters/opencode/bin/preflight.sh permissions`; V1 uses `permission` and V2 uses ordered `permissions` plus plugin hooks; neither consumes Claude `allowedTools` |
| MCP config | Run `adapters/opencode/bin/preflight.sh mcp [--check]`; use OpenCode native `opencode mcp`/config surfaces, not Claude `settings.json` MCP payloads |
| artifact root | primary checkout's canonical root via `utilities/artifact-root.sh`; linked-worktree snapshots are read-only |
| worktree cleanup | `preflight.sh worktree-cleanup`; dry-run first, apply only after merge + integrated verification + push |
| routing-contract signal | OpenCode plugin system transform runs `adapters/opencode/bin/preflight.sh prompt-signal [cwd] [session-id]`; run it manually when plugins are unavailable |
| harness status snapshot | Run `adapters/opencode/bin/preflight.sh status [cwd] [session-id]` for read-only artifact, notes, worktree, and git-risk signals. This does not replace OpenCode native model/context/session UI |
| token self-regulation v2 | Plugin `chat.message` → shared `utilities/token-budget.py --adapter opencode --format hook --message-stdin --record-accounting` (Phase 1 transition directive + Phase 2 accounting, adapter `opencode`); `kv`/`json` remain the L2 diagnostics. The Phase 3 isolated experiment CLI is not projected; no activation flag or runtime-config mutation |
| adapter readiness | Run `adapters/opencode/bin/preflight.sh doctor` to check manifest freshness, native projections, and boundary rules in one command |
| headless dispatch | Tool-contract check: `adapters/opencode/bin/preflight.sh headless --check <worktree>` verifies the worktree, `opencode run` availability, and installed OpenCode runtime projection (`hearting`, native Skills path, native Agents, native Commands, and guard plugin). Use `adapters/opencode/bin/preflight.sh dispatch --dry-run|--register|--start --worktree <path> --slug <slug> --capability <name> --capability-mode <mode> [--worker-mode <family/mode>] --qa <level> [--agent <agent>] (--model-profile <deep|balanced-deep|light|mini> [--model-role <portable-role>]|--model-role <portable-role>|--model <model> --variant <variant>|--inherit-model-settings)` to build the command and register open jobs. The optional worker mode is a non-owner projection that must equal the selected portable unit; `_kernel/owner` rejects a stage mode and accepts a route-sealed owner profile alone. Route-bound profiles select the complete user `~/.config/opencode/agent-config/models.conf` when valid and otherwise the complete shipped `config/models.conf`. Installation seeds the user copy once and never rewrites or removes it. Caller model/variant replacement is rejected, and substantive registered `mini` is denied. OpenCode declares its own `balanced-deep`, `light` and `mini` tiers (no deep tier: `deep` and `top` collapse onto balanced-deep), records `profile_granularity` per profile (`full`, `collapsed-deep-to-balanced-deep`, `collapsed-balanced-to-light`, `collapsed-top-to-balanced-deep`), applies a route-sealed `compose --pin` model (`model_source=pin`), V1 omits `--variant` for `runtime-default`; V2 omits the `#variant` suffix. Registry/Fleet rows keep capability mode, worker mode, role, profile, tier, and granularity separate. `--start` reruns the same runtime projection check before launching. Use `liveness` while waiting and `harvest --mark-done` after main-session harvest; merge and cleanup remain outside the wrapper |
| QA policy mapping | `adapters/opencode/bin/preflight.sh qa-policy <level> [code|research|doc|general]` maps portable QA levels from `core/CONVENTIONS.md` to OpenCode assurance scope, selected-pass reviewer budgets, external-adversary requirements, max rounds, and inline fallback reporting. `stage_graph_selector=explicit-graph-or-intensity-default` means these budgets do not open stages or depth by themselves |
| material browser fetch | Tool-contract check: `adapters/opencode/bin/preflight.sh browser-fetch --check <url>` verifies rendered browser access through the adapter-owned Playwright launcher before using `roles/units/material/browser-fetch.md`. Exit 69 means the local browser stack is unavailable |
| material data script | Tool-contract check: `adapters/opencode/bin/preflight.sh data-script --check <script.py>` verifies generated Python analysis scripts through the adapter-owned launcher before using `roles/units/material/data-script.md` |
| material figure generation | Tool-contract checks: `adapters/opencode/bin/preflight.sh figure-gen --check <script.py>` verifies generated matplotlib/seaborn scripts; report spectrograms additionally require `figure-gen --verify-report <manifest.json> <report.md>` for metadata, claim-evidence, scale, and hash-bound visual-review QA before using `roles/units/material/figure-gen.md` |
| material PDF extract | Tool-contract check: `adapters/opencode/bin/preflight.sh pdf-extract --check <file.pdf>` verifies local PDF text extraction through the adapter-owned launcher before using `roles/units/material/pdf-extract.md`. Exit 69 means the local extractor is unavailable |
| material web image search | Tool-contract check: `adapters/opencode/bin/preflight.sh web-image-search --check <query>` verifies that `OPENCODE_WEB_IMAGE_SEARCH_CMD` or `AGENT_WEB_IMAGE_SEARCH_CMD` provides a local image-search command before using `roles/units/material/web-image-search.md`. Exit 69 means no provider is configured |
| QA security review | Portable read-only persona: `roles/units/qa/security-review.md` is consumed with OpenCode file and git diff tools. Do not project or invoke Claude `/security-review` |
| QA verification runner | Tool-contract check: `adapters/opencode/bin/preflight.sh verification-runner --check -- <command>` verifies explicit QA/test commands through the adapter-owned runner before using `roles/units/qa/test.md` |
| research claim verify | Tool-contract check: `adapters/opencode/bin/preflight.sh claim-verify --check <claim>` verifies that `OPENCODE_CLAIM_VERIFY_CMD` or `AGENT_CLAIM_VERIFY_CMD` provides an external verification command before using `roles/units/research/claim-verify.md`. Exit 69 means no provider is configured |
| design post-write verification | `core/HOOKS.md` defines the invariant; run `adapters/opencode/bin/preflight.sh design <file>` after design HTML writes |
| design visual harness | Tool-contract check: `adapters/opencode/bin/preflight.sh visual-harness <file.html>` runs the adapter-owned render/screenshot/console wrapper. Inspect the reported screenshot before claiming visual completion. Do not project Claude Design MCP files into OpenCode |
| memory injection | OpenCode plugin system transform runs `adapters/opencode/bin/preflight.sh memory [cwd] [session-id]` once per session, again after a compaction, and re-emits the cached block on every model call, because a system-transform block only lives for the one call it decorates; run it manually when plugins are unavailable |
| memory candidate exposure and deeper retrieval | OpenCode captures the current user prompt in plugin memory, runs `preflight.sh candidates` once for that turn, and re-emits the result on every model call of the turn (see ADAPTATION "Delivery channel"). The result is capsule-only, active current-project/global, and bounded to three headlines/IDs and 600 UTF-8 bytes. The same-turn message ID goes into the receipt, which no material change waits on. The prompt is never written to disk and is dropped at `session.deleted`. The model decides relevance and reads full records; explicit `recall` remains available for deeper search and after a hook failure; `recall-gate` can record that decision. |
| oncall briefing injection | OpenCode plugin system transform runs `adapters/opencode/bin/preflight.sh briefing [cwd]`; run it manually when plugins are unavailable |
| loop guidance | `adapters/opencode/bin/preflight.sh loop-info <oncall|note|study|drill|runtime-watch>` reports whether a loop has an OpenCode manual contract, unsupported executable projection, or missing native implementation; `note` is application-owned and the harness exposes only the optional app-neutral `artifact-sink` port |
| capability mapping | `adapters/opencode/bin/preflight.sh capability-info <capability>` reports OpenCode's native Skill/command realization and instruction-only or tool-contract status; root Skill compatibility references are not projected and report `compat_reference=not-projected` |
| model role mapping | `adapters/opencode/bin/preflight.sh role <portable-role>` resolves portable model roles through OpenCode adapter environment variables |
| mode mapping | `adapters/opencode/bin/preflight.sh mode-info <family/mode>` reports whether a mode is portable, tool-contract, or unsupported for OpenCode; tool-contract and unsupported adapter-coupled modes include machine-readable `tool_contract`, optional `tool_contract_check`, `runtime_surface`, and `fallback` fields |
| memory sync | None at `session.idle` (D-82). `mem.py` exchanges in the background after writes and stale reads; A compaction keeps the candidate display history. No automatic distiller (D-78) |
| memory store | `tools/memory/{mem.py,protocol_v2.py,git_exchange_v2.py,sync_v2.py}` are runtime-neutral |
| permission model | OpenCode native `permission` config (`allow`/`ask`/`deny` per tool, per-agent override); adapter documents recommended rules, not a harness guard replacement |
| statusline | OpenCode 2 TUI footer is native; outside the session shell the official `prompt.footer.status` slot adds Hearting's answer wait (`◑답 대기 N`), open route and waiting session-tidy result from `utilities/human_wait_state.py --statusline` (the helper Claude's status line reads); under the shell the panel shows them and the slot draws nothing. No user shell statusline script |

## Tool Projection

`opencode_setting/tools` intentionally points at `adapters/opencode/tools/`,
not the full shared `tools/` directory. The adapter currently exposes only
tools that OpenCode wrappers use directly:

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

Harness development tools and Claude-coupled helper surfaces such as
`build-manifest.py` and `web-bundle` stay out of the OpenCode projection until
OpenCode has a documented runtime realization for them. The shared `design-mcp`
package is not projected wholesale; OpenCode exposes only the adapter-owned
visual harness launcher.

## Utility Projection

`opencode_setting/utilities` intentionally points at
`adapters/opencode/utilities/`, not the full shared `utilities/` directory.
The adapter currently exposes only utility files that OpenCode wrappers or
docs use:

- `agent-home.sh` (OpenCode-owned wrapper; no Claude runtime-home fallback)
- `artifact-root.sh`
- `agent-worklog-state.sh`
- `harness-status.sh`
- `dispatch-route.sh` (read-only SD-23 selector; returns model `unknown` until an OpenCode probe exists)

Claude-specific helpers such as the shared `dispatch-liveness.sh` stay out of
the OpenCode projection. OpenCode exposes its adapter-owned liveness command
through `adapters/opencode/bin/preflight.sh liveness [jobs.log]`, backed by
`~/.local/share/opencode/opencode.db` session metadata and update times.
OpenCode also exposes `adapters/opencode/bin/preflight.sh harvest` for
registry-only status and selected `open` to `done` updates. It intentionally
does not merge branches or delete worktrees.

## Native Skill Projection

`adapters/opencode/skills/` contains OpenCode-native Skill projections generated
from `capabilities/*.md`:

All core projections are generated and checked through one command:

```bash
python3 tools/generate.py --check
```

Expose them to OpenCode through `opencode_setting/opencode-skills`, not through
a `skills/` projection. The plain `skills/` name is reserved for historical
Claude compatibility references.

## Native Agent Projection

`adapters/opencode/agents/` contains OpenCode-native Agent projections
generated from portable role profiles in `roles/README.md`. They declare
`mode: subagent` and defer concrete model/variant selection to
`adapters/opencode/bin/preflight.sh role <portable-role>`:

They are covered by `python3 tools/generate.py --check`.

Expose them to OpenCode by symlinking each generated `*.md` file into
`$HOME/.config/opencode/agent/` or a project `.opencode/agent/` directory,
using `opencode_setting/opencode-agents` as the projection source. Do not expose
`adapters/claude/agents/` as OpenCode-native agents.

Activation (`harness runtime activate|refresh`) renders these agents with the
shared `utilities/native_agents.py` from the `models.conf` the OpenCode home selects
(`sync-native-agents.py --runtime-home <home> --json` plans, it writes nothing):
a render equal to the shipped file stays a symlink, a differing one is written
as an activation-owned regular file, and an agent whose model is main-session-only
in that config gets no file. Keep your own agents under other names.

## Native Command Projection

`adapters/opencode/commands/` contains OpenCode-native command projections
generated from portable `capabilities/*.md` specs. Each command includes
OpenCode's `$ARGUMENTS` placeholder so runtime command arguments are visible to
the portable capability contract:

They are covered by `python3 tools/generate.py --check`.

Expose them to OpenCode by symlinking each generated `*.md` file into
`$HOME/.config/opencode/command/` or a project `.opencode/command/` directory,
using `opencode_setting/opencode-commands` as the projection source.

## Native Guard Plugin Projection

```bash
node --check adapters/opencode/plugins/hearting-guards.js
```

Expose it to OpenCode by symlinking the generated projection into a project or
global plugin directory:

```bash
mkdir -p .opencode/plugins
ln -sfn "$AGENT_HOME/opencode_setting/opencode-plugins/hearting-guards.js" .opencode/plugins/hearting-guards.js
```

The plugin bridges to `adapters/opencode/bin/preflight.sh`; it does not copy or
invoke Claude hook files. Keep explicit `preflight.sh` calls as the fallback
path for runtimes or invocations where plugins are disabled. When a runtime
loads a copied plugin file instead of a symlinked projection, set `AGENT_HOME`
to the harness repo so the plugin can resolve `adapters/opencode/bin/preflight.sh`.

## Runtime Home Projection

Target layout:

```text
$HOME/hearting/             # canonical neutral repo
$HOME/.config/opencode/     # OpenCode global config home
$HOME/.local/share/opencode/  # OpenCode data home (DB, logs, snapshots)
```

OpenCode runtime state such as `auth.json`, `opencode.db`, logs, snapshots,
and tool output should stay under `$HOME/.local/share/opencode` and
`$HOME/.config/opencode`. The neutral harness should be referenced from
OpenCode through the auto-loaded bootstrap file described below. At minimum,
the OpenCode adapter should expose a stable pointer back to the neutral repo:

```text
$HOME/.config/opencode/hearting -> $HOME/hearting
```

OpenCode auto-loads `AGENTS.md` from the global config home, so the bootstrap
is delivered by that link and the config carries no `instructions` entry for it:

```text
$HOME/.config/opencode/AGENTS.md -> <active harness source>/adapters/opencode/AGENTS.md
```

`harness runtime activate` owns that link and points it at the active immutable
release/snapshot. Adding the same bootstrap to `instructions[]` as well loads it
twice — OpenCode dedupes instruction sources by resolved path, so the projection
and the link count as two different sources (`core/ADAPTATION.md §6.1`). Only a
config home without that link needs the entry, which is why
`harness install opencode` merges it only when the link is absent.

Further OpenCode-specific files can be added under `adapters/opencode/` and
symlinked or generated into the config home as the adapter matures.

## Model Role and Execution-Profile Mapping

OpenCode uses `provider/model-id` strings and a `variant` (verified 2026-09-30 with
`opencode run --format json --variant <v>` against each declared tier's model; the
supported values per model are recorded in `config/models.conf`; the wrapper omits
`--variant` only when the resolved value is `runtime-default`). There
is no numeric effort axis. Behavioral roles resolve through `preflight.sh
role`, while route-bound registered work carries one of these sealed profiles:

| Model profile | OpenCode realization | Granularity |
|---|---|---|
| `deep` | configured **balanced-deep** tier (its declared variant, `xhigh`) | collapsed (`collapsed-deep-to-balanced-deep`): OpenCode declares no deep tier, and the shipped `dispatch-defaults.yaml` keeps OpenCode out of the deep band, so it takes deep work only when explicitly requested (`--owner opencode`, `--pin`) |
| `balanced-deep` | configured balanced-deep tier (variant `xhigh`) | distinct |
| `balanced` | configured light tier (variant `max`) | collapsed to `light` (`collapsed-balanced-to-light`) |
| `light` | configured light tier (variant `max`) | distinct |
| `mini` | configured mini tier (the light model, variant `high`, one step below light) | distinct variant; lifecycle/micro-only, substantive dispatch-depth-1/2 work is rejected |
| `top` | configured balanced-deep tier | collapsed to `balanced-deep` (`collapsed-top-to-balanced-deep`): this account has no model above it, so a route that sealed the `top` exception profile for its owner (or, at `strong`+, a person-named depth-2 stage worker or review/verification leg) still runs here, typed as a demotion; the wrapper refuses `top` without that route, and no `--model` override runs under the `top` label. `--inherit-model-settings` follows the rule every adapter shares: it is refused while `CFG_MAIN_SESSION_ONLY_MODELS` names a model, and the shipped file declares none, so it is accepted here. A user copy that declares the key gets the same main-session-only refusal as Claude and Codex (receipt `main_session_only_policy=declared|absent`) |

The portable policy assigns `balanced-deep` to quick one-shot conduction and `deep` to
every standard+ owner. OpenCode preserves those sealed labels, but its current
runtime realization maps both to the configured balanced-deep tier and reports that
reduced granularity explicitly. A route can choose another OpenCode model once with
`compose --pin <owner|frame|worker|review>=opencode:<provider/model>[@<variant>]`; the
wrapper then reports `model_source=pin`.

Non-route role compatibility overrides remain explicit and config-derived:

```text
AGENT_MODEL_FAST
AGENT_MODEL_DEEP
AGENT_MODEL_EXTERNAL
AGENT_MODEL_ORCHESTRATOR
AGENT_VARIANT_FAST
AGENT_VARIANT_DEEP
AGENT_VARIANT_EXTERNAL
AGENT_VARIANT_ORCHESTRATOR
AGENT_EXTERNAL_CMD
```

The adapter reports reduced profile granularity instead of claiming four-step
parity, and it omits a `--variant` argument for `runtime-default`. Environment
role overrides remain available outside a route; they cannot replace a sealed
profile. `external adversary` remains unavailable unless
`AGENT_MODEL_EXTERNAL` or `AGENT_EXTERNAL_CMD` provides independent execution.

## Compatibility

OpenCode creates new project artifacts under the root returned by
`utilities/artifact-root.sh`. Linked task worktrees use the primary checkout's
canonical root. The dispatch wrapper injects `AGENT_ARTIFACT_ROOT` and adds
`permission.external_directory` allow rules for that path.

OpenCode should resolve harness-home paths through `AGENT_HOME` or the
OpenCode-owned `utilities/agent-home.sh`. Some shared legacy tools still accept
`CLAUDE_HOME` as a migration alias, but OpenCode-owned wrappers should not use
it as their runtime-home fallback.

Claude Code-specific files remain valid as implementation references, not as
OpenCode bootstrap files:

- `CLAUDE.md` contains Claude Code routing and response rules.
- `adapters/claude/settings.json` registers Claude Code hooks and permissions.
- `skills/*/SKILL.md` is still Claude Skill format; start from
  `capabilities/README.md` for portable meaning. OpenCode auto-loads
  `~/.claude/skills/` as a compat convenience, but the adapter must not depend
  on it.
- `adapters/claude/statusline.sh` targets Claude Code's statusline contract.

For native OpenCode surface checks, disable the Claude compatibility autoload:

```bash
OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=1 \
OPENCODE_CONFIG_CONTENT='{"skills":{"paths":["/path/to/hearting/opencode_setting/opencode-skills"]}}' \
  opencode debug skill --pure
```

When porting a behavior, copy the underlying invariant from `CORE.md`,
`WORKFLOW.md`, `CONVENTIONS.md`, or `OPERATIONS.md`; then map it to OpenCode's
tool, permission, agent, and session model.

### SD-88 demand selection

`preflight.sh compose --profile-demands demands.json` (Codex/OpenCode) and the
portable `utilities/capability-route.py compile|compose` consume the same JSON map:
keys are realized node IDs or `__owner__`, values are full schema-v1 demands with
both axes, reasons and evidence references. `--explicit-profiles profiles.json`
uses a matching map and cannot bypass the judgment floor. Custom unit recipes
provide `profile_demand` on every ad-hoc unit. Missing fields fail closed.

### SD-165 part tokens

`stages [--capability <name>] [--json]` prints the part catalog a graph is
assembled from: every stage as `capability:stage` with its one-line summary,
inputs and outputs, `unit_choices`, `shareable`, `start_approval`, optional parts,
and the parts of other recipes this host can borrow. `compose --shape team --graph` accepts a
host stage id or a shareable `capability:stage` (for example
`inspect,autopilot-research:retrieval,autopilot-research:synthesis,report`); a
borrowed part is written under `parts/<capability>/<stage>/` inside the host's own
artifact scope. Claude reaches both through `adapters/claude/bin/capability-route.py`,
Codex and OpenCode through `preflight.sh compose|stages`; every surface forwards
the arguments unmodified and prints the same output.

A shape-omitted `--graph` is a frame routing hint. Assemble `team` routes only
for a frame brief or person-named stage list; follow the shared
[WORKFLOW §0.2.1 guidance](../../core/WORKFLOW.md#021-shape-before-preset-sd-135).

The five portable profiles are deep, balanced-deep, balanced, light and mini.
Concrete defaults and generated native agents come from this adapter's
`config/models.conf`; runtime loading selects the user's whole file first.
A missing balanced row is derived only from that user's light row in memory;
explicit settings win, and other missing required keys retain whole-file fallback.
OpenCode reports collapsed-balanced-to-light and preserves its full light budget.
No install/update/reapply/uninstall writes the normalization back. Source checks
do not activate an installed release or change an in-flight sealed route.

The plugin retains `experimental.chat.system.transform` for lifecycle context and `tool.execute.after` for spec-read observations and `preflight.sh design` checks.

## Window contract

Every pane Hearting opens comes from `open_pane` in `utilities/terminal_surface.py`:
`hearting run peer-steward start <name> --kind <harness>` for another session,
`hearting run pane open <command>` for a command output pane, main recovery, and
Fleet `--window`. Peer start and recovery stay on the checked Herdr reference;
`pane open` and Fleet use the caller's verified Herdr pane, then the tmux server
`$TMUX` names, and otherwise open nothing and print the command line (exit 0).
It fills the calling tab's 2×2 grid without focus: right, right-column down,
then remaining-column down, each at ratio 0.5. A full or irregular tab reuses
an agent-free, idle shell with an empty prompt, then the newest other tab with
room, then opens one unfocused tab, except that a peer start with a reference
pane finishes inside that tab — grid cell, empty shell, then a split of the
reference pane — and does not fill another tab or create one. `--beside` fixes
the reference tab; `--pane` keeps explicit pane reuse. No pane move or extra flag
is needed. The shared contract is `core/OPERATIONS.md §5.14`.

## Fleet background shell rows

For OpenCode V2, Fleet recognizes only an exact `shell` invocation whose
documented input sets `background: true`. Completion of that tool invocation is
not completion of its background process. The current V2 reader preserves
mutable row updates and reports process/output as unknown until native evidence
exposes those facts. OpenCode V1 Bash records do not establish V2 background
semantics; Fleet reports that limitation instead of treating stale `running`
records as live. See [V2 Shell](https://opencode.ai/v2/docs/tools/#shell) and
[V1 bash](https://docs.opencode.ai/docs/tools/#bash).

## Runtime compaction tidy

Hearting records the exact native session's compaction boundary only. Native compact hooks add no card instructions, card or memory request, clear, or automatic continuation; a main session's compaction gets at most one line asking for the summary in the declared non-English language, when there is one. Registered workers retain their separate stage-ledger flush and re-anchor behavior.

Manual `정리만` / `--no-clear` saves the card and queues memory work while retaining the conversation. It does not shrink context or prevent native automatic compaction.

### Session route waiting

OpenCode 2.0.32's official `prompt.footer.status` TUI slot displays
`◑답 대기 N` while this session waits for an answer, `route N · stage` from
the same current/open route projection as Fleet OVERVIEW, and a waiting
session-tidy result line, the same three Hearting items Claude's status line
shows from the same helper. It draws nothing under the session shell, whose
panel shows them. The existing terminal identity entry owns the slot and its cleanup.
It reads Hearting's private display cache outside rendering; the existing
answer-wait producer refreshes exact requested sessions every 30 seconds.
Missing/stale data and sessions without an open current route show no badge.
This adds no model input or server SDK calls.

The interface was checked against the [official TUI plugin documentation](https://opencode.ai/v2/docs/build/plugins/cli/).

After a managed install/update commits, the shared managed-observer lifecycle
may hand off one exact old answer-wait cache producer to the activated release.
It requires the same UID/state root, exact command and PID birth, and the actual
projection flock. It sends one pidfd-bound SIGTERM and starts the new producer
only after acquiring that lock; ambiguous/current/foreign/unverifiable or slow
producers are left alone. Rendering never performs this handoff.

New installations enable the shared session shell for new Claude, Codex and OpenCode
terminals. Updates preserve existing choices and older absent policies. Use
`hearting session shell disable` to restore native launch behavior, or
`hearting session shell enable` to enable it again. Existing sessions keep running.
