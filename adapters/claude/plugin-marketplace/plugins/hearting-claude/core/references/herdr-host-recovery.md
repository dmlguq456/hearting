# Herdr host recovery (snapshot, check, list, restore)

When a host stops or freezes repeatedly, memory sync and shared project files carry neither the Herdr
workspace layout, the native conversations, nor the dispatch state (the attempt registry and what a route is
continued from). `hearting session recovery` closes that gap with two stores that have different jobs, and never
replays a command or transfers a live process.

| Store | Holds | Where | Moves by |
|---|---|---|---|
| **Portable record** (`hearting.herdr-recovery-record/v1`, at most 64 KiB) | workspace → tab → split layout, per-pane cwd, per-pane runtime → exact native resume ID → mapping status, per-pane conversation status, source facts, a content digest of that portable state, a pointer to the newest full generation (generation + manifest digest) and when that generation was saved | the memory store and the private Hearting memory exchange, in a place that is overwritten: one file per server on `<exchange-branch>-recovery/<replica-id>`, outside the memory operations. Per `identity/endpoint` it holds the newest record and the last record of each of up to three earlier boots | `mem sync`, and after a write a background pass of this file alone |
| **Generation bundle** | Herdr's saved `session.json` as captured, the original Claude/Codex conversations in pieces of 8 MiB, an OpenCode `export` per conversation, the dispatch state, a manifest with size and SHA256 per member | the restricted backup root (`backup_path`) | the mounted private storage |

The record is built from an explicit allowlist and rebuilds the layout and the native-ID mapping without reaching
the source host or the restricted store. It never carries transcripts, terminal output or history, argv or
commands, environment, credentials, or raw Herdr JSON, and an oversize record is refused, never truncated. It is
published only after the generation is complete and verified, so background sync never advertises a partial
backup, and an older record can never replace or outrank a newer one for the same source. A record dated ahead of
the clock (taken while a clock was wrong) counts as older than any that is not, when a save is written and when
records of several servers or releases are compared, so it holds nothing back. It is not a memory record,
so routine recall never sees it; `mem recovery-records` is its only reader.

**Earlier boots.** A record saved after a reboot does not remove the one from before it: the first write of another
boot keeps the held record as that boot's last one, and three earlier boots are kept, so two reboots in a row with
nearly empty layouts do not push out the one needed. Saves of the same boot replace each other; a save whose boot
cannot be told counts as one boot of its own, so it does not cost the record before it. The boot marker is stored beside the record, not in it. `list` shows each earlier one under its
source (generation name, when it was captured, panes and conversations, whether the store has it), and `restore
--record SOURCE --generation NAME` restores from it. Without `--generation` the newest record is used; when an earlier
one holds more resumable conversations, a finding names it and the command. An earlier generation is kept only as
long as the retention settings below keep it.

A server still on a release that writes the record as a memory record (type `herdr-recovery-record`) is read along:
for each source the newer of the two (`captured_at`) is used, and one in each place is not a conflict.

Commands (all accept `--json`; `backup_path` is the restricted store, `runtime_path` the Herdr state, native homes
and cwd):

```text
hearting session recovery snapshot [--session NAME] [--source-root P | --session-json P] [--backup-root P]
                                   [--keep-recent N --keep-daily D] [--publish-record] [--layout-only]
                                   [--cadence [--force] [--coalesce-seconds S] [--max-defer-seconds S]
                                              [--transcript-interval-minutes M]]
hearting session recovery check    (--bundle P | --latest [--session NAME] [--max-age-minutes N] [--require-complete])
hearting session recovery list     [--max-age-minutes N] [--fetch | --no-fetch]
hearting session recovery restore  (--bundle P | --record SOURCE [--fetch | --no-fetch]) --into NEW_ROOT
                                   [--generation NAME] [--apply [--enable-native-resume --source-fenced]]
```

* **Source path.** `--session-json` > `--source-root` (or `HEARTING_RECOVERY_SOURCE_ROOT`) > `herdr session list
  --json` > the XDG default (`$XDG_CONFIG_HOME/herdr`, named sessions under `sessions/NAME`). `HERDR_CONFIG_PATH`
  alone does not relocate Herdr's state. Reading is read-only: the live server's state is never moved, locked or
  written, and Herdr 0.6.6 schema `version 3` is the only schema read; any other version is refused as
  `unsupported-schema`. An unset sidebar width or divider position may be saved as `null`. Recovery
  omits those optional preferences from its portable state and Herdr uses its defaults on restore.
* **Backup root.** `--backup-root`, else `HEARTING_RECOVERY_BACKUP_ROOT`; nothing else is guessed. Unset is
  `backup-root-unresolved`, a missing mount `backup-root-unavailable` (both exit 3), a repository or report tree, or
  a root not owned by you or writable by others, `backup-root-insecure`. Each generation lives in
  `<root>/<identity>/<endpoint>/gen-…`, where the identity is short hostname plus a machine-id digest derived at
  run time, directories are 0700 and files 0600. A generation is renamed into place only once every file it
  lists is there at its whole size; a failed or partial run leaves the previous generation as the newest one.
* **The store may be slow to read.** Saving and `check --latest` never read back what a generation holds: digests are
  counted while a file is written, what did not change is recognized by the size and digest of the file on this
  host and hard-linked, and the scheduled check compares the manifest with the file sizes. Every file is read back
  and compared with its digest by `check --bundle PATH`, for a person to run, and by `restore`.
* **Damage in the store.** A conversation with a missing or changed file is named with its pane, ID and file: `check
  --bundle` fails (`bundle-corrupt`, `bundle-inconsistent`), and `restore` leaves out that conversation
  (`conversation-damaged`) and brings back the others. Damage anywhere else still refuses the generation. Generations
  share what did not change, so remove every generation the check refuses; the next save then writes those files from
  this host again.
* **Retention.** `--keep-recent N` keeps the newest N whole generations and `--keep-daily D` also the newest of
  each of the last D UTC days. Pruning runs only after a newer generation was published, inside the same
  namespace lock and namespace, and never removes the newest one; generations with missing or short files are neither
  counted nor deleted.
* **Native IDs.** Every pane's `agent_session` is kept exactly (runtime, `id`, source, value). A reference that
  Herdr itself would drop (duplicate ID, non-ID kind, bad value) is recorded as `mapping-invalid` with its reason.
  So is the ID of a reopened Codex window once Codex names another conversation for that window before its first
  turn (`conversation-changed`). An app-server that does not answer, or a footer a draft or menu hides, is no
  such evidence: the ID stays. Only that pane loses it, not another pane holding the same conversation.
  `mapping-only` means the ID is preserved but no conversation was captured (`payload-not-found`,
  `payload-ambiguous`, `payload-incomplete`, `payload-id-mismatch`, `payload-unstable`, `payload-unreadable`,
  `payload-unsupported`, `payload-skipped`); `resume-eligible` means a verified payload is in
  the bundle. Claude is read from `$CLAUDE_CONFIG_DIR` or `~/.claude`, Codex from `$CODEX_HOME` or `~/.codex`.
* **Conversations of any size, also while they are written.** There is no size limit; a conversation is copied in
  small chunks, never held in memory whole. What was in the file when the copy began is captured up to its last
  complete line, and the next generation catches up. A line inside the file that a stopped host left unreadable
  (NUL bytes) is kept as it is and does not drop the conversation. `payload-incomplete` is left for a file without
  one complete conversation line. A conversation only grows at its end, so a save writes its last piece and the new
  ones and hard-links the full pieces before them: it costs what was added and at most one piece more. One rewritten
  from the start is stored whole again. `restore` joins the pieces into the one original file and compares its digest.
  A store without hard links gets every piece written again in each generation.
  OpenCode v2 is asked through `opencode session export` and `session import`, v1 through `export` and `import`.
* **Dispatch state.** A generation holds `dispatch/` (the attempt registry `jobs.log`, launch inputs, completion
  markers, claims, deliveries) and `human-waits/` of the Hearting state root. Left out: worker homes and runtimes
  (they hold logins, and an owner that ended with its host is replaced by a new conversation), worker logs, lock
  files, login files (by name, with their backup and temporary copies) and a registry row still being appended. Only files new or changed since the previous generation are read and written, into one new
  pack; the earlier packs are hard-linked, and a pack that is mostly outdated is written again. `check` and `restore`
  say how much is held (`dispatch state: …`) or report `workflow-state-not-transferred` with the reason
  (`no-registry`, `skipped`, `state-unreadable`, `older-generation`, `bundle-unavailable`). A state that cannot be
  read never costs the conversations: that generation is `partial`.
* **Versions.** Generations are written as `hearting.herdr-recovery-bundle/v3`; `v1` and `v2` generations, which hold
  a conversation in one file, are still read. The first save after one of those writes the conversations whole once.
  A host with an older Hearting refuses a v3 generation as `unsupported-schema`, so update every host that should be
  able to take over.


## Save cadence (one shared policy, measured ages, no lag promise)

Three phases stay separate in the code, the output and this page. Nothing here promises how soon another host
sees a save; every output reports **measured ages** instead.

| Phase | What it is | Reported as |
|---|---|---|
| **(a) local detection and capture** | A tick reads the saved Herdr state, compares its portable digest, and writes the record and/or a full generation to the restricted store | `saved_age_minutes` (age of the state the record carries), `transcript_saved_age_minutes` (age of the newest full generation), `last_tick_age_minutes` (when a tick last confirmed the save still covers the source) |
| **(b) remote confirmation** | The record waits in the memory store until this server's recovery file is on the remote. The tick starts a background pass and ends without waiting for it. The pass carries that file alone and fetches and folds no memory operation, unless this server has not received from the remote for the memory read interval (10 minutes by default): then it is a full exchange, so an idle server stays current and an operation that failed to go out is sent again; a tick with nothing new starts it again (at most every two minutes) while the record still waits. Every full memory sync carries the file before anything else, so it travels also while a local step fails or the operation exchange fails or is blocked: only a configured remote and its address are needed | `remote`: `confirmed` + `remote_confirmed_age_minutes`, `pending` (queued, not yet confirmed), `remote-not-configured`, or the typed `remote-confirmation-unsupported` (the record came from another host, so only `fetched_age_minutes`, when this store folded it, is known; or memory could not be read). Never guessed |
| **(c) restore-time fetch** | `list` and `restore --record` first run `mem sync` (the existing memory sync command), which receives the other servers' recovery files and then folds recent remote state, instead of waiting for lazy read sync. `fetch` speaks for the recovery files; trouble with the memory operations is a warning beside it (`memory sync: …`) | `fetch`: `fetched`, `fetch-not-configured` or `fetch-failed` with `fallback: local-state`, which says discovery used what the local store already held. `--no-fetch` skips it |

**Portable record cadence (layout + pane → native ID).** `snapshot --publish-record --cadence` is a tick:

* *Change-driven.* The digest of the normalized layout and native references is compared with the last published one.
  Unchanged means exit 0, status `unchanged`: no memory write, no new generation.
* *Coalesced (record tick only).* Coalescing applies to the record tick, `--publish-record --cadence`. Without
  record publication, `--cadence` considers only the transcript interval, so layout changes reach the store no
  sooner than the next full generation. A changed state whose source file changed less than `coalesce` seconds ago is `deferred-burst`
  (exit 0) so a burst of edits becomes one write. A burst never delays the write beyond `max-defer` seconds, counted
  from its first deferral. The write that follows is one record, pointing at the newest full generation.
* *Periodic fallback.* The tick is idempotent and cheap when nothing changed (about half a second on the
  reference host, which includes starting the tool), so the scheduler simply runs it every 60 seconds; see the unit
  below. The interval is the timer's own property and not a command knob.

**Transcript cadence (full generation).** A full generation carries Herdr's raw state and the original conversation
files. It has its own interval (`transcript-interval-minutes`) and is taken only when that interval has passed and
something changed since the last one: the layout, the attempt registry, or the size and mtime of a mapped Claude or
Codex conversation file. OpenCode conversations are exported through its CLI, so there is no cheap marker; an active OpenCode pane
therefore forces a full generation every transcript interval, even when nothing changed (identical exports are
deduplicated by hard link, so the extra generations cost little disk but do cost one export per interval). Because this interval bounds how much of a
conversation is recoverable, report and plan from `transcript_saved_age_minutes`, not from the record age. A
record newer than its generation is valid: panes whose native ID the generation holds restore with their
conversation (an older prefix of it), the others restore as layout with `conversation-unavailable`.
Retention (`--keep-recent`, `--keep-daily`) applies to full generations only.

**Knobs** (flag, else the shared policy environment, else the default; all values of the one common policy, none per host):

| Knob | Environment | Default |
|---|---|---|
| coalesce window | `HEARTING_RECOVERY_COALESCE_SECONDS` | 30 |
| maximum deferral of a burst | `HEARTING_RECOVERY_MAX_DEFER_SECONDS` | 300 |
| full generation interval | `HEARTING_RECOVERY_TRANSCRIPT_INTERVAL_MINUTES` | 30 |
| retention | `HEARTING_RECOVERY_KEEP_RECENT`, `HEARTING_RECOVERY_KEEP_DAILY` | unset (keep all) |
| backup root | `HEARTING_RECOVERY_BACKUP_ROOT` | none (required) |
| tick interval | the timer's `OnUnitActiveSec` | 60 s |

A bad value is refused as `policy-invalid` (exit 64), never guessed. Every tick result echoes the effective knobs.

**A failed or partial capture never replaces the last good state.** A generation is published only once every
file is there at its whole size; a record is written only after its generation verified; a failed publication leaves the last record and the
last generation untouched and the next tick retries. A full generation whose record failed is published by the next
tick as a record pointing at it. A tick that finds the memory store being written by another command, such as a long
exchange, ends as `record-deferred` (exit 0) instead of failing its unit; if that lasts, `check --latest` says `stale`.

**Freshness.** `check --latest --max-age-minutes N` judges the last tick, not the age of the newest generation, so an
idle host with nothing new to save is not stale and a host whose ticker stopped is. `age_minutes` is still the
generation age. The check cannot detect a stopped ticker if it runs inside the ticker's own unit; run it from a
separate unit (below).

**Agents without an ID.** A pane whose agent runs without an `agent_session` has no ID to keep, so only its place is
saved. `snapshot` and `check --latest` ask the running server and say so in one line with its Herdr version
(`layout_only_agents` in `--json`); the exit code does not change. Hearting registers an ID when a session starts,
resumes, clears or compacts, on Herdr 0.7.0 or later. An older Herdr cannot name a pane's process, so none is registered there.

**Triggers.** Only the periodic fallback is wired. Herdr's own integration hook
(`hooks/herdr-agent-state.sh`, Herdr-managed and overwritten on update) acts only at an agent's `SessionStart`: it
never sees a split, a tab or a cwd change, and a per-session-start Python run is not cheap. Hearting's own hooks
are not extended for this either. A systemd path unit on `session.json` would give a faster trigger, but its
behavior against Herdr's write pattern has not been verified here, so it is not offered. No daemon was added.

Operating steps (all reversible):

1. **Every eligible host, one common policy.** Run the tick (`snapshot --publish-record --cadence`) from a systemd
   user timer every 60 seconds, plus a separate watchdog unit for `check --latest`; a failed tick, a missing or
   insecure backup root, or a stale save fails its unit and shows in Fleet's Scheduled view without new polling.
   The backup root, retention and the three knobs above come from the common private agent-config policy as one
   environment file (`~/.config/hearting/recovery.env`, the same content on every host); host name, versions and
   paths are runtime metadata only. Snapshot by hand (no `--cadence`) before maintenance or moving hosts. Hosts
   without a scheduler run the same command by hand. Backup success is not tied to GitHub sync success.
2. **After an outage, on a reachable host:** `hearting session recovery list` already fetches recent remote state
   first (`fetch:` line; `--no-fetch` to skip). `bundle-reachable` means the restricted store holds the full
   generation the record points at, `bundle-unavailable` that only the layout and mapping are available,
   `bundle-mismatch` that the pointer no longer matches. `saved_age` (the record), `transcript_saved_age` (the
   conversations) and `remote` (phase b) are separate; `stale` marks a record older than the policy age.
3. **Dry run (default):** `restore --record SOURCE --into /new/short/root` (or `--bundle`). It writes nothing,
   starts no session, and reports missing runtimes, `cwd-missing`, `worktree-missing`, `conversation-conflict`,
   `native-id-in-live-session`, `conversation-unavailable`, `conversation-damaged`, and the exact reopen command per pane.
4. **Stage:** add `--apply`. It builds one new root that must not exist, never equals, sits inside or contains a
   Herdr state root, and is short enough for a Unix socket: an isolated Herdr config directory holding the rebuilt
   `session.json` (layout, focus, split geometry, cwd, native references), a minimal `config.toml` with
   `resume_agents_on_restore = false`, the staged payloads under `native/`, the dispatch state under
   `xdg-state/hearting/`, `attach.sh`, and `RESTORE.json`. The live state root of this host is never written. It
   copies no credentials, source config, hooks, terminal history or environment. Other config entries stay visible
   to panes through symlinks.
5. **Open the recovered layout:** `NEW_ROOT/attach.sh` starts an isolated Herdr (it clears `HERDR_*` first); live
   sessions and their state files are untouched, and two daemons never share one writable state file. Panes come
   back as shells in their saved cwd; reopen a conversation with the printed exact-ID command.
6. **Native resume (opt in):** only when the source **host** is stopped, not only its Herdr, add
   `--enable-native-resume --source-fenced` (both together). Everything that was running there on the boots up to this
   generation then counts as ended; workers still alive on the source would be started a second time here. That turns on Herdr's native resume in the isolated config, installs the
   verified payloads into the normal native homes by exclusive create (an existing different file is a
   `conversation-conflict` and stays as is; OpenCode payloads go through OpenCode's own import), and writes
   references only for panes whose payload is present, so Herdr launches exactly those IDs and opens them idle.
   Destination credentials are provisioned separately.
7. **Continue the routes:** sessions opened through `NEW_ROOT/attach.sh` use the restored registry
   (`XDG_STATE_HOME=NEW_ROOT/xdg-state`), so a supervisor reopened with its exact ID still owns the work it started,
   and its ordinary `start` continues each route: an owner that was running on the source is closed as `host-reboot`
   and replaced once, and completed stages are reused. That needs step 6: `--source-fenced` is recorded in
   `dispatch/recovered-from.json` as the word that the source host stopped, for the boots it had when the state was
   saved and no later one. Without it those owners stay `process-boot-unverifiable`. Worktrees, artifact roots and
   route files are not in a generation; they must be reachable at the same absolute paths (shared storage).
8. **Rollback:** stop only the isolated endpoint (`NEW_ROOT/attach.sh server stop`), then remove `NEW_ROOT`.
   Installed native payload files can be removed by their path; originals and bundles are never modified.

Give the tick unit no short `TimeoutStartSec`: a full generation of large conversations takes minutes, and a unit
stopped in the middle saves nothing. A oneshot unit has no limit unless one is written.

Scheduler example (user systemd; identical on every eligible host, all policy values come from the shared
environment file, not from this page). `hearting` is the installed command. The tick unit fails, and Fleet's
Scheduled view shows it, when a capture or the record publication fails. The watchdog is a separate unit so it still
runs when the ticker has stopped:

```ini
# ~/.config/systemd/user/hearting-herdr-recovery.service
[Unit]
Description=Hearting Herdr recovery tick (change-driven record, separate full generation)

[Service]
Type=oneshot
# recovery.env: HEARTING_RECOVERY_BACKUP_ROOT=... and any knob above (one shared policy)
EnvironmentFile=-%h/.config/hearting/recovery.env
ExecStart=%h/.local/bin/hearting session recovery snapshot --publish-record --cadence

# ~/.config/systemd/user/hearting-herdr-recovery.timer
[Timer]
OnBootSec=60
OnUnitActiveSec=60
AccuracySec=5s

[Install]
WantedBy=timers.target

# ~/.config/systemd/user/hearting-herdr-recovery-check.service
[Service]
Type=oneshot
EnvironmentFile=-%h/.config/hearting/recovery.env
ExecStart=%h/.local/bin/hearting session recovery check --latest --max-age-minutes 10

# ~/.config/systemd/user/hearting-herdr-recovery-check.timer
[Timer]
OnCalendar=*:0/15
Persistent=true

[Install]
WantedBy=timers.target
```

The upload outlives the tick: it can take minutes on a large store, and systemd stops everything left in a oneshot
unit's control group when its main process ends. The recovery commands therefore start the exchange in a transient
scope of its own (`systemd-run --user --scope`), and the unit needs no `KillMode` setting. Without a user manager
(launchd, cron, a system unit) the exchange starts in its own session, as after any memory write; only a systemd
system unit would still stop it there, so give such a unit `KillMode=process`.

These units pass `systemd-analyze --user verify`; they are an example, not installed by Hearting.
Enable with `systemctl --user enable --now hearting-herdr-recovery.timer hearting-herdr-recovery-check.timer`,
disable the same way with `disable --now`; deleting `cadence.json` in a namespace only makes the next tick write once.

A host with no saved Herdr state reports `source-state-missing` (exit 3); enable the timer only where Herdr runs.
Enable with `systemctl --user enable --now hearting-herdr-recovery.timer`, disable the same way with `disable --now`.

Limits stated plainly: data never backed up cannot be recovered; the record is only as new as the last completed
tick and Herdr's own save of `session.json`, and conversations only as new as the last full generation; no remote
lag bound is stated because none was measured, so read `remote_confirmed_age` instead; OpenCode `export` can be taken while a session writes, so an
unproven consistency window is reported as the payload it produced; sync of the record needs a reachable
exchange remote.
