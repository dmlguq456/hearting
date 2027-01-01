# Overnight Patrol — Read-Only Inspection and Reporting

The on-call loop only inspects and reports. It must not edit, commit, push, install, activate, or write source, generated projections, plugins, runtime config, or memory; its sole permitted write is one report file. The morning discussion desk under D-26 handles human decisions. Reversible, unambiguous work may then run unattended with full disclosure; everything else requires user discussion under D-25 and `loops/README.md`.

## Checks

1. **Git state:** find repositories with `.git` within depth 3 under `{{AGENT_SCAN_ROOT}}`, excluding backups, `node_modules`, and `_layer2*`. For each repository, inspect:
   - an active merge, rebase, or cherry-pick;
   - the dirty-file count;
   - DONE-BRANCH: the current branch is not the remote default branch but is zero commits ahead of it, which usually means the session remained on an already merged branch;
   - prunable worktrees from `git worktree list --porcelain`.
2. **Accumulated minor artifact findings:** if any `*/pipeline_summary.md` under an artifact root—`.agent_reports`, with legacy `.claude_reports` compatibility—contains at least five minor findings since the last audit, recommend `/audit`.
3. **Abandoned experiments:** list entries in `experiments/_RUNLOG.md` still marked ⏳ with no update for at least seven days.
4. **Missing regression drill:** if the newest `<agent-home>` commit is newer than the newest directory under `<agent-home>/loops/drill/results/`, recommend `run.sh --sample 2`. Periodic regression stays light with two random cases; run related cases or the full set only after major behavioral changes such as guard or routing changes. Do not run the drill from on-call. A prose-only wording or heading change may reasonably skip behavioral execution.
5. **Definition and projection drift:** under `<agent-home>`, run `python3 tools/build-manifest.py --check`, the active runtime adapter's `sync-native-* --check`, `tools/check-adaptation-boundary.sh`, and `tools/skill-conformance/check.sh`. Report the check name and first actionable error on failure. README prose requires human review and is not automatically freshness-scored.
6. **Note-loop health and success:** if the latest `=== note run` in `<agent-home>/loops/note.log` is more than 26 hours old, report a likely cron, authentication, or timeout failure. Also inspect its exit state: `=== exit N ===` with nonzero N, or a failure marker such as `401`, `invalid authentication`, `SyntaxError`, `=== FAILED after`, or `=== ABORT:`, is actionable even if the run is recent.
7. **Study-loop health and success:** if the latest `=== study run` in `<agent-home>/loops/study.log` is more than eight days old, report a likely failure for the weekly Sunday job. Apply the same nonzero-exit and failure-marker checks as the note loop. A recent timestamp alone does not establish that a run succeeded.
8. **Dispatch jobs:** list every open entry in `<agent-home>/.dispatch/jobs.log`, the registry defined by `core/OPERATIONS.md §5.10`. Flag a likely orphan when its worktree path no longer exists or the job is older than 24 hours. Flag likely lack of progress when the worktree exists but neither commits nor artifact-root `plans/*/dev_logs` changed in the last 24 hours. Report only; process termination and worktree cleanup require a separate decision.
9. The background exchange that follows a write (and `mem lifecycle --apply`) own working-tier expiration, currently at `WORKING_TTL_DAYS=21`; durable consolidation candidates belong to memory lifecycle reporting rather than an on-call reimplementation.
10. **Complete memory-store diagnosis under D-39:** run `python3 <agent-home>/tools/memory/mem.py doctor`. It performs read-only deterministic checks: integrity, FTS consistency, schema invariants, working-tier size, stale pending records, graveyard consistency, dump freshness, and worker health. Say nothing on exit 0. Copy `[WARN]` or `[FAIL]` items into the report on exits 1 or 2. Do not take corrective action; deletion, consolidation, merge, and graduation remain owned by the session-end curator under D-18. This is distinct from the legacy file-index checker `tools/memory/index-check.sh`.
11. **Runtime-watch freshness:** check syntax for `<agent-home>/loops/runtime-watch.sh` and the newest report time under `{{AGENT_NOTES_ROOT}}/runtime-watch/`. If no report exists within seven days or a recent runtime-policy change is plausible, recommend `runtime-watch --run`. On-call must not itself run network probes, drills, headless sessions, or policy edits. Route interpretation of official primary sources and policy changes into a separate `autopilot-spec`/`autopilot-code` cycle.

## Drill-Promotion Tags

Tag a reproducible runtime-behavior violation—such as a commit during merge, work on a dead branch, or an artifact without prerequisites—with `[drill promotion candidate]`. Collect tagged entries in a final report section. If the user approves promotion, reproduce the situation as a fixture skeleton under `loops/drill/cases_growing/` with `fixture.sh`, `prompt.md`, and `assert.sh`.

## Report

- Write a concise report to `{{AGENT_NOTES_ROOT}}/oncall/<YYYY-MM-DD>.md` in the user's established communication language.
- **One finding = one `## ` heading block** (worklog approvals contract, 2026-07-15): the approvals queue splits reports on exactly-two-hash headings and tracks each block's lifecycle via ✅/❌ markers written back onto the heading line. Findings outside a `## ` block never surface as actionable items. Format: `## <one-line finding — include repository path and branch>` followed by one or two body lines ending with one recommended action. Do not pre-mark headings; markers are written by the approval flow.
- Always write the heartbeat file, even when there are no findings. Use an equivalent of `# Overnight Patrol — <date>\nNo anomalies; all 11 checks passed.` in that communication language, with **no `## ` headings** so a clean patrol contributes zero queue items. A missing file indicates loop failure, not a clean patrol.
- Report facts only. Do not invent numbers or exaggerate; omission is better than a false entry.
