# Herdr host recovery (snapshot, check, list, restore)

When a host stops (moving4 froze four times), memory sync and shared project files carry neither the Herdr
workspace layout nor the native conversations. `hearting session recovery` closes that gap with two stores
that have different jobs, and never replays a command or transfers a live process.

| Store | Holds | Where | Moves by |
|---|---|---|---|
| **Portable record** (`hearting.herdr-recovery-record/v1`, at most 64 KiB) | workspace → tab → split layout, per-pane cwd, per-pane runtime → exact native resume ID → mapping status, per-pane conversation status, source facts, a pointer (generation + manifest digest) | the private Hearting memory exchange, reserved type `herdr-recovery-record`, one record per `identity/endpoint`, replaced in place | `mem sync` (no new transport) |
| **Generation bundle** | Herdr's saved `session.json` as captured, the original Claude/Codex conversation files, an OpenCode `export` per conversation, a manifest with size and SHA256 per member | the restricted backup root (`backup_path`) | the mounted private storage |

The record is built from an explicit allowlist and rebuilds the layout and the native-ID mapping without reaching
the source host or the restricted store. It never carries transcripts, terminal output or history, argv or
commands, environment, credentials, or raw Herdr JSON, and an oversize record is refused, never truncated. It is
published only after the generation is complete and verified, so background sync never advertises a partial
backup, and an older record can never replace or outrank a newer one for the same source. Routine recall
(`candidates`, `recall`, `inject`, `bootstrap-context`, tidy) never offers it; `mem recovery-records` is its only reader.

Commands (all accept `--json`; `backup_path` is the restricted store, `runtime_path` the Herdr state, native homes
and cwd):

```text
hearting session recovery snapshot [--session NAME] [--source-root P | --session-json P] [--backup-root P]
                                   [--keep-recent N --keep-daily D] [--publish-record] [--layout-only]
hearting session recovery check    (--bundle P | --latest [--session NAME] [--max-age-minutes N] [--require-complete])
hearting session recovery list     [--max-age-minutes N]
hearting session recovery restore  (--bundle P | --record SOURCE) --into NEW_ROOT
                                   [--apply [--enable-native-resume --source-fenced]]
```

* **Source path.** `--session-json` > `--source-root` (or `HEARTING_RECOVERY_SOURCE_ROOT`) > `herdr session list
  --json` > the XDG default (`$XDG_CONFIG_HOME/herdr`, named sessions under `sessions/NAME`). `HERDR_CONFIG_PATH`
  alone does not relocate Herdr's state. Reading is read-only: the live server's state is never moved, locked or
  written, and Herdr 0.6.6 schema `version 3` is the only schema read; any other version is refused as
  `unsupported-schema`.
* **Backup root.** `--backup-root`, else `HEARTING_RECOVERY_BACKUP_ROOT`; nothing else is guessed. Unset is
  `backup-root-unresolved`, a missing mount `backup-root-unavailable` (both exit 3), a repository or report tree, or
  a root not owned by you or writable by others, `backup-root-insecure`. Each generation lives in
  `<root>/<identity>/<endpoint>/gen-…`, where the identity is short hostname plus a machine-id digest derived at
  run time, directories are 0700 and files 0600. A generation is renamed into place only after every digest
  matches; a failed or partial run leaves the previous generation as the newest verified one.
* **Retention.** `--keep-recent N` keeps the newest N verified generations and `--keep-daily D` also the newest of
  each of the last D UTC days. Pruning runs only after a newer verified generation was published, inside the same
  namespace lock and namespace, and never removes the newest verified one; unverifiable generations are neither
  counted nor deleted.
* **Native IDs.** Every pane's `agent_session` is kept exactly (runtime, `id`, source, value). A reference that
  Herdr itself would drop (duplicate ID, non-ID kind, bad value) is recorded as `mapping-invalid` with its reason.
  `mapping-only` means the ID is preserved but no conversation was captured (`payload-not-found`,
  `payload-ambiguous`, `payload-incomplete`, `payload-id-mismatch`, `payload-oversize`, `payload-unstable`,
  `payload-unreadable`, `payload-unsupported`, `payload-skipped`); `resume-eligible` means a verified payload is in
  the bundle. Claude is read from `$CLAUDE_CONFIG_DIR` or `~/.claude`, Codex from `$CODEX_HOME` or `~/.codex`.
* **Workflow state is not transferred.** Route registries, attempts, receipts and resource jobs are not part of a
  recovery; every check reports `workflow-state-not-transferred`. Reconcile an original route through the normal
  resume path after the conversation is reopened.

Operating steps (all reversible):

1. **Every eligible host, one common policy.** Run `snapshot --publish-record --keep-recent 48 --keep-daily 14`
   every 30 minutes, then `check --latest --max-age-minutes 60 --require-complete`, from the same systemd user
   service, so a missing, stale or incomplete backup fails the service and shows in Fleet's Scheduled view without
   new polling. The backup root comes from the common private agent-config policy
   (`HEARTING_RECOVERY_BACKUP_ROOT`, one value for every host); host name, versions and paths are runtime
   metadata only. Snapshot before maintenance or moving hosts. Hosts without a scheduler run the same two commands
   by hand. Backup success is not tied to GitHub sync success.
2. **After an outage, on a reachable host:** `mem sync` (or wait for the background exchange), then
   `hearting session recovery list`. `bundle-reachable` means the restricted store holds the full generation,
   `bundle-unavailable` that only the layout and mapping are available, `bundle-mismatch` that the pointer no
   longer matches. `stale` marks a record older than the policy age; `captured` age and the store's last fold time
   are separate.
3. **Dry run (default):** `restore --record SOURCE --into /new/short/root` (or `--bundle`). It writes nothing,
   starts no session, and reports missing runtimes, `cwd-missing`, `worktree-missing`, `conversation-conflict`,
   `native-id-in-live-session`, `conversation-unavailable`, and the exact reopen command per pane.
4. **Stage:** add `--apply`. It builds one new root that must not exist, never equals, sits inside or contains a
   Herdr state root, and is short enough for a Unix socket: an isolated Herdr config directory holding the rebuilt
   `session.json` (layout, focus, split geometry, cwd, native references), a minimal `config.toml` with
   `resume_agents_on_restore = false`, the staged payloads under `native/`, `attach.sh`, and `RESTORE.json`. It
   copies no credentials, source config, hooks, terminal history or environment. Other config entries stay visible
   to panes through symlinks.
5. **Open the recovered layout:** `NEW_ROOT/attach.sh` starts an isolated Herdr (it clears `HERDR_*` first); live
   sessions and their state files are untouched, and two daemons never share one writable state file. Panes come
   back as shells in their saved cwd; reopen a conversation with the printed exact-ID command.
6. **Native resume (opt in):** only when the source session is stopped or fenced, add `--enable-native-resume
   --source-fenced` (both together). That turns on Herdr's native resume in the isolated config, installs the
   verified payloads into the normal native homes by exclusive create (an existing different file is a
   `conversation-conflict` and stays as is; OpenCode payloads go through `opencode import`), and writes
   references only for panes whose payload is present, so Herdr launches exactly those IDs and opens them idle.
   Destination credentials are provisioned separately.
7. **Rollback:** stop only the isolated endpoint (`NEW_ROOT/attach.sh server stop`), then remove `NEW_ROOT`.
   Installed native payload files can be removed by their path; originals and bundles are never modified.

Scheduler example (user systemd; identical on every eligible host, the backup root comes from the common private
policy, not from this file). `hearting` is the installed command; the service fails, and Fleet's Scheduled view shows
it, when the snapshot, the record publication or the freshness check fails:

```ini
# ~/.config/systemd/user/hearting-herdr-recovery.service
[Unit]
Description=Hearting Herdr recovery snapshot and freshness check

[Service]
Type=oneshot
# HEARTING_RECOVERY_BACKUP_ROOT=... (one value from the shared private policy)
EnvironmentFile=-%h/.config/hearting/recovery.env
ExecStart=%h/.local/bin/hearting session recovery snapshot --publish-record --keep-recent 48 --keep-daily 14
ExecStart=%h/.local/bin/hearting session recovery check --latest --max-age-minutes 60 --require-complete

# ~/.config/systemd/user/hearting-herdr-recovery.timer
[Timer]
OnCalendar=*:0/30
Persistent=true
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
```

A host with no saved Herdr state reports `source-state-missing` (exit 3); enable the timer only where Herdr runs.
Enable with `systemctl --user enable --now hearting-herdr-recovery.timer`, disable the same way with `disable --now`.

Limits stated plainly: data never backed up cannot be recovered; the record is only as new as the last completed
snapshot and Herdr's own save of `session.json`; OpenCode `export` can be taken while a session writes, so an
unproven consistency window is reported as the payload it produced; sync of the record needs a reachable
exchange remote.
