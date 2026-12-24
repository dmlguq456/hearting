# Claude Code Adapter

This adapter maps the common agent harness onto Claude Code.

## Entry Points

| Surface | File |
|---|---|
| Session bootstrap | `adapters/claude/CLAUDE.md` |
| Runtime settings | `adapters/claude/settings.json` |
| Runtime worker wrappers | `adapters/claude/bin/` |
| Dispatch registry metadata | `adapters/claude/bin/dispatch-headless.py` records route/depth ownership plus SD-49 `attempt_id`, exact `parent_attempt_id`, PID/start/PGID identity, launch authority, fallback ordinal, checked nested tuple evidence, and the exact summary-owner identity in the inherited canonical global registry. The owner is attached before worker fence release and continues producing early/debounced/final sidecars with Fleet closed. |
| Capabilities | `adapters/claude/skills/*/SKILL.md` |
| Role profiles | `adapters/claude/agents/*.md` |
| Hook scripts | `hooks/`, `utilities/` |
| Status line | `adapters/claude/statusline.sh` |

Fleet is read-only. Interactive Claude summary refresh remains a statusline
lifecycle producer, while registered Claude dispatch uses the attempt-owned
supervisor and `dispatch-reconcile --apply` exact-live recovery contract.
Fleet also reads exact Claude attempt-stream `local_bash` background lifecycle
events when no persistent transcript exists. Task, run, Bash call, full session,
and source generation remain bound; task-set snapshots alone do not create rows,
and native completion remains separate from process liveness.

## Session Notes

The always-loaded `adapters/claude/CLAUDE.md` keeps purpose, judgment, where
to look, and the instruction to follow the next action the runtime prints.
Detail lives here and in the core sections it names.

- Claude hooks realize portable invariants for workflow signals, spec-read
  observations, memory, and design checks. Main-session memory lifecycle does
  not run for workers. Session end never owns destructive worktree cleanup.
- If the memory prompt hook is unavailable, search memory with `mem recall`.
- Use `statusline.sh` only for runtime status.
- Repo-root `skills/` is the canonical Skill authoring tree;
  `tools/sync-entry-skill-layer.py` projects it into `adapters/claude/skills/`
  (generated — do not hand-edit the projection). Claude-native hooks, commands,
  settings, and kernel helper agents live under `adapters/claude/`; behavior
  personas live in the portable unit catalog `roles/units/`.
- Harness utilities run as `hearting run <utility>`; a checkout-relative call
  is for dev activation only (`AGENT_HOME` is that checkout itself).
- Peer-session steering, `peer-steward.py watch`/`wait`/`start`/`prompt`, and
  what `prompted=queued` versus an exact native receipt means are in
  `core/OPERATIONS.md §5.14`.

## Worker bootstrap boundary

Headless dispatch injects the portable kernel and one worker-type fragment.
Masked profiles expose only selected Skills/agents, a small runtime attach
layer, and the selected specialization; they no longer instruct a worker to
read all four main core documents. Worker detail is artifact-only and the
return is the fixed `artifact` / `verdict` / `blocker` envelope. Claude custom
subagents can still inherit the runtime's project/user `CLAUDE.md` hierarchy,
so that residual runtime input is reported separately from profile masking.

## Runtime Mapping

| Core Concept | Claude Code Implementation |
|---|---|
| capability | Skill |
| role profile | Agent |
| adapter bootstrap | `adapters/claude/CLAUDE.md` |
| agent home | `$HOME/.claude` by default; overridable with `AGENT_HOME` or `CLAUDE_HOME` |
| artifact root | primary checkout's canonical root via `utilities/artifact-root.sh`; linked-worktree snapshots are read-only |
| worktree cleanup | `adapters/claude/bin/worktree-cleanup.sh`; dry-run first, apply only after merge + integrated verification + push |
| interactive owner completion | `hooks/dispatch-owner-rewake.py`; `PostToolUse(Bash)` `asyncRewake` arms from the start receipt or the registry's same-session dispatch-depth-1 owner row — never from command text; `Stop` and `SessionStart` (a reopened conversation) watch every unwatched attempt of the session and wake once for the first due. The arm ledger keeps one waiter per attempt and re-arms after the owner's gate closes (SD-129); supervision wakes return their notice claims to the immediate prompt sweep. It waits outside the model and returns one exact-attempt receipt. |
| in-turn records | `hooks/peer-message-record.py post-tool` hands the running turn the notices owed to this session (a due check, a report notice) through the shared sweep the prompt carrier uses, and ACKs what it showed. It carries no completion: the `asyncRewake` hook sends it, and `stop` makes up what the transcript does not show received (a turn cut by Esc or an API error runs no `stop`, so the next prompt does). In a registered owner it adds only the owner's queued corrections |
| steward watch completion | `hooks/peer-steward-rewake.py`; `PostToolUse(Bash)` `asyncRewake` arms only from a same-session `peer-steward.py watch` armed line with `wake=hook`, waits on the watch receipt outside the model, acks it, and returns one exit-2 notice per watch; `hooks/peer-message-record.py prompt` sweeps un-acked receipts at the next prompt if the hook dies |
| memory candidate exposure | `UserPromptSubmit` runs `hooks/mem-recall-inject.sh`: active current-project/global capsule headlines and IDs only, maximum three / 600 UTF-8 bytes, fail-open. The model decides relevance and reads full records. The bridge publishes a same-turn receipt that no material change waits on; explicit `recall` is the fallback search and `recall-gate` can record the decision |
| stage-session capacity | `dispatch-headless.py` projects the portable sub-session axes, phase brief, fixed-file fence, and `_internal/state/<attempt_id>.md`. `PreCompact` flushes the ledger, `PostCompact` re-reads it, and the edit hook denies missing/stale/out-of-list state. Sub-sessions carry `stage_authority=0`; only the dispatch-depth-1 owner aggregates the one stage gate. |

## Runtime Home Projection

Target layout:

```text
$HOME/hearting/             # canonical neutral repo
$HOME/hearting/claude_setting/ # versioned Claude projection
$HOME/.claude/              # Claude Code runtime home
```

Claude Code should see the same files it expects today, but they should be symlinked from the versioned Claude projection where practical:

```text
$HOME/.claude/CLAUDE.md      -> $HOME/hearting/claude_setting/CLAUDE.md
$HOME/.claude/README.md      -> $HOME/hearting/claude_setting/README.md
$HOME/.claude/core           -> $HOME/hearting/claude_setting/core
$HOME/.claude/skills         -> $HOME/hearting/claude_setting/skills
$HOME/.claude/agents         -> $HOME/hearting/claude_setting/agents
$HOME/.claude/hooks          -> $HOME/hearting/claude_setting/hooks
$HOME/.claude/utilities      -> $HOME/hearting/claude_setting/utilities
$HOME/.claude/tools          -> $HOME/hearting/claude_setting/tools
$HOME/.claude/bin            -> $HOME/hearting/claude_setting/bin
$HOME/.claude/statusline.sh  -> $HOME/hearting/claude_setting/statusline.sh
```

Keep Claude-owned mutable state in `$HOME/.claude`: credentials, sessions, projects, history, shell snapshots, cache, daemon logs, and local DBs. Do not move those into the neutral repo.

## Model Role Mapping

The Claude Code adapter maps portable roles from `core/CONVENTIONS.md §2` to concrete models while preserving established operating quality. Shared docs use role names; only Claude-specific frontmatter and Agent calls use concrete model names.

| Portable role | Claude Code mapping | Reproduced behavior |
|---|---|---|
| `fast reviewer` | `sonnet` | Broad cost-efficient coverage, typo, style, cross-reference, structure, and verbatim checks |
| `fast fact-checker` | `sonnet` | Narrow citation, venue, year, metric, and lineage checks against source artifacts |
| `fast writer` | `sonnet` | Short mechanical synthesis of verified artifacts |
| `deep editor` | `opus` | Reader-facing prose written for a person to read: final reports, polish, translation |
| `deep reviewer` | `opus` | methodology, domain expertise, completeness, safety/security, architecture risk |
| `deep maker` | `opus` | Planning, research synthesis, and visual/editorial work requiring high judgment |
| `deep orchestrator` | `opus` xhigh | Stage gates, failover, and evidence judgment for team dispatch-depth-1 ownership |
| `fast implementer` | `sonnet` | Routine implementation and refactoring; escalate complex API/library design |
| `orchestrator` | `sonnet` medium | Balanced mechanical coordination of decided calls, paths, and states |
| `external adversary` | a different reviewer, engine or harness, proven by the adapter (`CONVENTIONS §1`) | Independent hostile review for the `adversarial` intensity pass. The same Codex engine may host a neutral cross-harness parallel leg, but that is a reviewer role, not this hostile role. |
| `external adversary orchestrator` | `sonnet` wrapper | Invoke and summarize the external engine rather than perform the review |

Route-bound registered work uses a second, independent execution-budget axis:

| Model profile | Claude realization | Registered topology use |
|---|---|---|
| `deep` | `opus` / `xhigh` | team ownership, convergence, and highest-risk legs |
| `balanced-deep` | `opus` / `medium` | quick one-shot conduction and subordinate deep-model judgment at lower coordination cost |
| `balanced` | `sonnet` / `high` | long multi-step execution after the decision is settled |
| `light` | `sonnet` / `medium` | routine implementation, verification, reporting, and breadth legs |
| `mini` | `sonnet` / `low` | lifecycle and micro-semantic helpers only; substantive dispatch-depth-1/2 work is rejected |
| `top` | `fable` / `max` | exception above deep: the main-session-only model, reachable only from a route that seals the explicit `top` profile on a dispatch-depth-1 owner, or, at intensity `strong`+, on a depth-2 stage worker or review/verification leg the person named in `--explicit-profiles` (`model_source=profile-top`; the wrapper refuses `top` without that route); no cascade in or out, no `--model` override |

These are the shipped defaults and equal the maintainer's runtime mapping
(2026-09-09 maintainer decision: a runtime value changed by instruction becomes
the shipped default).
The top model is reserved for the main session, so both deep-side profiles ride
`opus` and separate by effort. The deep-tier capacity cascade is `opus -> sonnet`.

The route compiler seals `model_profile`; the wrapper resolves it through the
complete user copy at `$CLAUDE_CONFIG_DIR/agent-config/models.conf` (default
`~/.claude`) when valid, otherwise through the complete shipped
`config/models.conf`. Installation seeds the user copy once and never rewrites
or removes it. The wrapper may also receive the independently sealed
`model_role`. A dispatch-depth-1 `_kernel/owner` is valid with a profile and no
stage `worker_mode`. Non-route jobs retain explicit role/concrete-model
selection. Config-declared interactive-main-only models are rejected before
launch, and so is registered inheritance while that list names a model (one
rule for every adapter, `utilities/model_config.py`). The shipped `CFG_MAIN_SESSION_ONLY_MODELS`
list names `fable`, so a registered headless or native delegated launch of Fable
is refused with a typed reason instead of being silently remapped; the deep tier
launches `opus` there. A user copy with a different list replaces this one whole —
and that list is checked against the *generated* agent definitions, which are built
from the **shipped** file. Restricting a model those definitions pin denies the
matching subagent type outright (`native-subagent-main-session-only-model`), so a
user copy naming `opus` today would deny `deep` and `general-purpose`. The same
mismatch appears for one release cycle whenever the two files are changed and the
new release is not yet installed.

Two `CONVENTIONS §1.1` properties are intensity-independent and this adapter honors them: every review or verification unit carries the refute-by-default adversarial stance (anchored in `CONVENTIONS §1.1` / `roles/MODES.md`; `roles/units/_shared/stance.md` is the single source those units load), and every declared independent group records its realized independence. Registry-v6 groups launch 2–4 blind dispatch-depth-2 siblings atomically, use at least two harness families when `cross-harness` is required, and add asymmetric model profiles and perspectives to reduce correlated error. The hostile `external adversary` pass stays reserved for `adversarial`. If an explicitly requested cross-harness axis cannot be realized, fail loudly; an auto-selected group may use typed same-family degradation while preserving and reporting profile/perspective diversity.

`direct` is inline; a `solo` route is one registered-headless dispatch-depth-1 owner that makes the work itself (at `quick` with no child node; from `standard`, where the kind declares a one-shot review, it starts that kind's verification nodes at dispatch depth 2); a `team` route (`standard+`) uses a dispatch-depth-1 capability owner and, when separable, dispatch-depth-2 `code-plan -> code-execute -> code-test -> code-report` stage workers (`core/CONVENTIONS.md §1`).

## Compatibility

Claude Code projects created before the neutral artifact root use `.claude_reports/`. This adapter recognizes both names at the project-wide canonical root. New projects should use `.agent_reports/`; existing projects can migrate later or keep the legacy directory indefinitely.

For shell code, use `utilities/artifact-root.sh`. In a linked task worktree it resolves the primary checkout, so a tracked local artifact snapshot is never a write target. Headless dispatch passes that exact path with Claude `--add-dir`.

For harness-home paths, use `utilities/agent-home.sh` or the equivalent rule: prefer `AGENT_HOME`, then `CLAUDE_HOME`, then a managed release, `$HOME/hearting`, legacy `$HOME/agent_setting`, and finally the managed-release default path unvalidated (`$HOME/.claude` is the runtime home, not a harness root).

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
`config/models.conf`; runtime loading selects the user's whole file first, and
activation renders the native agents from that selected file
(`utilities/native_agents.py`).
A missing balanced row is derived only from that user's light row in memory;
explicit settings win, and other missing required keys retain whole-file fallback,
except tier keys (`CFG_TIER_<tier>_MODEL/EFFORT`) of a tier that the user copy never
references **and** this adapter's own wrappers never read by name: a release that adds
a tier (2026-09-08 `balanced-deep`) leaves an older complete user copy selected
whole-file, so its own main-only list and tiers keep applying (receipt
`unreferenced_tier_keys`). The role mappers reach `CFG_TIER_DEEP_MODEL` and friends
without a profile, so those keys stay required; the per-adapter list is declared in
`utilities/model_config.py` (`WRAPPER_REQUIRED_TIERS`). A test fails if a wrapper
under `adapters/<adapter>/bin` starts naming a tier the list omits; a consumer that
builds the key name at runtime or lives elsewhere has to be added to the list by hand.
OpenCode reports collapsed-balanced-to-light and preserves its full light budget.
No install/update/reapply/uninstall writes the normalization back. Source checks
do not activate an installed release or change an in-flight sealed route.

A profile value may name a tier (`deep:high`) or an explicit model
(`model/<id>:high`). This keeps existing user tier keys intact when two profiles
need different models. The shipped deep point is the `deep` tier (`opus`/xhigh);
balanced-deep rides its own `balanced-deep` tier (`opus`/medium), so the two
deep-side profiles currently share a model and differ only in effort. The `top`
tier (`fable`/max) is the one exception to `CFG_MAIN_SESSION_ONLY_MODELS`, and
only through a route that sealed the `top` profile for its owner (or a person-named depth-2 stage worker or review/verification leg at `strong`+). A user-selected legacy tier continues to override the shipped profile.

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

## Fleet background Bash rows

Fleet reads Bash `tool_use`/`tool_result` pairs from the exact session
transcript. A native background acknowledgement identifies a task and its
output file; the acknowledgement is not proof that the process is still alive.
Fleet reports a process as alive only when an identity-checked descendant has
the exact writable output-file descriptor. File presence alone is output
evidence, not liveness. See [Claude background Bash documentation](https://code.claude.com/docs/en/interactive-mode#background-bash-commands).

## Runtime compaction tidy

Hearting records the exact native session's compaction boundary only. Native compact hooks add no card instructions, card or memory request, clear, or automatic continuation. Registered workers retain their separate stage-ledger flush and re-anchor behavior.

Manual `정리만` / `--no-clear` saves the card and queues memory work while retaining the conversation. It does not shrink context or prevent native automatic compaction.

New installations enable the shared session shell for new Claude, Codex and OpenCode
terminals. Updates preserve existing choices and older absent policies. Use
`hearting session shell disable` to restore native launch behavior, or
`hearting session shell enable` to enable it again. Existing sessions keep running.

`**strong**` spans in Claude's answers can be drawn red (`#F38BA8` on a dark theme, `#B4233C`
on a `light*` theme; `auto` takes the dark red) for paragraphs, flat or inner lists and a heading
with text under it. Tables (any line with `|`), quotes, code blocks, list shapes it cannot draw
exactly, text that needs its surroundings (indented code, reference definitions, HTML) and answers
past 20,000 characters stay bold only, as does a window that was already open (reopen it). It is a
plugin, `hearting-emphasis-color`, in its own marketplace, `hearting-mods` (not the `hearting`
marketplace that holds `hearting-claude`), and you turn it on yourself; Hearting never writes your
Claude settings and an update does not turn it on. It does not need `hearting-claude`.

```sh
claude plugin marketplace add "${XDG_DATA_HOME:-$HOME/.local/share}/hearting/current/adapters/claude/mods-marketplace"
claude plugin install hearting-emphasis-color@hearting-mods
```

If you tried the earlier test build that listed it as `hearting-emphasis-color@hearting`, remove
that entry first with `claude plugin uninstall hearting-emphasis-color@hearting`; it leaves
`hearting-claude` in place.

The path is the standard standalone install; if you set `HARNESS_DATA_ROOT`, use that store's
`current` instead. Use the `current` link, not a numbered release, so an update uses the new
release's mod with nothing to redo. Reach: every Claude process that reads the same Claude
settings you ran the two commands against (Hearting's shell window, a terminal you open yourself,
`/bg` sessions, `claude -p`); a process with another `CLAUDE_CONFIG_DIR` is not touched, and
Hearting's workers use their own home and never load it. `claude -p` loads the plugin but prints
the same text. If the marketplace folder or the plugin
is gone or damaged, Claude still starts and shows bold only.

Turn it off with `claude plugin disable hearting-emphasis-color@hearting-mods`. Remove it with
`claude plugin uninstall hearting-emphasis-color@hearting-mods`; that deletes only the plugin's own
entry. The `hearting-mods` marketplace entry stays, and so do the plugin cache and the backups
Claude keeps; those are Claude's own and stay until Claude clears them.
`claude plugin marketplace remove hearting-mods` removes that marketplace together with every
plugin installed from it (here only this one). Because the name is `hearting-mods`, none of this
touches `hearting-claude` or the `hearting` marketplace.

Colours: strong is red; inline code keeps Claude's code colour and a link's text takes a link hue
(`blueBright` on dark, `blue` on light). Code blocks, tables and quotes are drawn by Claude itself,
not by this plugin. Codex already draws strong red; OpenCode is out of scope.

## Left arrow stays in the conversation

Claude Code's `←` on an empty prompt sends the conversation to a background
session under a new session id, which the Hearting shell, panel and message
delivery do not follow. An install therefore adds `leftArrowOpensAgents: false`
to Claude's global config file (`~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`;
Claude ignores this key in `settings.json`) only when the key is absent, so a
value you set yourself, `true` or `false`, is never overwritten. `/bg`,
`/background` and `claude agents` still work. To undo it, set it to `true` in
`/config` ("← opens agents") or in that file; later installs keep your value.
Uninstall removes the key only while it is still the `false` the install wrote.
New Claude sessions pick it up for certain; a session that is already open can
pick it up shortly afterwards (it re-reads the file), so restart it if the arrow
still sends it to the background.

The file is rewritten under the same `<file>.lock` directory lock Claude takes
for each of its own saves, so an open Claude's save is never overwritten. If
Claude is saving at that moment the install waits about two seconds, then skips
the key with a report line and the next install tries again. Hearting never
breaks a lock it did not take, never creates the file when it is missing (Claude
creates it; the next install adds the key), leaves a file it cannot rewrite
exactly (for example a number outside the JSON range) as it is, and skips a file
that belongs to another user.
