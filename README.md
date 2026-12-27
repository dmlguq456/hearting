<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/hearting-mark-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/hearting-mark-light.svg">
    <img alt="Hearting" src="docs/brand/hearting-mark-light.svg" width="48" height="48">
  </picture>
</p>

<h1 align="center">Hearting</h1>

<p align="center"><strong>Different agents. A consistent way of working.</strong></p>

<p align="center">
<strong>Your way.</strong> Before work you ask for starts, it confirms what you meant. What you corrected and decided is remembered and offered to your next sessions, on any of the three agents (Claude Code, Codex, OpenCode).<br>
<strong>The same everywhere.</strong> Hearting is a layer on top of all three, so the work runs with the same requests, stages, and checks.<br>
<strong>Across sessions, in view.</strong> Sessions on Claude Code, Codex, and OpenCode hand work to each other, and any session can start workers on any of them. Every step shows in the panel and in Fleet (a terminal view of all your sessions), so you can correct it at any point.<br>
<strong>Sound fundamentals, your own way.</strong> Hearting holds to the fundamentals each field agrees on and leaves the rest to you.
</p>

<p align="center">
  <img alt="Claude Code: native" src="https://img.shields.io/badge/Claude_Code-native-D97757?style=flat-square">
  <img alt="Codex: native" src="https://img.shields.io/badge/Codex-native-111827?style=flat-square">
  <img alt="OpenCode: native" src="https://img.shields.io/badge/OpenCode-native-2563EB?style=flat-square">
  <img alt="Platform: Linux and macOS" src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS-4B5563?style=flat-square">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-059669?style=flat-square">
</p>

<p align="center"><strong>English</strong> · <a href="README.ko.md">한국어</a></p>

<p align="center">
  <a href="#hearting-at-a-glance">At a glance</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#one-seat-for-every-session">One seat</a> ·
  <a href="https://dmlguq456.github.io/hearting/fleet.html">Fleet tour ↗</a> ·
  <a href="https://dmlguq456.github.io/hearting/">Website ↗</a> ·
  <a href="docs/FAQ.md">FAQ</a>
</p>

<p align="center">
  <img src="docs/fleet/seat.png" alt="A Claude Code session in project web-api, session [4f]. On the left an illustrative conversation: a request for a rate limit, the intent card, Proceed, the route line, and a partial report from session [b2]. On the right the Hearting panel shows the project and Git state, model and context, and current activity. The route box shows the rate-limiting route (code(team·standard)) at 2/4 execute, its owner and worker, and the partial test report from [b2]. Below are messages, memory, host resources, and usage." width="100%">
</p>
<p align="center"><sub>Session <code>[4f]</code> at work, with its Hearting panel on the right. A route is the staged work this session started. Demo data; the conversation is illustrative.</sub></p>

## Hearting at a glance

Hearting is a workflow layer on top of Claude Code, Codex, and OpenCode.
You keep using your agent CLI. Hearting carries your intent through the start,
work, checks, result, and handoff, even across sessions.

**Why it exists**

- **Keep the work consistent.** Agents vary in ability. Hearting keeps your intent and decisions in charge when work would drift or break the existing flow.
- **Work the same way anywhere.** The agents and resources at hand can change while the workflow and the tools for watching it stay familiar.
- **Help low-cost agents follow through.** A capable model settles the intent and plan (frame). Dispatch gives cheaper workers small steps with checks.
- **Give agents less to remember.** Hearting carries the procedure so agents can follow it without memorizing long instructions.
- **Start with what already exists.** Look first at code, memory, and previous results, and consult outside precedent when needed.

**How a request runs**

- **A small, reversible change** can stay in the current session. The session edits and checks it in place, and Hearting automatically records the changes it observes.
- **Work that needs a route** gets a record of who will do what and how it will be checked. Hearting confirms the scope when required, starts the owner or worker, and runs the checks the route calls for. Results stay available after the session, and dispatched work sends a completion notice back.

| Form | Who does the work |
|---|---|
| `direct` | The current session makes and checks one local change. |
| `unit` | One worker does a focused job such as a lookup or a review. |
| `solo` | One owner carries out the request, with separate checks when the route calls for them. |
| `team` | An owner coordinates workers for the stages the route names. |

| Part | What it does | Where to use it |
|---|---|---|
| Routes and the work registry | Track stages and each attempt to run them. | Fleet **ROUTES** |
| Questions and the panel | Put decisions in one place and deliver your answer to the session that asked. | **Ctrl+]** in the session or Fleet **QUESTIONS** |
| Memory | Bring back corrections, decisions, and preferences when they apply. | `mem recall` or **MEM** in the panel |
| Handoff cards | Carry the goal and remaining work through compaction or into a successor session. | Ask the session for a handoff |
| Messages and supervision | Pass notes and tracked requests between sessions, or watch another session's progress. | Tell the agent which session to ask or watch, and see its links in Fleet **PEERS** |
| Fleet and the panel | Show what is running, waiting, or finished. | `fleet` for the overview, the panel for one session |

Start with [Quick start](#quick-start), or read the [workflow guide](core/WORKFLOW.md) and [maintenance principles](AGENTS.md).

## One seat for every session

The panel follows one session. Fleet draws on the same records for an overview
across Claude Code, Codex, and OpenCode, including dispatched workers.

### The panel beside each session

New installations enable the panel for new interactive terminals on all three
runtimes. The side panel defaults to 40 columns. It shows the project and Git
state, model and context, current activity, questions, routes and requests,
messages, memory, resources, and usage.

**Ctrl+]** opens the panel controls and puts an answerable question first. Use
**Tab** to move between questions, **1–9** to choose, and **Enter** to send.
**STATUS** opens the project status document, and **BACKLOG** opens the work
board. `hearting session shell disable` turns the panel off for new terminals.
See [the panel guide](docs/session-panel.md) for keys, settings, and layouts.

<p align="center">
  <img src="docs/fleet/panel.png" alt="Session [4f]'s window in project web-api with the STATUS button on its REPO row pressed: the project status document in a popup in the middle of the window, with the one line, the decisions needed, what is next, and what closed recently; behind it the conversation and the panel in gray, and on the popup's bottom line STATUS, NOW, ROUTE, and MESSAGES. On the window's last line the working folder and the hearting version." width="100%">
</p>
<p align="center"><sub><b>STATUS pressed</b> — the project's status document opens whole in a popup; the rest goes gray. Demo data.</sub></p>

<p align="center">
  <img src="docs/fleet/panel-focus.gif" alt="Answering a question, step by step, in session [9c]'s window: the first of two questions stands in the panel in a rose-bordered box while keys still go to the agent; Ctrl+] opens it in a popup in the middle of the window, the rest gray; Tab moves to the next question; 2 chooses the second option; Enter sends the answer, the popup closes, and the panel shows answer sent in green with the choice." width="100%">
</p>
<p align="center"><sub><b>Answering</b> — Ctrl+] → Tab → 2 → Enter. Demo data.</sub></p>

### Requests, routes, and questions

| What you see | What it tracks |
|---|---|
| **QUESTIONS** | Requests for your answer or approval. |
| **ROUTE** | Work done here (`direct`) and work launched from here (`dispatch`), with stages and workers. |
| **PEER REQUEST** | Numbered work sent to or received from another session, under `request`. A partial report leaves it open. A final report, rejection, or cancellation closes it. |
| **MESSAGES** | Short notes and replies between sessions. |
| **PEERS** | Links between sessions through messages, requests, supervision, or handoff. |

Ask in your own words, for example, “Ask session [b2] to rerun the API tests on
feat/rate-limit and report back.” The other session can run on any of the three
agents. A report returns to the session that asked, using its runtime's
[delivery path](#runtimes-and-models).

<p align="center">
  <img src="docs/fleet/requests.png" alt="Two panels side by side. Left, the Claude Code session [4f] that asked: in its route box, under the request rule, an arrow to [b2] with its harness, model, and effort, Test run, partial answer, and a finished review, its check mark followed by the arrow it went; under it MESSAGES with a reply from [b2] and a note to [9c]. Right, the Codex session [b2] that was asked: in its route box, under the request rule, an arrow from [4f] with its harness, model, and effort, Test run, partial answer; under it its reply to [4f]." width="80%">
</p>
<p align="center"><sub>The same request in the panel of the session that asked (<code>[4f]</code>) and the one asked (<code>[b2]</code>). Demo data.</sub></p>

<p align="center">
  <img src="docs/fleet/peers.png" alt="Fleet's PEERS: one card per session, grouped by project, with each owner's route and stage marks; below, the five links with their kind and time: a reply from [e8] to [d1], a steer from [4f] to [9c], a steer from [d1] to [e8], the PEER REQUEST from [4f] to [b2], and a reply from [b2] to [4f]." width="100%">
</p>
<p align="center"><sub>PEERS: which session asked, answered, or wrote to which, and when.</sub></p>

Fleet shows each session's requests on its session page and links them in
**PEERS**. Use the agent session to send a request, or see `request`, `report`,
and `show` under [`hearting run peer-steward`](core/OPERATIONS.md).

### Fleet: every session at once

Fleet groups sessions by project and shows whether they are running, stuck,
or waiting for you.

<p align="center">
  <img src="docs/fleet/overview.png" alt="Fleet's OVERVIEW at the same moment: eight sessions in four projects across Claude Code, Codex, and OpenCode. Session [b2] owes [4f] the rest of a half-answered request. [d1] supervises [e8], and [9c] waits for an answer. Below are two open routes, at 2/4 execute and 2/4 eval-asr." width="100%">
</p>
<p align="center"><sub>Fleet's OVERVIEW at the same moment: every session on the machine, by project.</sub></p>

| Screen | What it tells you |
|---|---|
| **OVERVIEW** | Sessions by project, with current activity, open questions, and recent results. |
| **ROUTES** | The form, intensity, current stage, and workers. For example, `code(team·standard) · 2/4: execute`. |
| **QUESTIONS** | What needs your answer, since when, and where to answer. |
| **RESOURCES** | CPU, memory, and GPU use on this machine and configured hosts, with the sessions holding GPU processes. |
| **PEERS** | The linked sessions and the most recent link of each kind. |

<table>
  <tr>
    <td width="50%"><img src="docs/fleet/routes.png" alt="Fleet's ROUTES with the web-api route opened in place: Rate limiting, staged 2/4 with execute running, the owner Opus 5.5 xhigh and the execute worker Sonnet 5.5; its stage boxes plan done, execute running, test and report pending, each with who runs it, when, its gate, and its output; under it the ml-train route at eval-asr."><br><sub><b>ROUTES</b> — <code>[4f]</code>'s route opened in place: its stages and who runs each.</sub></td>
    <td width="50%"><img src="docs/fleet/questions.png" alt="QUESTIONS: one decision a Claude Code session has been waiting on for seven minutes, with since when and how to answer it; one older approval wait from a Codex session; and three questions answered today."><br><sub><b>QUESTIONS</b> — what is waiting for you, since when, and how to answer it.</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/fleet/session.png" alt="A session page: one Claude Code session's state, context gauge, and current activity, its route, the message it sent the OpenCode session [e8], and the GPU it holds."><br><sub><b>Session page</b> — one session's state, context, current activity, routes and requests, messages and linked sessions, and GPU, in the session panel's words.</sub></td>
    <td width="50%"><img src="docs/fleet/resources.png" alt="RESOURCES: two hosts with per-GPU utilisation and memory, the session and command behind each GPU process, and CPU and memory use."><br><sub><b>RESOURCES</b> — per-GPU use and the session and command behind each process.</sub></td>
  </tr>
</table>

The panel and Fleet open each other: **Ctrl+]** and then **f** in a session's
window opens Fleet there, and **Ctrl+]** on a session page in Fleet opens that
exact session's panel. The layout holds in narrow terminals too
([100-column OVERVIEW](docs/fleet/narrow.png)).

```bash
fleet              # the Explorer, full screen (needs curses)
fleet --once       # one snapshot, plain text when piped
fleet --json       # the same state as JSON, for scripts
```

[Fleet details](docs/session-panel.md#fleet-details) covers the controls and
how Fleet gathers its data.

### Why you can trust what it shows

The panel and Fleet read the attempt registry and each runtime's session state.
They can show which worker stalled, and mark unreadable values with `?`.
Actions such as answering a question need your input.

## How a request runs

When a route needs your approval, the start card shows the intent, why it
matters, the scope and its limits, and what counts as done. Choose **Proceed**,
**Edit**, or **Stop**. The confirmed scope travels with the work. If the direction
is still open, the frame proposes a route and its interview can confirm that
scope. Prior approval of the same scope carries forward.

The form says who works. The **intensity** sets the default level of checking.
`quick` is self-checked. `standard`, `strong`, `thorough`, and `adversarial`
call for progressively stronger checks, as the route's stages specify.
The **model budget** sets the model and effort for a role. The regular budgets
are `deep`, `balanced-deep`, `balanced`, `light`, and `mini`, with `mini` for
small supporting tasks. The default two-part frame uses `top`.
See [Runtimes and models](#runtimes-and-models) for choosing actual models.

## Quick start

Use Linux or macOS (Windows under Git Bash is experimental), Git, `curl` or
`wget`, Python 3.11+ with PyYAML, and at least one of Claude Code, Codex, or
OpenCode installed and signed in. CI checks installation on Ubuntu. See the
[Quickstart](docs/QUICKSTART.md#before-you-start) for dependency setup.

```bash
curl -fsSL https://github.com/dmlguq456/hearting/releases/latest/download/install.sh | sh
~/.local/bin/hearting runtime doctor --runtime all --strict
```

For Claude Code only, add `-s -- --runtime claude` after `sh` and use
`--runtime claude` with `runtime doctor`. The release installer checks its
archive's SHA-256 and puts `hearting`, `fleet`, `fleet-monitor`, `mem`, and
`compute-hosts` in `~/.local/bin`. Add that directory to your `PATH` to use
the short commands below. See the [worker permissions FAQ](docs/FAQ.md#what-permissions-do-background-workers-have).

### Your first five minutes

1. **Install** with the two lines above. `runtime doctor` reports missing optional pieces.
2. **Open your agent CLI in a Git project** to see the panel.
3. **Ask for a small change.** “Fix the typo in the greeting output, run the existing test, and show me the diff.” The panel's `NOW` follows the work.
4. **Open another session** and press **Ctrl+]** then **f** to see both in Fleet.
5. **Hand work across.** Ask the first session to have the second rerun the tests and report back, using the second session's number.
6. **Find the results** with `hearting reports` or in the project's `.agent_reports/` folder.

Small edits can stay in place. A route that changes source from a main checkout
prepares a separate Git worktree at `<project>-wt/<name>`, or reuses an approved
task worktree. Follow a worked example in the [Quickstart](docs/QUICKSTART.md).

### Update and status

```bash
hearting runtime status --runtime all   # active release, freshness, and whether a session must restart
hearting update                         # stage and verify a release, switch, roll back on failure
hearting connect                        # which agent CLIs get work, and Herdr: installed, signed in, connected
hearting config status                  # every user-owned config file and its state
hearting session shell status           # whether new terminals open with the panel
hearting session recovery list           # saved Herdr layouts other hosts published (restore: see core/references/herdr-host-recovery.md)
```

`runtime status` tells you what an open session needs after an update. The
installer registers a daily update check where supported. Install a tagged
release with `--no-auto-update` to skip scheduling, or use
`hearting update --version <tag>` to pin and `hearting update --version latest`
to follow new releases again. See the [release policy](docs/RELEASE_POLICY.md).

## Artifacts and memory

Runtimes and worktrees share the project's artifact root, `.agent_reports/`
by default. Recorded workflows can leave results under
`campaigns/<campaign>/<cycle>/artifacts/`, and small changes can go in the
campaign's daily `journals/YYYY-MM-DD.md`. Automatic change records capture
what Hearting saw, including changed files, check commands, and the final reply.
Use `HEARTING_AUTO_RECORD=off` to turn them off. Look for verification results
in the report itself.

`hearting reports` lists results, `hearting open <number or words>` opens one,
and `hearting view` serves a local viewer. Agents use `hearting show <page>`
to hand you an HTML page.

Corrections, decisions, and preferences live in one local SQLite store shared
by all three runtimes. Sessions can start with a short memory summary. An
eligible prompt can surface up to two candidates, and the agent reads an
applicable record in full before using it. Search with `mem recall "naming
convention"`. Memory stays local unless you join an
[exchange](docs/INSTALL_LAYOUT.md#shared-memory-exchange).

When a session tidies itself, it saves a handoff card before compacting with
the runtime's own compaction. See [memory](core/MEMORY.md) and
[session tidy](capabilities/session-tidy.md).

## Runtimes and models

| Runtime | What Hearting adds through the runtime's own discovery paths |
|---|---|
| Claude Code | Skills, agents, commands, and hooks |
| Codex | Skills, custom agents, modes, and hooks |
| OpenCode | Skills, agents, commands, and local guard plugin |

All three share the capability catalog and the panel, requests, and Fleet.
Hearting can place workers and reviews across the runtimes you have installed.
Here is how a peer message or report reaches a session.

| | Claude Code | Codex | OpenCode |
|---|---|---|---|
| With the session shell | The shell can deliver to an idle, empty input | The shell or native thread queue | The shell can deliver to an idle, empty input |
| Outside the session shell | At the next applicable hook callback | Through the session's native thread queue | At the next applicable plugin callback |
| Watch alerts | Via a hook | Via the queue when the watching session is confirmed | Via the plugin when the watching session is confirmed and its carrier is available |

Each runtime maps the budgets to models in `<runtime-home>/agent-config/models.conf`.
Install seeds the user-owned file once. Model entries can follow newer models
in the same family on update or refresh. Use `keep` for a model you want to hold.

```bash
hearting model set codex light <model>[@effort]
hearting model get claude context-window --json
hearting model set claude context-window 800000
```

The shipped context budgets are 800,000 tokens for Claude Code and OpenCode
and 1,000,000 for Codex. These are requested settings for new launches. The
runtime and model can limit actual capacity. See the [model configuration guide](core/MODEL_CONFIG.md)
and the [measured overhead](docs/FAQ.md#how-much-will-a-task-cost).

## Optional features

- **Herdr or tmux** for terminal panes and peer windows. Desktop question notifications can use `notify-send`.
- **Compute hosts** for remote machines in Fleet. `compute-hosts` reads `hearting/compute-hosts.yaml` under `${XDG_CONFIG_HOME:-~/.config}`.
- **Outside artifact tool** for sending finished artifacts to a tool you connect.
- **Memory exchange** between machines. See [Artifacts and memory](#artifacts-and-memory).

## What Hearting does not do

| It does not | Instead |
|---|---|
| Replace your agent CLI | Claude Code, Codex, and OpenCode stay vendor-owned; Hearting adds to them through their own discovery paths |
| Take ownership of credentials, sessions, logs, or runtime databases | Those stay owned by each runtime |
| Edit your shell startup files at install | You add `~/.local/bin` to `PATH` yourself |
| Schedule GPU work or start remote agents just because it is installed | Compute runs only on a host you name |
| Send memory anywhere by default | Memory stays local until you join an exchange |
| Estimate your bill | The panel and Fleet show the usage windows and token counts the runtimes report; that is not a bill or a quota forecast |

## Develop Hearting

```bash
git clone https://github.com/dmlguq456/hearting.git ~/hearting
cd ~/hearting
./tools/install/harness.sh runtime activate --runtime all
git config core.hooksPath tools/git-hooks
```

Shared behavior starts in `core/`, `capabilities/`, and `roles/`; the three
adapters under `adapters/` are equal projections of it, and
[AGENTS.md](AGENTS.md) holds Hearting's purpose and maintenance principles.
After changing a shared definition, run `python3 tools/generate.py` and then
`python3 tools/generate.py --check` and `./tools/check-adaptation-boundary.sh`.
Read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## Documentation

| Purpose | Document |
|---|---|
| Purpose and maintenance principles | [AGENTS.md](AGENTS.md) |
| First task, common questions, contributing | [QUICKSTART.md](docs/QUICKSTART.md), [FAQ.md](docs/FAQ.md), [CONTRIBUTING.md](CONTRIBUTING.md) |
| The session panel: keys, settings, layouts, per-runtime details | [docs/session-panel.md](docs/session-panel.md) |
| How the parts fit together | [MANUAL.md](docs/MANUAL.md) |
| User manual, in Korean | [MANUAL.ko.md](docs/MANUAL.ko.md) |
| Installation and runtime projections | [INSTALL_LAYOUT.md](docs/INSTALL_LAYOUT.md) |
| Releases and versioning | [RELEASE_POLICY.md](docs/RELEASE_POLICY.md) |
| Capabilities and roles | [capabilities/README.md](capabilities/README.md), [roles/README.md](roles/README.md), [roles/MODES.md](roles/MODES.md) |
| Routing and artifacts | [core/WORKFLOW.md](core/WORKFLOW.md), [core/CONVENTIONS.md](core/CONVENTIONS.md) |
| Git, worktrees, dispatch, Fleet, and peer requests | [core/OPERATIONS.md](core/OPERATIONS.md) |
| Memory | [core/MEMORY.md](core/MEMORY.md) |
| Hooks and design principles | [core/HOOKS.md](core/HOOKS.md), [core/DESIGN_PRINCIPLES.md](core/DESIGN_PRINCIPLES.md) |

## License

[MIT](LICENSE)
