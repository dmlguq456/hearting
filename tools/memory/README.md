# tools/memory — Unified Memory System (`mem`)

Portable storage and retrieval layer. The specification lives at
`<artifact-root>/spec/prd.md` (`.agent_reports` first, with legacy
`.claude_reports` compatibility).

## Boundary

Short-lived working notes, durable learned memory, and the global profile share one
SQLite store per server. Each local WAL database is that server's serving
truth; no SQLite, WAL, SHM, lock, or derived-index file is shared. The acting
agent decides contextually what to store, retrieve,
promote, merge, or prune. Code owns mechanical integrity, scope isolation,
pending protection, lifecycle execution, bounded telemetry, and recovery.
Servers converge asynchronously by exchanging immutable protocol-v2 operation
objects and pure-folding the validated operation set. `dump.jsonl` is only a
v1-compatible materialized projection, not the convergence or complete-recovery
source.

## Storage layout

| Layer | Location | Git | Purpose |
|---|---|---|---|
| Local serving truth | `${XDG_DATA_HOME:-$HOME/.local/share}/hearting/memory/memory.db` (SQLite WAL; existing `<agent-home>/memory` remains compatible) | ignored binary; never exchanged | semantic records, transactional outbox/applied/frontier/conflict state, local replica identity and counter, peer/migration evidence, graveyard, and rebuildable indexes |
| Immutable exchange | Bare repository at `${XDG_STATE_HOME:-$HOME/.local/state}/hearting/memory-sync/exchange`; Git tree path `protocol/v2/ops/<prefix>/<op_id>.json` | private dedicated Git repository, never checked out | canonical operation objects only; one semantic transaction per immutable path |
| Compatibility projection | `<memory-store>/dump.jsonl` (one ID-sorted record per line) | optionally tracked for old readers | materialized v1-compatible view; never a routine v2 push/fold input and not a complete v2 recovery source |
| Harness projection | `<agent-home>/projects/<cwd>/memory/` | ignored | built-in file memory, disabled by default (D-79); `mem migrate --all-projects` is the one-time recovery path for files a prior enabled period left behind, and `mem project` can rebuild the projection |

Keep `memory.db` on a local filesystem. `MEM_SYNC_DIR` may choose another
absolute private exchange repository, but its real path must remain outside all
synchronized project trees and the local configuration root. The transport
validates existing exchange paths without following symlinks, disables hooks
and repository-provided attributes/filter/merge behavior, and allowlists only
the protocol data tree.
It never uses the exchange checkout as an instruction-discovery cwd. An
unexpected path, symlink/traversal escape, immutable-object byte mismatch, or
executable/policy file is a hard failure before fold or push.

`MEM_SYNC_REMOTE_URL` may explicitly select the transport remote; otherwise the
implementation may derive `origin` from an existing compatibility-dump mirror
repository. `MEM_SYNC_REF` selects the full protected ref and defaults to
`refs/heads/hearting-memory-v2`. Routine synchronization stages only immutable
v2 objects, integrates without force-push, and confirms an outbox item only
after a fresh fetch proves reachability from that protected ref.

A record combines `tier` (`working|durable`), `scope` (`project|global`),
`type`, `delivery_state` (`ordinary|pending|consumed`), a retrieval capsule, and
temporal `status` (`active|superseded`). Working records have
a finite lifecycle; durable records persist until an agent chooses another
action. New `handoff` records and threads created with `--requires-consume`
start pending and remain protected from destructive operations until explicit
consumption. FTS5 and CJK bigram-shadow data live inside `memory.db`, not in a
separate `.index.db` file.

## Commands

Run commands as:

```text
python3 <agent-home>/tools/memory/mem.py <command>
```

| Command | Behavior |
|---|---|
| `add <tier> <type> "<body>" [--headline] [--alias] [--entity] [--topic] [--artifact-ref] …` | Add a record and bounded retrieval capsule after mechanical validation. Repeat capsule-list options as needed. |
| `note "<body>" [--type] [--requires-consume]` | Shorthand for a working record. Use `--requires-consume` for delivery-bearing threads. |
| `candidates "<prompt>" --session-id <id> [--turn-id <id>] [--hook] [--sent]` | Main-prompt mechanical capsule lookup. By default exposes at most two active current-project/global headline-and-ID candidates (an answered decision prints its chosen answer before the question) within 600 UTF-8 bytes; the explicit `MEM_CANDIDATE_BODY=1` opt-in adds at most 600 characters for one clearly leading new candidate, paid for by half of the bytes the session already saved. A successful probe publishes a same-turn opportunity receipt. Of the ranked top three, a line that carries less than 15% of the prompt's words, weighed by rarity (`PROMPT_OVERLAP` in `reach.py`; however long the prompt, the best match needs no more than the weight of two average words when two of the shared ones are uncommon in the records' text), and one this session was already shown are dropped and their places stay empty, so a prompt can print nothing (the receipt is still written; the event counts them as `weak_count` and `suppressed_count`). `--sent`, which the prompt bridge adds for a text that a seal proves another session sent, keeps of the chosen lines only open work (`for_sent_text` in `reach.py`: working records, without those that say how a matter ended); their places stay empty too, the event counts them as `sent_dropped_count`, and the session has not seen them. Of the lines still left, whoever sent the text, four rules in `reach.py` (`prompt_unfit`, `prompt_lines`; memory-system D-102) keep out those that judged samples never found to be about the prompt, again with empty places and as unseen: the third place, counted without the lines already seen (`place_dropped_count`), a printed title with none of the words searched (`title_dropped_count`), a record that took over two or more of its own type (`bundle_dropped_count`), and a working record made before yesterday (`old_work_dropped_count`). A line counts once, under the first of these that holds, even when the 600 bytes would have hidden it anyway. The prompt bridge passes the prompt without its wrapping (`utilities/prompt_recall_query.py`). The history is `<runtime-state>/candidate-seen/`, one 0600 file per session hash and project (512 ids, 24 hours), and every failure to read or write it lets the candidate through. `--session-id` empty or a bridge placeholder means no session and no de-duplication. Only `/clear` empties the history; a compaction, resume and start keep it. A shown line may carry D-94 notes (`confirmed: replaces …`, `inferred topic (not evidence): …`) in the same budget; selection is unchanged. |
| `bootstrap-context [--query <q>...] [--topic <label>...] [--turn <route>] --cwd <dir> [--limit 6] [--max-bytes 6144]` | Runtime-only; read for any worker's prompt (the node's `unit:` and the route's `field:` labels, plus the query groups a unit declares in `bootstrap.memory`) and for the reply to a direct docs start (up to two `field:docs` titles). `reach.py` chooses: up to three records labelled `audience:all`, then the records matching an exact `--topic` label (every condition a record states must hold; see Work-style records; when more match than fit, the nearest to the task's `Intent:` and `Why:` lines come first, a stage worker's taken from its work's request when its task has none), then the query groups, and last the titles of the user's four latest shared preferences. Prints at most six active global/current-project feedback, decision, convention, preference, and user-correction bodies (past four, only records labelled for this work) within 6,144 UTF-8 bytes (query groups rank in order); a record past either limit stays as a title-and-ID line, and each line ends with what it matched. It opens the database read-only and writes no access date, recall event, or receipt, and leaves a pending sync-failure notice for the next foreground command; a missing or unreadable store prints nothing and exits 0. |
| `recall-gate --decision recall\|skip --reason … [--query …]` | Record the work-start opportunity decision without raw prompts; recall executes immediately. Applied outcomes require `--gate-id` and at least one `--record-id`; miss has no record ID. |
| `recall ["<query>"] [--head] [--topic] [--include-superseded] …` | `--head <head>` searches only the records under one head of the memory index, shows the head's other records after what matched, and under a field puts the user's two latest direct words first; see "The memory index". The line of an open delivery ends with the `mem show` command for its whole text (D-107; not with `--full` or `--json`). `--topic` also finds the records tidy classified under that topic (marked ` · inferred`), and without a query lists the topic's records newest first. Search active capsules first, then body/CJK/LIKE compatibility paths. Historical rows require explicit inclusion. With `MEM_EMBEDDING_RECALL=1` (off by default), up to three local-embedding neighbors (cosine ≥ 0.85, marked `(임베딩 이웃)` / `embedding_neighbor`) trail the FTS results; see "Embedding neighbors". Text output adds a `## related` section after the results (D-94; `--json` unchanged); see "Reading notes". |
| `topics [topic or part] [--include-superseded]` | List normalized topics (an `## inferred` section follows only when tidy inferred some) or one topic's records grouped as current by type, past, and other (not default-visible). A project with a list of parts shows them first, each with its largest topics; a part's name lists that part's topics and records. See "Parts of a project". |
| `structure report [--json] \| select \| batches \| graph [--out FILE]` | Count topic, history, link and unclassified coverage without IDs or text; list unclassified IDs oldest first; list this project's classification batches with their undo commands; write a new private anonymous relation file for a viewing app (D-95). See "Structure". |
| `view projects [--folder DIR]… \| list --project KEY \| record --project KEY --id ID [--json]` | Answer an app on this machine that shows a project's memory (`hearting-memory-view/v1`, D-98); read-only. See "Answers for an app on this machine". |
| `show <id> [--all] [--include-superseded]` | Show one visible record with capsule, temporal metadata, and full body. An ID a merge took out of the table prints where it went and the command for its earlier body; `--include-superseded` prints that body as merged, with `merged_into` (and `current_id` after a later merge). |
| `consume <id>` | Move a pending handoff/thread to consumed. Retrieval and injection never consume records implicitly. |
| `restore <id>` | Restore one deleted record. A v2 merge stays in effect. Use `show <id> --include-superseded` to read the retired source. |
| `history <id> [--show N \| --restore N]` | A `--source` write with a different body replaces the record's body in place (same ID); the replaced body, headline, tags and metadata are kept in the local, append-only `<STORE>/source-history.jsonl` (mode 0600, not part of the dump or the exchange; rotated past 1 MiB to `source-history.<timestamp>.jsonl`, never trimmed; generations are read in name order, and a rotation names its generation after the newest one already there, so it is read after every earlier generation whatever the clock or time zone said; a rotation by an older release takes its local time, so that generation's place follows its clock). `history <id>` lists them newest first in the store's write order (the write's replica counter; entries kept before that order existed keep their file order, and so do a replica's entries once one of its counters appears twice, as after the database was put back to an older copy; new counters after such a restore that meet none already kept are still put in counter order, which then is not proven; a damaged line costs only that line), `--show N` prints one, `--restore N` writes it back — that write keeps the body it displaces, so the change can be undone the same way. A repeated identical body keeps nothing. Only global records and the current project's own are visible. |
| `profile` / `profile-append` | Retired: user profiles moved to durable preferences. Both print one guidance line and exit 2; find preferences with `recall` or receive them through `bootstrap-context`. |
| `recovery-records` | Print the Herdr recovery records as JSON (per source the newer of the recovery place and the older memory record, with the records of earlier boots) with, per record, where it stands in the exchange (`exchange`: local state and the time it was confirmed on the remote, or the time this store received one from another host), whether a remote is configured (`remote_enabled`), and this store's newest folded operation time. Read-only; it is the only reader. `--put BODY [--boot ID]` is the recovery tool's write; see "Herdr recovery record". |
| `index [--rebuild]` | Rebuild the FTS5 tables embedded in `memory.db`. |
| `export [--target dump]` | Export `dump.jsonl`. (`--target profile` is retired and prints guidance, exit 2.) |
| `import <dump.jsonl>` | Compatibility import of the materialized v1 view. It cannot recreate v2 frontiers/conflicts/tombstones/quarantine or peer/outbox state, so normal and recovery imports both refuse once any v2 protocol state exists. |
| `project [--cwd]` | Build the compatibility projection. Session context uses `inject`, not this command. |
| `migrate [--apply] [--all-projects]` | Scan only the current logical project by default. `--all-projects` is the explicit cross-project/global recovery path required for runtime-memory cleanup; this command is not a live multi-server seed/cutover executor. |
| `migration <phase> … --epoch <id> [--json]` | Inspect or orchestrate the sealed existing-store protocol-v2 cutover. Artifact/ref/store mutations are dry-run by default and require both `--apply` and a matching `--expect` state digest. See “Existing-store migration” below. |
| `migration join [--epoch <id>] [--apply] [--sync] [--json]` | Join a provably fresh store to an existing exchange: seal a fresh epoch, activate its writer fence, and optionally run the first sync. An epoch is derived from the replica and protected ref, so a repeated join is the same join. A store that already holds records or v2 operations is refused — that store needs the sealed-seed cutover instead. |
| `lifecycle [--apply]` | Apply working expiry and expose durable near-duplicates. Pending delivery records remain protected. A working record that a record without an end was replaced by becomes durable in its last three days instead of being deleted, with every replacement after it, so the older record keeps pointing at something; the days let the change reach a device whose older release would delete it. A chain whose records all expire goes as a whole. |
| `stats` | Print a grouped store snapshot. |
| `log [--limit 20] [--action] [--tier] [--actor] [--json]` | Read the bounded write-event timeline (D-38), complementing the `stats` snapshot. |
| `doctor` | Run bounded read-only local and v2 protocol checks covering integrity, schema/index invariants, pending/capacity/graveyard/dump consistency, and outbox/peer/migration state. Exit 0 is clean, 1 is WARN, and 2 is FAIL. |
| `inject [--hook] [--session-id ID]` | Build bounded SessionStart context from working and durable records, chosen in `reach.py`. Defaults to 2,000 characters and 21 bullets; `--hook` emits `additionalContext` JSON and reads the SessionStart hook JSON on stdin without waiting for it: `source` `clear` empties that session's candidate history. May name inferred topics shared by two or more shown lines (D-94). |
| `sync [--json]` | Explicit full maintenance (nothing runs it at session end): lifecycle maintenance, index rebuild, and the compatibility projection. Does not absorb built-in file memory (D-79). With remote sync explicitly enabled, finalize/render/fetch/validate/integrate/fold/export/push/fresh-confirm immutable operations. `--json` emits the versioned status and phase outcomes described below. |
| `conflicts` | List bounded unresolved conflict identities without adopting a provisional body. |
| `show-conflict <id>` | Show every full concurrent variant with explicit labels. |
| `resolve <id> …` | Create a new agent-authored operation that descends every current maximal head; field-wise automatic semantic merge is forbidden. |
| `replica status [--json]` | Show the active replica counter and whether copied-state detection requires rotation; install-secret bytes are never printed. |
| `replica rotate --reason <text>` | Explicitly start a new replica-ID boundary after copying/moving local state. Existing operation IDs and predecessor history are preserved. |
| `maintenance [--squash-days 14] [--apply]` | Compatibility-only operator maintenance for a separately tracked legacy dump history. It is not v2 operation compaction and is never run or pushed by routine sync. |
| `curate-snapshot` | Print a read-only current-project snapshot, mechanical signals, and destructive `IDS:` membership. Pending records appear under `PROTECTED PENDING` but never in destructive IDs. |
| `duplicates [--out FILE] [--summary]` | List current-project duplicate candidates and related records, with their evidence, without changing any records. A **duplicate candidate** is a pair whose bodies overlap: half of all their 5-character pieces are the same, or 70% of the shorter one's stand in the longer one. Every other pair below is **related records**, not a duplicate. Compares active working and durable records inside one tier, leaving out superseded, pending, flagged, expired, disputed, and conflicted rows. Evidence is the same body apart from whitespace, matching prefixes of up to 80 normalized characters (the older near-duplicate key), the same headline, a shared topic **and** entity, the same source or artifact, and two headlines whose shared words are at least half of all distinct words in both. A shared key, or a family of records chained by headline words, of more than 12 records is listed as one group. The summary includes zero counts for evidence types and shows only observed exclusions. Use `--summary` to skip the private review file. By default, the command groups pairs by their strongest evidence and takes turns across groups to select up to 20 pairs, duplicate candidates first. It prints the path to a new 0600 file in the user state folder with IDs, headlines and space for a person’s verdict. The body field stays out, but a headline nobody wrote is the body's first line and is marked so. Read both records before merging or superseding them. One headline can cover opposite instructions. |
| `curate-artifacts` | Print read-only git, plan, and spec evidence for the curator agent. |
| `problems [<text>] [--file <json>] [--remove <id>]` | List problems with their earlier fixes, find problems near a text, replace the listed entries by id, or remove a problem and its fixes. List records use `fixed-problem:<id>`. `hearting run backlog close` stores the fix of a job the person started under a separate source for that problem, kept across `--file` updates. The records are global, durable and readable with `show`. A person's window gets up to three `[fixed before]` lines after `add`, `note`, `recall` and `hearting run backlog add`, once per problem per day. `recall --no-touch` leaves that history as it was. |
| `promote-candidates` | Print a bounded view of visible durable records for agent-owned institutionalization review. Type and strength are metadata, not semantic gates. |
| `reinforce <id>` | Increment strength and update access time within the current-project whitelist. |
| `merge --canonical <id> <ids…>` | Merge records into the canonical ID and graveyard the rest. Any pending member cancels the operation atomically. |
| `prune <id>` | Delete only after a successful `deleted-records.jsonl` backup. Pending records are rejected before consumption. |
| `delete <id> [--force]` | User-initiated single-record deletion. Pending records require prior consumption or explicit `--force`. |
| `graduate <id> [--to durable]` | Move a whitelisted working record to durable. |
| `reattribute <id>` | Reassign a true orphan to the current project without deleting it. Reverse gates reject live, global, profile, or self targets. |
| `reattribute --folder [--from <name>]… [--apply] [--json]` | List the former names under which this folder's project has memories: its path names (subfolders included) and each `--from` name, such as `git:<old address>`, a path name of another device (`orphans` lists them) or an overlap. `--apply` reads them here together from then on; no memory is changed. See "Folder labels". |
| `reattribute --folder --undo [--from <name>]…` | Stop reading those former names here, or all of them. It works whatever was written since. |
| `reattribute --undo <migration-id>…` | Take back a move an earlier release made. A move with a record changed since is refused whole; the others are still undone. With `--json`, one object per line. |
| `supersede <old> --by <new>` | Preserve the older row as historical and route its canonical id to the newer active record. Cross-scope/project, pending, profile, and cycle cases fail closed. When the older one is a promise and the newer one says that it ended and that nothing is left, the newer one gets the tag `reach:search-only:done` (below). |
| `activate <id>` | Guardedly reactivate a historical row only when its successor is no longer active and no canonical ambiguity exists. |
| `tidy-apply <actions.json> [--input <input_v1.json>] [--cwd DIR]` | Apply a session-tidy action list through a closed set (add, supersede, reinforce, classify; no delete, graveyard unchanged), after recording answered-question decisions. A document with `"mode": "user-list"` is a list the user chose from (see "Where a preference came from"). Prints a final `[tidy] 묶음 <id>: …` line with the undo command. Exit 0 applied, 1 partial, 2 input/state error. |
| `tidy-undo <batch-id> [--classification-only]` | Reverse one tidy batch from its journal (a preference it updated gets back the words, grounds and time it replaced) and remove its inferred classification; refuses without changing anything if a touched record changed after the batch (a list the user chose leaves that record and undoes the rest). `--classification-only` removes only this project's classification rows of the batch. |
| `register-postit <path>` | Deprecated legacy-migration-only registry command. Working notes write DB working records directly. |

## Folder labels

A folder outside Git is named by the closest `.claude-project-id` at or above it, so the same folder synchronized to
another device, at another path, is the same project there. Without a label its name is its path on that device, as
before. A Git repository keeps its own name (remote, or the label at its own root) even inside a labelled folder.

- **A new folder next to another project gets its label by itself** when the first project memory is written from it: the
  folder's own words and eight random digits, for example `2026-12-seminar-2f81a09c`. Another project is a Git repository
  or a labelled folder in the same parent folder: that is what tells a new project from a folder many things go into, such
  as an `inbox` or an `archive`. Reading never creates a label. Subfolders follow it; a subfolder with its own label is
  its own project.
- **Even next to a project a folder keeps its path name** when a label could mix projects or hide something:
  - a home folder and the folders directly in it, and hidden, system, temporary, mounted or Hearting's own folders;
  - a folder that holds a repository or a labelled folder within two levels, or more than 100 folders or 1,000 entries
    to look through (a data set);
  - a folder whose path name, or a subfolder's, already has memories in this device's store (see the steps below);
  - a folder that cannot be written to.
- **Label a folder yourself** in those cases, and for the first project in a new place, where nothing next to it is a
  project yet: put one line in `<folder>/.claude-project-id` with a name no other project uses. Edit or delete the file
  the same way if a label turns out wrong; memories already stored stay under the old name, which can be read along
  (below).
- **Do not label a home folder.** Every unlabelled folder below it would become one project, and devices that share the
  home folder's path name today would split.
- **Write the first memory from the project's own folder.** One written from a subfolder stays under the subfolder's path
  name, and then the project folder does not get a label by itself either. When the project folder holds a repository, a
  subfolder next to that repository gets a label of its own: label such a project folder yourself first.
- **Two devices before the first synchronization:** if each writes its first memory before it has the other's file, each
  makes its own label and the file synchronizer keeps one or reports a conflict. Memories stored under the other label
  are then not visible until `mem reattribute --folder --from id:<other label> --apply`. A folder that already has
  memories under another device's path name cannot be recognized here either; run the command below on that device. Let a
  new folder synchronize once after the first memory before you work in it elsewhere.
- **Copying a labelled folder** copies its name: the copy is the same project, since a synchronized copy and a new
  project started from a copy look alike. To make the copy a separate project, delete its label or write a new name.

**When a project's name changes, is split or is joined, no memory is rewritten.** The project keeps one record that says
what it was called before, and everything stored under those names is read, found, counted and changed with its own:

- **Renamed on GitHub:** nothing to do. The next exchange confirms through `gh` that both addresses are one repository.
- **Split or joined:** in each new repository run `mem reattribute --folder --from git:<old address> --apply` (once with
  several `--from` when several were joined). Without a remote or a label the repository gets its label then, as with any
  first memory; other copies need the same `.claude-project-id`.
- **A folder that got a label or an address** after it was used under its path: `mem reattribute --folder --apply`. Path
  names belong to one device, so run it on each device whose copy had its own path.

Without `--apply` the command only lists. `mem reattribute --folder --undo` ends it at any time, for one name with
`--from`; a GitHub name taken back is not linked again by itself. The command and its undo write that one record, a
durable `convention` with the source `project-names`, whose lines `- <name>` are the former names. It is exchanged like
any other record and shown nowhere by itself. A former name's own former names count too.

- **What changes or replaces a text goes where that text is; only a new text goes under the current name.**
  - A rule (a durable preference with a key) is one for everybody who reads it: it changes in place, also under a former
    name that other repositories read or under the label, whether by hand or by a tidy.
  - The text a tidy writes in place of an older record stands under that record's name, so whoever read the old words
    reads the new ones. Several records under different names become one under the current name.
  - Any other `--source` key, the list of parts included, changes in place only while the former name alone has it and no
    other project reads that name; else the repository gets a record of its own. A repository still in use under the
    former name sees such a change, as nothing in the store tells it is in use; `mem history <id> --restore <n>` brings
    its own words back.
  - `mem supersede <old> --by <new>` by hand leaves both where they are: the old text is then out of use in every
    repository that reads its name, also where the new one is not read. `merge` joins no two records kept under two names.
- Undoing works whatever the names are by then: `mem tidy-undo` brings back what its batch replaced even after the former
  name was taken back, and never leaves both texts out of use.
- The lists of parts of all the names are used together, the current name's first, and tidy files the records of a former
  name too. What it finds is stored for the name the record has, so the repository that still uses that name sees it.
- Whoever still uses a former name goes on reading and writing there; what it stores later is read here as well.
- An older release receives the record as an ordinary one and exchanges on. It reads only the current name's memories
  until it is updated.
- Memories an earlier release moved to a new name stay where they are, and `mem reattribute --undo <number>` still takes
  such a move back.

**Overlaps.** A path name writes `/`, `.` and `_` all as `-`, so `work/notes` and `work_notes` have the same name. When a
name fits folders of different projects, the list shows it as an overlap with those folders and `--apply` leaves it out.
Run `mem recall` in the unlabelled folder to see whose records they are; if they belong here, add `--from <name>`. A
folder that was deleted or is not on this device does not show up as an overlap.

**A folder that gains a Git remote** is named by the remote from then on, and nothing needs to be run: with a label at the
top of the repository (of the main one, from a worktree) it goes on reading what was stored under that label, everywhere
a project's own memories are read (`project_names` in `mem.py` is the one place that decides it).

- Those memories keep their name. They can be superseded, consumed, reinforced or merged like the project's own, and a
  new memory is stored under the remote. Only `merge` cannot join two records kept under the two names: use `supersede`.
- A text already stored under the label is reinforced there, not stored a second time, and a rule kept there changes
  there. Any other `--source` key starts a new record under the remote, because its new words would otherwise be written
  under the label.
- **A copy of the folder** has the same label, so both read those memories, and what one of them closes is closed for
  both. What a copy with its own remote stores is seen only there.
- Session tidy goes by the address and its former names: its worker is not shown the label's memories, so it neither
  changes nor closes them, and a text it adds that already stands under the label is stored again under the remote.
  `curate-snapshot`, read before a manual cleanup, lists both, since the commands that follow it take both.
- The label is left out where the folder does not say which repository git answered for: in a bare repository kept inside
  a labelled one, and while `GIT_DIR` or `GIT_COMMON_DIR` is set.
- Path names are read along once `mem reattribute --folder --apply` has said so.

`mem add --cwd-origin <folder>` stores the memory for that folder's project. A folder that is not on this device gives its
path name.

## Herdr recovery record

`tools/install/herdr_recovery.py` keeps one small record per source, so a saved Herdr layout and its native
resume-ID mapping reach other servers. It only matters while it is the latest one, so it is not a memory operation
(D-120). `mem recovery-records --put` writes it to the `recovery_slot` table of this store, and the exchange
publishes this device's one file, `recovery.json`, on `<exchange-branch>-recovery/<replica-id>`: one parentless
commit that replaces the previous one, the same way as the filing file below. Per source the file holds the newest
record and the last record of each of up to three earlier boots (an unknown boot counts as one of its own); a record
older than the held one changes nothing. A record dated ahead of the clock counts as older than any that is not: when
written, between devices and against the memory records of earlier releases.
Before this device's file on the remote is replaced, what it holds and this store does not is taken back: a store put
back from an older copy keeps what it sent since. Per source and boot the newer record stays.
The record is allowlisted machine data of at most 64 KiB: no transcript, terminal output, argv, environment or
credential, and no raw Herdr JSON. The same rules are applied when it is written, received and read; a received file
that breaks them is dropped and what that device sent before stays.

A background pass for a write to this place alone fetches and folds no operation. When the store has not received
for longer than the read interval (`MEM_SYNC_READ_INTERVAL_SECONDS`, 10 minutes; an unreachable remote is not asked
again within 120 seconds), that write gets a full pass instead, as a memory write does, without working-record
expiry. Every full sync sends and receives
the file before anything else, so it travels while a local step or the operations fail or are blocked. It asks only for
a configured remote and its address, never the operations' readiness, fences or fold. With no remote configured
nothing leaves this store. `mem sync --json` reports it as `phases.remote-recovery`.

Releases before D-120 write the same record as a memory record (`mem add durable herdr-recovery-record <body>
--scope global --source herdr-recovery:<identity>:<endpoint>`). `recovery-records` reads both places and gives, per
source, the newer one by `captured_at`; one in each place is not a conflict. Those memory records are not recall
material: the type is fenced out of `candidates`, `recall` (all paths), the semantic
neighbor scan, `inject` (global scope is not injected), `bootstrap-context` (already restricted to its own type
list), and tidy (`FORBIDDEN_TYPES`, `NOT_CLASSIFIED_TYPES`). The protocol-v2 object format and the operation
branch are unchanged. The restricted generation (raw Herdr state, original
conversations) stays in the configured backup root and is never sent through the exchange.

The recovery tick writes a record only when the digest of the portable layout and native references changed (an
unchanged tick writes nothing and takes no generation), and coalesces bursts of changes into one write. Remote
confirmation is read from `recovery-records` (`exchange`: whether this server's file on the remote holds the
record); a store that holds another host's record knows only when it received it, so the recovery command reports `remote-confirmation-unsupported` there rather than
guessing. At restore time `hearting session recovery list` and `restore --record` run `mem recovery-records --fetch`
first: it exchanges the recovery files alone and folds nothing. Its failure or an unconfigured remote is reported and
the local store is used. Records that earlier releases write as memory arrive with the operations, whose background
exchange it only starts. Ordinary `mem sync` behavior is unchanged, and no remote lag bound is stated.

## Existing-store migration

`mem migration` is an operator protocol, not an automatic sync mode. It exposes
`status`, `inspect`, `capabilities`, two-seal `roster` operations, consistent
`snapshot`, deterministic `seed`, `fence`/`barrier`, captured `delta`,
`no-tail`, `fold`, `compare`, `activate`, and complete rollback-bundle phases. Use
`--json` for canonical machine output. Every mutating phase prints a
deterministic plan and writes nothing unless `--apply` is present; an applied
transition also requires `--expect` to match the current durable state digest.
`migration status` and `doctor --json` expose bounded membership/evidence
digests, each replica's latest sealed evidence phase, capture/outbox tail,
writer mode, equality timestamp/digest, rollback coverage, and the last applied
phase failure. They never include record bodies, credentials, or artifact paths.

A snapshot seed includes the complete captured causal closure present in the
snapshot, and every seeded operation must stay inside its author replica's
sealed logical-project keys. Seed counter reservation and durable operation
binding share one `BEGIN IMMEDIATE` transaction. A write after snapshot seal
but before that transaction fails seed construction with
`snapshot-tail-before-seed` before reserving counters or writing artifacts;
the operator must take a new checked snapshot rather than accept a partial
seed. Delta drain writes both the exact captured-delta manifest and its
`delta-seed` manifest, so publication, no-tail proof, and rollback inventory
refer to the same immutable operation bytes.

Snapshot creation also seals the exact local `deleted-records.jsonl` bytes and
a normalized `graveyard-source` manifest beneath the snapshot output. Seed
construction reads only that sealed copy. An absent graveyard entry never
creates a deletion; a proven entry for an ID absent from the snapshot produces
one complete prior-state operation followed by its exact tombstone. Existing
v2 transactional graveyard rows must already match tombstones in the snapshot's
captured causal closure. A store containing only deletion history and no live
records is therefore still migratable without inventing state.

Snapshots use SQLite backup artifacts in an explicit contained output
directory. They never exchange `memory.db`, WAL, or SHM files between servers.
After the old-writer fence is activated, unsupported and legacy writers fail
closed while reads remain available; protocol-v2 writes become available only
after equality is proven and the v2-only activation receipt is committed. A
production run still needs a separate operator plan naming the real roster,
backups, maintenance window, credentials, protected ref, rollback duration, and
human approvals. The test suite uses only temporary stores and local fake Git
repositories.

`rollback prepare` first establishes a durable writer barrier, then collects a
fresh protected-ref view plus every registered snapshot, snapshot/delta seed,
captured delta, no-tail proof, fence receipt, activation receipt, operation,
and normalized state section. It creates only a `complete=true` verified
bundle; a missing local artifact fails before bundle or rollback-identity
writes. `rollback export-v1` also requires that complete bundle and refuses a
lossy projection. `rollback apply` accepts only a self-digested local
`rollback-target-request` that binds the epoch, replica, absolute store,
verified projection, and install output. It durably seals a target manifest,
backs up the target, installs the projection in one guarded SQLite transaction,
and reuses the same target/install evidence after a crash. Each active replica
publishes its canonical apply receipt. `rollback close` requires exactly one
`--apply-receipt` for every active sealed replica, imports that receipt set in
the closing transaction, commits the complete bundle digest, and removes the
persistent old-writer triggers only from DB-issued closed rollback evidence.
The terminal state deliberately remains `writer_mode=fenced`: a verified old
v1 binary without the v2 guard can resume after trigger removal, while this v2
binary remains fail-closed until a new checked cutover.

## Background exchange

Nothing in memory runs when a session ends (2026-09-30 design D-82). Instead one background
exchange does the pull, fold, push, dump export and local dump commit, and
working-expiry, without a migrate, a full index rebuild or a duplicate scan:

- **After a write.** A successful mutation records that the store is dirty and
  schedules the exchange after a 20-second batching window. Several writes in
  the window share one run; a write during a run asks for at most one follow-up.
  Every role's writes count.
- **On a stale read.** `inject`, `candidates` and `recall` in a main session
  schedule an exchange when the remote is enabled and the last successful
  receive is older than ten minutes (`MEM_SYNC_READ_INTERVAL_SECONDS`). The read
  itself uses the local snapshot and never waits; the received records appear
  from the next read. Worker sessions never start this.
- **Expiry follows the pull.** With a remote, an exchange (and `mem sync`) folds
  the peers' operations before it expires working records, and publishes those
  deletions in the same run. A server that expired first would repeat a peer's
  deletions, and two deletions unaware of each other void one another. If the
  remote cannot be reached, expiry still runs; the next exchange settles an overlap.
- **Remote off.** The run stops at the dump export and its local git commit and
  makes no remote call.
- **Failure.** The run keeps its reason in the state file and the next
  foreground `mem` command prints one line about it, once; the same reason is
  not repeated within six hours. Unsent changes retry on the next write or read.
  Write and read exit codes never change.
  What another command wrote while the run was going is not a failure: the same
  worker sends it in its follow-up. `mem doctor` says how many changes wait and
  how old the oldest is.
- **Emergency switch.** `MEM_EXCHANGE_AUTO=0` turns both triggers off;
  `mem sync` still works.
- **Files** at the top of the store, all mode 0600: `.exchange-state.json`,
  `.exchange-run.lock` (one run per store) and `.exchange-schedule.lock`. They are
  local state, never exchanged; `.sync-v2.lock` is separate. A store that is its
  own git repository may list them, and `source-history*.jsonl`, in `.gitignore`.

`replay-candidates.py --db <copy> (--prompts <file> | --transcript <jsonl>)`
measures the candidate probe on a copy of a database: it replays one prompt
sequence, each prompt searched as the hook would search it, as (a) today's behaviour, (b) de-duplication only and (c) de-duplication
plus the short body, and prints calls, injected bytes, distinct ids and the most
repeated id per variant. Prompts stay in memory; only query hashes are printed.
The short body should be switched on only when (c) injects no more than (b).

## Protocol-v2 synchronization

Every supported semantic writer commits its local record/graveyard effect,
replica counter, exact canonical operation, `sync_applied(result=local)`, and
queued outbox row in one `BEGIN IMMEDIATE` transaction. The command succeeds at
that local durability boundary. An offline, rejected, or failed remote exchange
does not roll back the local write; later sync retries the same operation ID.
The outbox advances monotonically through
`queued → rendered → committed → confirmed`, where confirmation requires a
fresh fetch and protected-ref reachability rather than a push response or stale
remote-tracking ref.

The active replica is bound to a private installation marker at
`${XDG_STATE_HOME:-$HOME/.local/state}/hearting/memory-sync/installation-id`
plus local machine/store evidence. Copying `memory.db` to another server makes
semantic writes and remote sync fail closed until the operator runs
`mem replica rotate --reason …`; rotation never rewrites predecessor objects.

`MEM_SYNC_REMOTE=1` is the canonical opt-in. If it is unset and
`MEM_DUMP_PUSH=1`, sync enables the same immutable v2 exchange and emits one
bounded deprecation warning; this alias never pushes or overwrites
`dump.jsonl`. If both are unset or `0`, sync is local only. Remote enablement
also requires a store that is either provably fresh v2 or has a completed sealed
seed epoch, **and** a verifiably active v2-only old-writer fence in
`sync_migration_epoch`.
A nonempty legacy, partially seeded, or unfenced store exits 2 before render,
fold, push, confirmation, or watermark change. `mem migration` executes only
the checked local phase named by the operator, with sealed input manifests,
explicit `--apply`, and a matching `--expect` digest. It never discovers or
self-authorizes a live roster, credentials, protected ref, or all-server
rollout; those remain a separately reviewed operator procedure.

`mem sync --json` uses the versioned status enum
`not-configured|local-only|queued-offline|fetched|folded|conflict|quarantined|push-retry-exhausted|remote-confirmed|hard-failure`
with bounded phase outcomes and identifiers, never bodies, prompts, secrets, or
host paths. Its exit classes are:

| Exit | Meaning |
|---|---|
| `0` | Local state is healthy and remote sync is explicitly disabled with no obligation, or every current outbox operation is freshly confirmed; no warning remains. |
| `1` | Local writes are safe, but offline/deferred/conflict/quarantine/retry-exhausted work remains. |
| `2` | Local integrity/schema, immutable protocol, equivocation, remote rewind, unexpected path, or migration-safety failure. |

Concurrent live variants are preserved in full. A deterministic order may
select a provisional internal service projection but never resolves the
conflict: default injection, candidates, and recall exclude the conflicted body
and expose only bounded conflict identity/index evidence. Tombstones, restore,
supersession, merge removal, and pending consumption remain effective only when
their operation causally covers the required complete frontier. First-release
v2 operation/tombstone compaction and physical deletion are unsupported.

## Work-style records and exact label lookup (memory-system D-82)

One record is one way the user works, in one or two sentences. A direction
that follows from a passing condition, such as a harness's usage, limit or
credit left or its time to reset, is not a way of working. Write it as
`mem add working decision …` so that it expires (core/MEMORY.md §7.1). Schema is
unchanged: `tier=durable`, `scope=global` (`project` when it holds only for that
project), `type=preference`, and the main session's declared storage purpose is
`user-correction` (a stated purpose, not a CLI flag). Labels live in the
capsule `topics` field:

- `field:<name>` with `<name>` one of `plan`, `design`, `code`, `lab`,
  `research`, `docs`, `admin`, `other` (one English set; no per-language terms).
- `unit:<family/name>`, for example `unit:qa/code-review`.

```bash
mem add durable preference "Keep review comments to blocking issues first." --scope global \
  --topic field:code --topic unit:qa/code-review
mem bootstrap-context --cwd . --topic unit:qa/code-review --topic field:code
```

Topic normalization only strips control characters, trims, and casefolds, so
`:` and `/` are stored and matched as written (`record_topics.topic` holds the
casefolded label). `bootstrap-context --topic` matches labels exactly, keeps the
existing fences (active, global or current project, not flagged, type fence) and
limits (four records, 1.6 KB each, 6 KB total, a three-second lookup), and
prints nothing when the lookup fails.

A worker with a `field:` label also chooses from the records that name no field and are filed under a part the
user's list puts under that field (`## field: …`, see "The memory index"; D-108). They stand among the labelled
records under the same fences, order and limits, and their line says `matched: part of field:<name>`. A record that
names a field, its own or another, goes by its labels alone.

Every worker gets two parts whatever its labels, so a unit nobody labelled anything
for and an owner that conducts other workers start with the user's shared rules too.
Only the session-tidy worker gets none: beside the conversation it writes down, a
saved rule could be written again as if just said. The two parts are:

- up to three `audience:all` records in full, this project's own first (they count
  toward the bodies);
- `# The user's latest shared rules, title and ID only`: the four `preference` records
  of all projects said last that are not shown above (`matched: latest`). They keep
  their room, up to a quarter of the byte cap. A correction is not among them: it often
  held only where it was said.

A record in either part is left out when it states a `unit:`, `field:` or `repo:` the
worker does not have. `audience:main` never reaches a worker. A title longer than 120
characters or 130 bytes is cut and ends in `…`. A resumed worker is told when one of these
titles changed or another record took its place, as it is for the bodies; a new body behind
an unchanged title is not told.

A labelled record may state three kinds of condition: `unit:`, `field:`, and
`repo:<project key>` (the key `mem` gives a project record's origin, for a rule that
holds in one repository only; no `repo:` label means every repository, as before).
All kinds a record states must hold, for a record found by a declared query as well as
by a label; several values of one kind are alternatives.

`mem add --topic repo:<project key>` (and `resolve --topic`) stores the target as
`repo:sha256:<24 hex>`: short and lowercase, so the topic normalization every install
applies (160 characters, case-folded de-duplication), exchange, a same-source update
on an older install, and dump restore all keep it whole, and keys that differ only by
case or after a long shared prefix stay different repositories. A raw `repo:<key>`
that a writer without the digest left counts only when it is shorter than the
160-character cap; at the cap it may be a clipped longer key and holds for no
repository. `repo:` is a filter the reading install honors: an older install ignores
it and delivers the record wherever its other labels match, so the boundary every
install enforces is still a project record (`scope=project`, its origin).

For `mem recall --topic` and `mem topics`, use the same repository topic supplied to
`mem add` or its stored digest. An explicit digest accepts upper- or lowercase
letters on both write and lookup. Project keys keep their original case, including
when looking up a short legacy topic.

The worker answers only the kinds it knows: a single owner carries a field and no
unit, a frame carries a unit and (today) no field, the project is always known. A
kind the worker cannot answer never drops the record, so a record that names both
a unit and a field still reaches a worker that knows only one of them. Ranking is
direct instruction (`preference-origin:direct` in the record's tags), then a record
with no stated origin, then an observation (`preference-origin:observed`); inside a
rank, `unit:` before `field:`, then strength and update order. When more records match
than fit, that order would hand every worker the same ones, so with `--turn` (the
runtime passes the route) equal ranks are shuffled by it, and the title lines are
shared out whatever their origin: workers of one route get the same share, another
route another one, and no delivery is recorded. A record that does
not fit the six bodies (four unless labelled for this work) or 6 KB is kept as one `- [tier/type] <id> <title> · <why>`
line (at most five once bodies pass four, else eight, then an exact count of the qualifying records not listed) that
always keeps its room inside the byte cap and is never cut mid-line; when the cap is
too small for even one whole line, the block is the heading and that count. A declared
query's hits are judged in rank order without a fixed window, so rejected hits never
push out an eligible one. Body lines are indented two spaces. A record line reads
`## [tier/type] <id> (scope) · matched: <labels> [· direct|observed]`, and the
assembly closes the block with `# End of saved preferences for attempt <attempt id>`;
the stored worker prompt therefore shows what each attempt was given and why.

`python3 utilities/workflow-supervisor.py status --route <id> --memory [--attempt <id>]`
is for the person and the main session (the adopted direction): a registered worker
(the session-tidy worker markers or `AGENT_SESSION_ROLE` owner/worker/auxiliary/reviewer)
gets exit 64 for `--memory`/`--attempt`, in text and JSON alike, and keeps the ordinary
`status`. It reads the stored prompts back (read-only) and lists, per attempt, the
records carried, whether each came as a body or a title, why, the launch evidence the
registry holds (`launched`: true once the launch fence recorded `launch_started=1`,
false for a typed never-launched or reaped-before-publish outcome, else unknown; a log
or prompt file is not start evidence, since both are written before launch), and one
state line per record: `<record>; <text>; <recipient>`. `<record>` is the current row
against the lookup's fences (`active`, `expired`, `superseded by <id>`,
`withheld (flagged)`, `not found`). `<text>` compares what the prompt carried: a whole
body `unchanged`/`changed since delivery`, a body the renderer cut only as
`delivered excerpt unchanged; full text not compared`, a title or older prompt by the
record's date. `<recipient>` says whether the record's conditions still hold for that
attempt's labels and worktree project (`still` / `no longer qualifies for this
recipient`, or `unknown` once the worktree is gone). The kept prompt is read and judged
the way the routes popup's work basis and the resume assembly do
(`worker_bootstrap.read_kept_input` and `kept_input_evidence`), so the three agree on
every copy but one: the popup alone also shows as unknown a copy without the launcher's
digest whose closed block holds no record its reader may see (a hidden block looks like
none there), while `status --memory` and the resume read that block. Evidence levels:
`current` is the block the assembly closed with that attempt's id, which no task text
can carry, so a quoted copy is never read as delivered;
`none` appears only when the launcher's digest (`input_sha256`) proves the whole copy held
no block, or for an attempt that never started; `older-format` is a prompt from before
that closing line whose launcher section (after the work request the prompt carries,
proven by the route's own request text, and before the first assignment heading) holds
the older renderer's record headers (unconfirmed: its unindented bodies could hold
look-alike lines); `resumed` is a later turn of a session, listing only its own closed
block if it has one. `unknown-copy`, `unknown-unreadable`, `unknown-start`,
`unknown-torn` and `unknown-format` mean the copy proves nothing (missing, unreadable or
not strict UTF-8, no start evidence on the row, cut or changed since the launcher's
digest, or no section it can bound); such an entry lists no record and the text prints
`records unknown` instead of a count, because its empty list is not zero.
`ambiguous` is no longer a value: it is `unknown-format`. What the model then read and
used is not observed. No record text or label leaves the status. A pruned or unreadable
prompt is that attempt's own `prompt-not-kept`/`prompt-unreadable`; a prompt is opened
only beside its log inside the registry's state root (the same check the panel makes),
so an old row whose log lies outside it is `prompt-unreadable`. `--attempt <id>` alone resolves
the attempt's route through the same lookup `--route` accepts (a stale recorded path
falls back to the route id; a settled row in the registry archive is read there, not
restored).
The runtime calls it with the node's `unit:` label and the route's `field:` label
when it assembles a worker prompt (a route's one-shot owner: the field label only; an owner that runs stages: none); records tagged with those labels, attached read-only, are not automatic
memory injection (2026-11-17 user direction).

Nobody types the labels. `mem add durable preference …` from a main session adds
them (`utilities/memory_work_labels.py`): the field is the sealed `field` of the
session's one route, read from its route-chain ledger. A route that is still open
counts however long it has run, unless a newer route followed it; one that ended
counts for ten minutes. Several routes, none, any direct work (a change record with no route) after the route
started or ended, a legacy route without a field, or a worker session add nothing.
The unit is the stage the session's newest correction on that route was sent to
(`capability-route correct` keeps it on the owner-input request and returns the
same labels as `memory_labels`, a value only). Labels are only ever added: a new
record gets the kinds the caller did not give; a record that already exists (the
same body again, or a `--source` update) keeps every label it has and gains only a
kind that neither it nor the caller had. Other types and tiers are never labelled. The record is written
either way; workers and owners never write it.

**Where a preference came from.** `mem add durable preference` and `mem tidy-apply` share one
write (`write_preference`). `--tags preference-origin:direct` needs `--links evidence:<ref>` (where
the user said it; a main session's own write adds `evidence:session:<harness>:<id>`), and
`preference-origin:observed` needs `approval:<ref>` (where the user agreed to keep what was
observed; it stays an observation). Without its ground the tag is dropped with one stderr line and
the write is the earlier one. With it, `source` and ID come from scope, project, audience labels
(`field:`, `unit:`, `audience:`) and subject (`--source`, else the body): a retry finds the same
record, another audience stays separate, and an observation never replaces a direct instruction.
One key is one ID on every store (the subject is compared case-folded): a key keeps the ID any
store already gave it, an older build's included, and writing a rule's key again after a tidy undo
brings that ID back (session tidy never brings back a rule a person retired: `preference-retired`).
Two stores that gave one key different IDs before they met hold it in several active records: `mem
conflicts` lists that as a `split-key` conflict, `mem show-conflict <id>` shows each record with its
head, and session tidy reports `preference-conflict`. If one address has concurrent versions,
inspect and resolve those versions at that ID first. The other address stays withheld until
the remaining address conflict is settled. Worker inputs, session summaries, candidates
and recall omit the disputed records until resolution. The original prompt remains evidence of
what an earlier worker was given. `mem resolve <id> [words] --parents
<every head>` records the whole decision as one `merge` operation (D-62): the chosen words at
`<id>`, every other address a merged source that leaves the record table for the graveyard and the
operation log. Every replica applies it whole or not at all: a concurrent change to any of the
addresses elsewhere (a pending write, say) holds back both the retirements and the new words as
D-63 `blocked-concurrency`, and the split stays listed until it is settled again. A pending record
must be consumed first. A merged address an earlier task named stays readable without coming back:
`mem show <old id>` says which ID it was merged into (and, after a later merge, which ID holds it
now) and how to read its body, and `mem show <old id> --include-superseded` prints the body and
fields it had when merged, never the kept record's later words, under the same fences as any
record (a flagged record, or one outside the project without `--all`, is not found, and a hidden
record's ID is not named). A body the operation log cannot reproduce exactly as the merge recorded
it is not shown; only the merge is. Reading writes, restores and consumes nothing. `preference-said:<UTC time>` records when the user said the kept words. A
manual write is said now and replaces the body (`mem history <id>` keeps the old body, tags and
links in the store that replaced it). Session tidy writes only words quoted from its own input,
timed by the transcript row that holds them (the input's `said` list; an answer's `answered_at`;
an OpenCode message's own `time_created`, never its `time_updated`, which moves on later edits). It changes a kept
rule, same ID, only with direct words said later, through `add` with the rule's key or `supersede`
with its `old_id` and a body (a part of the key it leaves out — subject or audience — is the kept
rule's; another subject or audience given there is another rule, and another audience without a
subject is refused, `preference-key-unknown`, since a rule's subject survives only in its hashed
source): older words, the same words again, an observation, a quote found in rows
of different times or any unknown time leave it (`preference-stale`, `source-exists`,
`preference-kept`, `preference-order-unknown`), and so do a pending or flagged rule and one with
unresolved sync variants (`preference-conflict`: D-63 leaves them to `mem resolve`, which keeps the
chosen variant's own tags and links, keeps no time when same-worded variants differ in it, gives new
words given there no time or ground, and keeps a pending variant pending). Each tidy write links
`tidy-batch:<id>`, writes the exact state it will store into its journal before it runs, and checks
inside its transaction that the rule is still what the batch read. `mem tidy-undo` puts back the
words, grounds and time a batch replaced only while the rule, inside that restoring write, still
holds what the batch wrote, strength and pending delivery included (lists compared as sets: an
exchange may reorder them); a run that stopped before its journal said done is judged by that
planned state, so a later edit is never taken for its own, and a journal that does not say what
it wrote leaves its record as it is. An entry whose write may sit among sync variants, or an earlier
build's entry whose record is no longer what it read, keeps the journal open with its reason
(`mem tidy-undo` again after `mem resolve`); a resumed undo never takes down a record the batch
added that was written again since. Whether an interrupted write committed is read from the store's
operation log, written in the same transaction as the write (then from kept previous bodies; the
journal stays open when neither can be read), never from the current row alone: a later `mem history
--restore` to the batch's starting words is reported and kept, one to other words refuses. Each undo
step writes into its journal, before it writes the record, the full state it will leave (words,
title, tags, links, status, successor, strength, delivery, access date); a retry closes a step
without writing only when the record holds exactly that state, and after any later change — a
same-words write, a pending mark, a new title or ground, a read that moved the access date —
refuses with the journal open and the record as it is. For reinforcement and replacement, the
journal records the applied state and its operation inside the applying transaction, and each
restore records its own operation inside the restoring one. Undo checks, under its write lock, the
state and the record's current head together: still to undo only while the head is the batch's
operation (or this undo's restore of a later step on the same record), already undone only while
it is this undo's restore — a later write that recreates the same state, such as a same-day `mem
reinforce`, is a person's and leaves the journal open. A later read that advances the access date
is protected even if it occurs before the restoring commit. An older journal that stopped at
reinforcement intent without an operation ID stays open if the strength changed or the ledger
cannot rule out a matching write. All tidy batches use the same writer. A change to a kept rule does not use the batch's ten new
records. Times compare as UTC: in one session the harness's own clock orders its rows; across
sessions and servers the order is only as good as their clocks agree. One `route:<id>` link of this
session's own route fills a missing `field:`/`unit:` even among several routes. Only stated
labels and labels from that explicit link enter the key. The current route can supply delivery
labels on the record without changing its identity when another session updates it.

```bash
mem add durable preference "Put the date in the first column of every table." --scope global \
  --source table-first-column --tags preference-origin:direct --topic field:docs
```

`--scope global` keeps a rule for every project; without it the rule holds in this project only. Use it when the
rule still stands with the project's name, screens, data and models taken out, and it is about how to work, how to
speak and report, how far to verify, or when to ask. When in doubt, keep it in the project.

**What session tidy writes for every project (memory-system D-89).** Only a durable `preference` with
`preference-origin:direct` whose quoted words stand in a line surely typed by the user, for a new rule (`"scope":
"global"`) and for a change of a kept one (a supersede of an id in the input's `common_rules`) alike. The
transcript reader marks those lines (`sessions[].own`): the harness recorded the row as typed at the prompt
(Claude `origin.kind` and `promptSource`, Codex `content_item_kinds`; OpenCode files its own text under other
types), and the row is one line without markup, a quotation mark, code, or a speaker's name before the words. A row
of several lines never counts, since a Codex record marks no paste and the others only one of four lines or more; nor
does an answer, whose words the agent wrote, or a line Hearting types into a window itself. A single line pasted bare,
or typed there by another tool that leaves no sender mark, still looks typed.

The rule's own text, its headline included, must come from the line it quotes: at least a quarter of its words stand
there (Hangul by pairs of syllables), and no word of it begins only in a text that may be someone else's, a `[peer]` row
or a `[user]` row not marked as typed. A change of a kept rule does not count the words that rule already had. Someone
else's text put in other words is not recognised; there the quarter and the worker's judgment remain.

Anything short of that is written for the project as before and the reason is in the result's `common_declined`
(`body-not-from-that-line` when the text is not the line's). A common rule changes only by its id (a `source_key` is
ignored: two projects may pick one name for two rules) and keeps its labels; one without a key (a correction, an older
preference) is replaced only while it is as the worker read it and by words said later. `mem tidy-undo` treats a common
rule like any other: a rule changed since, by any project's session, stays.
`common_rules` (at most 10, nearest to the user's own lines) take their places from the 60 of `existing_records`.

`"search_only": "done"` on an add or supersede stores the tag `reach:search-only:done` on the record of a finished
matter: search finds it, and a reader that follows memory-system D-97 does not show it by itself. It is refused on a
preference, a correction and an open obligation. A reader that does not know the tag shows the record as before.

A session that closes a promise with `mem supersede <promise> --by <record>` gets the same tag without asking, when
the record's own words say the promise ended and that nothing is left: it opens with 이행, 해결 or 완료 (`done`,
`fulfilled`, `resolved`, `completed`) as a statement, and its last sentence is `남은 것 없음` (`더 볼 것 없음`,
`nothing left`, `no follow-up`) and nothing more. Said of one part, followed by anything, or beside a word for
something left outside a quotation (`대기`, `예정`, `pending` …), it does not count and the record stays shown: the
promise is out of sight already, so work left in its closing record has no other reader. A preference, correction, convention, decision, feedback, lesson or open promise never gets it.
Taking the closing back (delete that record, then `mem activate <promise>`) takes the tag with it.

**A list the user chose from (memory-system D-89, D-97).** The other way a rule reaches every project. The user's own
session applies one document with `mem tidy-apply <list.json>`; no other command, and no input file:

```json
{"schema_version": 1, "mode": "user-list", "batch_id": "common-rules", "answer": {"question": "S4:0123abcd", "date": "2026-12-24"},
 "actions": [
  {"kind": "add", "body": "Put the date in the first column of every table.", "origin": "direct",
   "said": "2026-12-02T12:00:00+09:00", "topics": ["field:docs"]},
  {"kind": "reach", "record_id": "<id>", "basis": "<structure.record_basis when it was listed>", "search_only": "promoted"},
  {"kind": "reach", "record_id": "<id>", "basis": "…", "topics": ["audience:main"]},
  {"kind": "place", "record_id": "<id>", "basis": "…", "old_place": "plans/x/report.md", "new_place": "/data/y/x/report.md"}]}
```

`add` stores the text exactly as the user saw it, as one shared preference whose ground is the answer (`evidence:` for a
rule the user once said, `origin: direct`; `approval:` for one an agent noticed, `observed`) and whose time is when it was
first said, so later words still change it. `topics` takes labels only (`audience:`, `field:`, `unit:`, `repo:`).
`reach` changes only where a kept record of any project reaches: the labels it gains, the tag
`reach:search-only:<reason>`, or a lesson turned into a preference, since a lesson never reaches a worker (no other type
changes: such an entry is skipped as `not-a-lesson`). A list may hold marks alone. The whole document is checked before anything is written. An entry that no longer holds (the text is already
shared, the record changed since it was listed, is retired, pending, or has unsettled sync variants) is skipped with its
reason in `result.json`. A run that stopped goes on with the same command.

`refile` with `record_id`, `basis` and `parts` replaces a record's parts with one or two current names from its own list; the batch undo restores its earlier parts.

`place` is for a record whose words still hold while the report or folder it points at moved: hiding it would lose them.
`old_place` is the path as the record writes it, `new_place` the one to write instead: one path each, without a space,
both ending in `/` or neither, and the new one not below the old one. It changes in the text, the title, `artifact_refs`
and the `entities` drawn from the text. Type, scope, topics, tags, links, dates and strength stay, and the inferred
topics and parts stay with the record. The record is skipped whole when it does not name the old place
(`old-place-missing`), also names a path that only begins or ends like it (`old-place-unclear`: `x-2`, `x+v2`, `x.md` or
`x정리` for `x`, but not `x/a.md`, `x#part` or `x에서`), or could not hold the new one in `artifact_refs`, 160 characters an
item (`new-place-too-long`). A replaced text stays in `mem history`.

The tidy worker cannot take this way: the runner gives its actions their own `mode` and always an input file, a list with
an input file is refused, and so is any worker session. In a tidy batch the answer is no ground for a common rule.
`mem tidy-undo <batch>` takes back the whole list. It never refuses all of it for one later change: labels and marks
come off whatever else was written on the record since, and a rule or a text that was written again since stays, with
their number in the last line. When two batches changed one record, undo the later one first. A record with unsettled
sync variants waits; run the undo again after `mem resolve`. Two machines that change one record before they exchange
leave such variants, so run `mem sync` right before and after a list.

## Structure: topics, history, links (memory-system D-89–D-93)

| Layer | Stored in | Written by | Read as |
|---|---|---|---|
| Authored topic | `topics` (not `field:`/`unit:`/`repo:`/`audience:`) | a caller that states it (`mem add --topic`), a supersede carrying the old record's | the same work or subject, not the same decision; capsule search, candidates, bootstrap, duplicates as before |
| Inferred topic | `structure_inferred` (kind `topic`) for this device's choices, filing snapshots for other devices | `mem tidy-apply`: `classify`, and the `topics` the tidy worker gives an add/supersede | `mem topics`, `mem topics <t>`, `recall --topic`, `show`, browse, marked `inferred`; D-94 notes on lines already shown and a separate related section of text `recall`; never selects candidates, bootstrap or duplicates |
| History | `superseded_by`/`canonical_id`, source history, merge trail | existing commands | the only current/past evidence |
| Explicit link | `links` `related:<id>`, a bare record id, `evidence:`/`approval:`, `artifact_refs` | tidy `related` (records the conversation itself connects), manual | the author's stated relation |
| Part | `structure_part` for this device's choices, filing snapshots for other devices, at most two a record | `mem tidy-apply`, and `--head` of `mem add` and `mem note`; names from the record's part list | The memory index, commands that read parts, the app's lists and existing worker routing by part |
| Short title | `structure_title` for this device's titles, filing snapshots for other devices, one displayed title of at most 60 characters | `mem tidy-apply`: the `short_title` the tidy worker gives an add, supersede or classify | `show`, the memory index and the app's lists. Search continues to use the original headline. |
| Candidate | computed (2–8 records sharing an entity or artifact) or `structure_inferred` kind `candidate` | code / the tidy worker | "candidates (not evidence)" only |

The local tables (`structure_inferred`, `structure_review`; for the parts `structure_part`,
`structure_part_review`; for the short titles `structure_title`, `structure_title_review`) live in `memory.db` and
are created on first use without raising `user_version`. Record operations, dump, export, import and rebuild
carry none of those tables. A row is bound to the
fingerprint of the record it classified (cwd origin, scope, type, headline, body, artifact refs) and to its project
(`global` for a record of every project, which has parts and short titles, no topics): when the record changes the row is no longer
shown and the record counts as unclassified again.

A supersede carries the old record's routing labels first, then its authored topics, artifact refs and explicit
links; an inferred topic, part or short title is not copied (the worker gives what fits the new text). Duplicate
signals are never consolidated: a `duplicate_group` action and a representative with a member's own text are refused
(`duplicate-consolidation-retired`); a correction replacing several members through one `new_ref` needs members of
exactly the same text and writes one representative per routing-label set (`split_groups`). An ordinary write that
repeats a superseded record's last or earlier state (text plus the fields the caller states) writes nothing and
prints one line; `mem history --restore` and `mem activate` remain the explicit way back.

Older records are classified only on request: `hearting run session_tidy structure [--dry-run] [--batches N]
[--batch-size N≤40] [--include-reviewed] [--list] [--global]` gives the oldest unclassified records of this project
to the memory worker and applies its `classify` answers. A worker session is refused; waiting user choices are left for
the conversation tidy; a failed batch marks its records `failed` so the next run moves on. While another tidy runs
the command says so and waits for it (at most 30 minutes; then it ends with 1, and the same command goes on from
where it stopped). Between two batches a waiting tidy takes its turn. `--dry-run` never waits. `mem tidy-undo
<batch>` of a failed batch offers its records again.

Restore: `mem tidy-undo <batch>` (record operations within the 60-day journal window, then the batch's rows);
`mem tidy-undo <batch> --classification-only` (this project's rows only, no time limit). A structure batch holds
classification only, so the plain command works without its journal; a conversation batch without its journal
names the `--classification-only` form. `mem structure batches` or `--list` shows every batch with its command.
Undoing a batch removes only its own review rows, so an earlier batch's review applies again. After an older
release's `tidy-undo` of a mixed batch, the remaining rows of records it took out of use are not shown and
`--classification-only` removes them. Candidate links and review rows stay on the machine that created them.

### Filing across devices

After the ordinary record exchange, `mem sync` also exchanges parts, short titles and inferred topics. Each device
publishes its own rows in one versioned `filing.jsonl` on `<exchange-branch>-filing/<replica-id>`. A new snapshot
replaces that device's previous parentless commit. A device can read the same record and fingerprint before its
filing arrives. Once devices have the same snapshots, they pick the same answer. No new setting is needed.

A user's most recent list choice wins and still takes precedence if its names leave the list. For automatic filing,
only rows with names recognized by the current list count. Among those rows, a device with a part filed at write
time (`mem add --head` or `mem note --head`) comes first, then the device that filed the record earliest. All parts
for that answer come from the same device. For inferred topics, the earliest device supplies the whole answer,
up to twelve topics per record. The earliest short title wins. Equal times are broken by batch and replica ID.
Moving a record's path carries its filing to the new fingerprint. A user choice follows the record even
when the destination already has a filing.

`mem tidy-undo` takes back a filing on the device that authored it. Its next exchange publishes the removal, and
receivers drop it when they sync. If a device's branch is removed from the remote, receivers discard its snapshot.
Older filing readers still read parts and short titles. Releases before filing exchange use the original exchange
branch and their local tables.

An unchanged exchange lists the filing branches once and skips the filing fetch and push. A reader upgrade can
read an already processed tip once to pick up its topics. When there are changes,
receiving finishes before publishing, so a rejected push leaves the received rows in place. A newer file version or a
broken snapshot leaves the last readable snapshot of that device in place. A known version accepts up to 50,000 rows
and 16 MiB per device and discards malformed individual rows, using local validation for short titles and topics.
Git and filing validation failures are reported in the JSON `phases.remote-filing` entry. The record exchange status
and exit code come from the ordinary exchange.

`mem structure report --json` prints `legacy` (the 2026-12-17 measurement formula: routing labels are
`unit:`/`field:`/`repo:`; inferred classification never changes it) and `structure` per cohort (subject topics also
leave out `audience:`): `withSubjectTopic`, `withAuthoredSubjectTopic`, `withInferredTopicOnly`,
`withVerifiedHistory`, `withExplicitLink`, `withCandidateOnly`, `unclassifiedReviewed|Unreviewed|Failed|Skipped`
(records with no subject topic, authored or inferred, split by their last review — the set the structure command
offers), `withPart`, `withShortTitle`, `inferredBatches` (local batches and batches supplying visible peer topics),
topic-group counts, and for the parts `parts` (on the list), `largestPart` and `withoutPart` (`toOffer`, or why a
record is not offered: `unclassified` when no part fits,
`skipped`, `failed`); `withoutShortTitle` splits the records without a short title the same way.

### Parts of a project (memory-system D-89–D-92)

Hundreds of topics are too many to start from. A project's user can name its parts, about ten, and tidy then files
each record under one of them, or two. The list is one ordinary record of the project, written once and edited in
the same place:

```sh
cat parts.txt
project-parts
- <name>: <what belongs there>
- <name>: <what belongs there>
mem add durable convention "$(cat parts.txt)" --source project-parts --tags reach:search-only:parts-list
```

Each line `- <name>: <what belongs there>` that starts at the margin is a part; other lines are prose. `mem topics` shows
the list as it was read, or says why none was. The first line becomes the record's title, so keep it free of the parts'
words. Give the tag on every edit: only a durable record that carries it is the list, so no tidy of any release can
write one, and a release that follows memory-system D-97 never shows such a record by itself. An older one may, on
every device the list travels to, so set the list once they all run such a release.

- **Only listed names.** The name is looked up in this project's stored list when the row is written, and the row
  takes the list's spelling. Any other name is dropped. A project without a list gets topics only and no part
  tables.
- **Records of every project (D-103).** They have a list of their own, the same record with `--scope global`:

  ```sh
  mem add durable convention "$(cat parts.txt)" --scope global --source project-parts --tags reach:search-only:parts-list
  ```

  A preference is filed too; not the types tidy never touches (`structure.PROTECTED_TYPES`, however spelled). While
  some of these records have no part, the next conversation tidy of any project gets up to ten of them, oldest
  first, with this list (`common_unfiled`, `common_parts` in its input; memory-system D-104) and files them, so a
  record written since needs no command. A tidy that finds none gets the input it always got. A rule a tidy writes
  itself is filed by the next one. `hearting run session_tidy structure --global` files many at once: its batches
  give parts alone, and once no record is left without one, short titles alone, so `mem tidy-undo <batch>` takes
  back one of the two. A record taken back that way is offered again while the list stands; one a worker left
  unanswered twice, or found no part for, is not, until the list gains a name or a run with `--include-reviewed`
  asks again. A conversation's batch that filed some is undone from that project's folder; add
  `--classification-only` to keep the records it wrote. Any other batch, or a
  record the input did not offer, is refused (`global-protected`, `not-in-input`). The cards are those of a batch of
  short titles (type, headline and text, through the masker of `mem view`). No topic is asked for or kept. The list stands in every project, so `mem view --global` neither lists nor counts it. `mem delete <id>`
  of the list takes the parts out of every answer; the rows stay and count again under a list with the same names.
- **A changed list.** `- <new name> (was: <old name>; <older>): …` (or `(이전: …)`) keeps what was filed under the
  former names, so a rename or a merge needs no new run. A name that is gone, or claimed by two parts (a split), hides
  its rows without deleting them; those records count as without a part and are offered again. The write guard
  against late retries refuses an earlier text of the same record: go back to it with `mem history --restore`, and
  to a list an older release's tidy replaced with `mem tidy-undo <that batch>`.
- **Where a part stands in the memory index (D-105).** A `## ` line of the list places the parts below it, up to the
  next such line: `## field: docs, design` (or `## 분야: docs, design`) under those fields of the routing, any other text
  under a group of that name. The same line may come twice, so the order of the parts, which an app shows, can stay.
  `## <group> (audience:main)` marks a group for a person's own window: a shared preference that names no reader and is
  filed only in such groups is left out of a worker's latest shared rules (D-110); the index shows the name without the mark.

  ```
  project-parts
  ## <group>
  - <name>: <what belongs there>
  ## field: docs, design
  - <name>: <what belongs there>
  ```

  A list without such lines gives the same index with its parts under no group. A field that does not exist is named by
  `mem topics --heads` and its part stays in the index. Nothing else reads these lines: the parts, their order, what
  belongs there and the counts are the same with and without them, for an older release too.
- **Older records.** `hearting run session_tidy structure` gives a record without a topic its topic and part in one
  batch; when none is left it gives the others their part alone, whatever topics they have. A batch of parts alone
  writes no topic, candidate or topic review, so `mem tidy-undo <batch>` of it takes back its parts and nothing else.
- **Tidy only reads the list**: replacing, reinforcing or filing it, or writing one, is refused.
- An older release on the same store does not know the tables. Its `tidy-undo` leaves a batch's parts; this
  release's `tidy-undo <batch>` takes them back afterwards.

`tools/memory/measure/groups_measure.py` counts the records with a part and draws a sample to judge (`sample --global`
for the records of every project).

### The memory index (memory-system D-105)

`mem topics --heads` lists what heads memory has and how many records each holds; `mem topics --heads <head>` lists one
head's records, newest first (`--limit`, 30 by default; with `--heads` it has no ceiling of 100, so a whole head can be
listed, while plain `mem topics` keeps 1 to 100), by their short title where they have one. `--json` gives either
as one line. Both only read, and count and mask what `mem view` does, for this project and for every project.

`mem recall "<the work>" --head <head>` finds, among the records that count for that head, those closest to the work
(memory-system D-107): under a field, first the two latest things the user said directly there, whatever the words (at
most half of `--limit`, marked `· the user's rule for this field`; none put aside, in conflict or for another `repo:`);
then the results, order and lines of the same search without `--head`, minus those and every record from outside. Then,
up to `--limit`, the head's other records under a `## the rest of …` line, since what a head holds for the work need not
share a word with it (D-108): preferences, decisions and the like first, the strongest and newest of
them on top, then the other types. A last line counts what was not shown and gives the `mem topics --heads` command
with a limit that lists the whole head;
`(no store matches)` means the head has nothing to show. With `--json` each result says `word_match`. A large head's
unmatched record can still fall outside the limit. Without search words it lists the head's newest. A name that is both a field and a part searches both. `--topic`,
`--scope` and `--tier` narrow it further; `--all` adds nothing, since a head holds this project's records and the shared
ones, and `--include-superseded` is refused, since it holds current ones. An open delivery stands under no head. An
unknown head prints one line and exits 1, as `mem topics --heads` does. Where there is no store no head is read, and
the search answers `(store missing; …)` as it does without `--head`.

A head is a name already in use: a field (`field:docs`, asked for as `docs` too), a unit under it, a part of the user's
lists (a former name works as well) or a group over parts. A field holds the records that carry its label and those of
the parts the list puts under it; no label is written for that. `(no head)` counts the records under none. A worker
of a field gets, beside the records with its label, those of its parts that carry no `field:` label at all (D-108).

`mem inject` follows its record lines with the same index: a title that says to read a head before starting work under it
and gives that `mem recall … --head` command, then a line each for the fields, the parts of every project and those of
this one, without empty heads and cut at 240 characters (`+<n> more`). It takes the place of `(omitted by session-start
cap: …)`, which still stands where there is no index, and comes on top of `MEM_INJECT_MAX_CHARS`, so the record lines are
the same with and without it. A summary that had to be cut has none.

### Writing under a head (memory-system D-106)

```sh
mem note "<what to keep>" --head docs
mem add durable preference "<rule>" --scope global --head docs --head "<listed part>"
```

`--head` takes the names `mem topics --heads` lists. Case and extra blanks make no difference, and a former name of a part
works as well. A record gets two heads at most; a name that is both a field and a part is two. It stands under them at once.

- **A field or a unit** is written as the label `--topic field:docs` would write, one of the routing that no record carries
  yet included. Unlike `--topic` it joins the topics the record has and replaces none, so the same text written again
  with `--head` adds the head to the record. For a keyed preference it counts as the same label does.
- **A part** is filed by `structure.add_parts`, as a tidy files it, from the list of the record's own scope: this project's
  for a record of a project, that of every project for a `--scope global` one. Each write is a batch of its own and prints
  its undo, `mem tidy-undo h-…`, which takes the part back and leaves the record and its labels. The next tidy then asks for
  its part again; a record that has a part is not asked for one.
- **What is left out.** The write never waits for a head: an unknown name, a part of the other scope, a group, a third
  head, or a record that takes none (`structure.PROTECTED_TYPES`, the user's list of parts, and for a part whatever
  `structure.part_problem` refuses, such as an open delivery or a preference of one project) leaves the record written
  and is said on one line of stderr. So does a store that is busy, or any other failure while the heads are read or the
  part is filed: the exit code is that of the write, and the same command again finishes the filing.

The hint for a record without capsule fields names options of the command that wrote it only: all of them for `mem add`,
`--head` for `mem note`, and none where the record takes no head.

### Short titles (memory-system D-99)

A headline is what search and the candidate lines read, so it keeps the record's exact names: paths, code names,
commits, numbers. A person who reads a list of records needs one plain line instead, and that line stands apart.
Making the headline itself plain was measured and not done: on a copy of a real store, with 64 headlines replaced by
their short titles, an exact word of the old headline found its record among the first ten 45 times of 77 instead
of 62.

- **What tidy gives.** `short_title` on an `add`, `supersede` or `classify`: one plain line, at most
  `structure.MAX_TITLE` (60) characters. A tab counts as a space; otherwise a bad one is dropped whole and noted, not
  repaired: a longer one, one with a line break or a character no one sees (zero width, writing direction), one that
  reads as an injected instruction, and one that holds anything `mem view` would mask as a secret. The rules for its
  words are in `roles/units/ops/session-tidy-memory.md`.
- **Whose it is.** On a `supersede` by `new_ref` it is the new record's: the `add` takes it when it gives none it can
  keep.
- **Records of every project (D-101).** They get one by the same rules, though no topic: when tidy, or a
  list the user chose, writes or changes such a rule, and through `hearting run session_tidy structure --global`,
  in batches of short titles alone. Run it from any project's folder; the folder only seats the
  worker. Their rows name `global` as the project, so `mem tidy-undo <batch>` takes a batch of them back from any
  folder, and `--list --global` shows the local batches that gave some. The separate filing exchange shares the title.
- **Older records.** `hearting run session_tidy structure` gives a short title alone (`"fill": "titles"`) once no
  record is left that lacks a topic or a listed part. Its cards hold only the type, the headline and the first
  1,200 characters of the text, through the masker of `mem view`. Every visible record of the project gets one, a
  preference included; not the user's list of parts, and not the types tidy never touches
  (`structure.PROTECTED_TYPES`, compared without case and outer blanks as `mem view` does). A record with a valid one is
  passed over, one left unanswered is offered twice, and `mem tidy-undo <batch>` of such a batch takes back its short
  titles and nothing else.
- **Reading.** `structure.short_titles(con, ids)` is the one reader: `{id: (title, batch)}` of the records whose text
  is still the one the title was written for. Which records may be shown stays the caller's rule. `mem view` gives it
  as `short_title`; there and in `mem show` it goes through the same masker as the headline.
- To take back a title, undo the batch on the device that gave it. Another device's valid title may then become visible.

### Reading notes (memory-system D-94)

What a session start shows is chosen in `reach.py` (memory-system D-97), in this order:

1. up to nine records labelled `audience:all` (everyone) or `audience:main` (a person's own window), this project's own
   first, then the latest said; a line tells how many more there are;
2. this project's open work, eight lines: promises not yet received, working or durable, and untaken deliveries first,
   latest first; then the other working records, newest update day first and the stronger first within a day; then durable
   promises older than three weeks, in the lines nothing newer needs. An untaken delivery that old no longer goes first. A
   rule never takes one of these lines;
3. the user's latest `preference` and `user-correction` records, by the day they were said: two shared, two of this project;
4. only when open work leaves lines free, this project's strongest other durable records, up to the durable limit.

Retired, expired, flagged, disputed and conflicted records, another project's records, a record whose `repo:` label names
another project, and a record tagged `reach:search-only:<reason>` are never shown by themselves, in a cleanup signal
either (the one signal names durable records that open alike and whose bodies overlap); `recall` and `show` still find the last kind and say why (`· search only: <reason>`). To have a record always shown, save the same text again with the label **and the topics it already has**
(a repeated save replaces the whole topic list): `mem add durable <type> "<same text>" --topic <each topic it has> --topic
audience:main`, with `--scope global` for a record all projects share. A line ends with `…_` and the last six characters of its id (`mem recall <six characters>` finds it), and a
shown record is not offered again to that session as a prompt candidate.

The everyday reads show the classification already made on lines they already chose. They never select, rank,
add or remove a record, and the notes drop first when space runs out:

- `mem inject`: after the record sections, `## Inferred topics shared by the lines above (not evidence)` names at
  most two inferred topics that two or more shown lines share (`  <topic>: <n> of the lines above`). The note lines
  are not bullets, so `MEM_INJECT_MAX_BULLETS` and the record lines are unchanged; a block that was already cut, or
  that cannot hold the note, gets none. The ids touched and logged stay the same.
- `mem candidates`: under a shown candidate line (under its optional `  > ` body line), `  confirmed: replaces <n>
  earlier <type>` counts the earlier records it directly replaced (both ends inside the fence below; no id, no text)
  and `  inferred topic (not evidence): <topic>[, <topic>]` names its inferred topics. They go in line by line within
  the same byte budget, history first; candidate lines, the selection, the seen history and the receipt are as before.
- Text `mem recall "<query>"` (current project, not `--head`, `--topic`, `--all` or `--scope global`): after the results,
  `## related — shares an inferred topic with the results above (not evidence, not results)` lists at most three
  active records sharing an inferred topic of a result, each as `[tier/scope/type] …_<six hex> · <topic>` plus its
  title: the chosen answer before the question for an answered decision, else the title someone wrote, else the
  record's valid short title followed by `(inferred title)`, else `(title from the body; not shown)`. The six
  characters are the end of the id, and `mem recall <six characters>` finds the record. `--tier` applies. A
  `(+<m> more …)` line counts the rest (`or more` when a topic's newest-64 window was full). Related records are
  not results: no access date, no event, nothing in `--json`.

Every note uses only records inside this project's structure fence (active working/durable; not pending, flagged,
expired, a disputed preference or in an unresolved sync conflict; history also admits the superseded end) and only
classification rows whose fingerprint still matches and that no undo removed. On each record an authored topic
takes precedence over the same inferred topic, ignoring case and repeated whitespace. Adding it later leaves the
classification intact and removes that topic from the record's inferred notes and recall seeds. A topic name is shown whole with
control characters blanked (a name over 60 characters is not shown) and is never put into a command. A missing or
unreadable classification table leaves every output as it was. There is no switch; worker sessions still get no
candidates or SessionStart summary, and `bootstrap-context` never uses the classification. Authored-topic members of a related
topic are found by exact index match on the topic key and the result's own spelling, so a spacing variant held by
neither can be missing from the related section.

### Relation file for a viewing app (memory-system D-95)

`mem structure graph [--out FILE]` writes, only when called, this project's relations as a new private (0600)
local JSON file (default `$XDG_STATE_HOME/agent-memory/memory-graph-<time>.json`). The store is read read-only at
one committed state and never changed; an existing path (file, link or folder) is never replaced and a failed write
leaves no partial file. Nothing is sent, uploaded or synchronized.

```json
{"version":1,"topics":[{"id":"T1"}],
 "records":[{"id":"R1","state":"active"},{"id":"R2","state":"active"},{"id":"R3","state":"superseded"}],
 "edges":[{"source":"R3","target":"R1","kind":"replaced_by","basis":"confirmed"},
          {"source":"R2","target":"R1","kind":"related","basis":"inferred"},
          {"source":"R1","target":"T1","kind":"topic","basis":"inferred"},
          {"source":"R2","target":"T1","kind":"topic","basis":"inferred"}]}
```

Records are the current ones inside the structure fence and the past ones their replacement chains reach (history
fence at both ends). Edges: `replaced_by` (older → newer, `confirmed`), `related` (an explicit `related:` or bare-id
link, `confirmed`; a valid inferred candidate between two current records, `inferred`, left out when an explicit
link joins the pair) and `topic` (current records only; an authored topic `confirmed`, an inferred one `inferred`;
authored and inferred spellings of one topic key are one `T`). There are no other keys or values: no topic names,
titles, ids or pieces of them, bodies, paths, artifact refs, sources, fingerprints, types, labels, dates, strengths,
mechanical (shared-entity) candidates, or records outside the fence, and no switch to add names or text. Numbers are
a fresh random permutation on every run, so lists in number order reveal no stored order and two files' numbers do
not correspond. The command's output says so and adds the limits: the file is local and was not sent, the shape of
the links can still point to particular records, and an app on another device reads it only from a copy the user
makes.

### Answers for an app on this machine (memory-system D-98, D-101)

`mem view` (`view.py`) prints one line of JSON and changes no record: `memory.db`, its `-wal`, access dates, events,
notices, caches and bytecode stay as they are. While Hearting has the store open, SQLite itself updates its shared
index file `memory.db-shm` for any reader, this one too; with the store closed no file is touched or added. It reads
one moment of the store with `mode=ro` and `query_only`, so a writer is not held up. A caller outside a shell uses the fixed path `python3 ~/.local/share/hearting/current/tools/memory/mem.py view …` and does not
open `memory.db` itself.

```json
{"schema":"hearting-memory-view/v1","global_total":2,"projects":[{"project_key":"git:…","total":6}],
 "folders":[{"folder":"/absolute/path","project_key":"git:…"}]}
{"schema":"hearting-memory-view/v1","project_key":"git:…","total":6,
 "parts":[{"name":"…","about":"…","count":2}],
 "records":[{"id":"…","title":"…","short_title":"…","type":"decision","group":"decided","tier":"durable",
             "created":"2026-12-01","updated":"2026-12-03","parts":["…"]}]}
{"schema":"hearting-memory-view/v1","project_key":"git:…","record":{"id":"…","…":"as in records","body":"…"}}
```

`list` and `record` take exactly one of `--project <key>` and `--global`; both or neither is a usage error (2).
`--global` asks for the records of every project. The answer has the same fields, with `project_key` `null` and the
parts the user listed for these records ("Parts of a project"); `[]`, on every record too, while there is no list.

- **Records:** scope `project` and exactly this key (`--global`: scope `global`), inside the current-read fence
  (`exclusion_case`), without `tidy_apply.FORBIDDEN_TYPES` (compared without case and outer blanks); newest first. A
  record of scope `project` whose key is empty or `global` belongs to no project and is in no answer. `total` counts the
  same ones. Neither answer holds a record of the other; `projects` gives the records of every project as `global_total`
  alone, the same number as the `total` of `list --global`. The list of parts of every project is in neither, while a
  project's own list is one of its records.
- **`folders`:** each `--folder` in the order given, with the key `project_key` gives it. `null` means no such folder,
  a relative path, or no answer from git within four seconds. The folder alone decides; `GIT_*` of the caller's
  environment is not followed. A key read back from an app stands for itself and the names that project had before
  (D-116). `projects` lists no name that another project reads: those records are in that project's count. Records kept
  under a folder's label before it had an address (D-96) are a project of their own here.
- **`parts`:** the user's list in its order and present names; a record's part counts only while its text is the one it
  was filed with. No list gives `[]`.
- **`group`:** `decided`, `todo`, `learned`, `where` or `other`, from the last word of the type.
- **`short_title`:** the plain line tidy gave the record for a person ("Short titles"), while the record's text is the
  one it was written for; otherwise `null`, and `title` is what there is to show.
- **`masked`:** `true` on a record when a value in its title, short title, type or part names (or, in `record`, its
  body) looked like a secret and was replaced by `[redacted]`; otherwise the field is absent.
- **What the mask misses:** it goes by shape, not by meaning. It misses a value of five characters or less
  (`token=Qw9zz`; not after an upper-case name as in `HOST_TOKEN=`), a short value beside its name without `=` or
  `:`, a lower-case plain `key=`, a hex run with no name, a value in Korean and a password made of plain words. An
  `id` starts with the type and the first words of the text in lower case and is given as it is, because the app
  hands it back: a record whose text starts with a secret keeps it there.
- **Exit codes:** 0 an answer (a project without memory has `total` 0); 4 no such record to show, without
  saying why (a record of every project asked for by `--project`, one of a project asked for by `--global`, a type
  that never shows, an unknown id); anything else is a failure, with nothing on stdout.

A field keeps its meaning and stays; a new one may be added; a changed meaning is a `v2`. `tests/test_mem_view.py`
holds the shape.

## Curator safety invariant (D-18/D-35/D-40)

There is no automatic distiller (D-78): the main session decides in the moment
what to write, and an ordinary lifecycle write declares one of `decision`,
`user-correction`, `unresolved-obligation`, or `artifact-pointer`; the latter
requires `artifact_refs` and must not duplicate artifact prose. An explicitly
requested personal example follows the separate user-directed path below. A manual write of an
`unresolved-obligation` or `obligation` record keeps its writing session among the
entities as `maker-session:<harness>:<session id>` (left empty when the session is
unknown); a later replacement keeps the first writer, and the steward check reads it. Guarded
mutation commands (merge/prune/supersede/delete/restore) are called directly by
the acting agent — main session or a manual cleanup pass (D-80) — after reading
`curate-snapshot`. Each command enforces its own project whitelist. Pending
records are protected both in snapshot membership and through a
transaction-time DB check. Prune, merge, and delete retain recoverable
graveyard data.

These safeguards validate operations; they do not decide meaning. Main agents
and manual cleanup passes make contextual decisions about whether any action is
useful. Keyword lists, fixed phrases, content categories, record types, scores,
and confidence thresholds never substitute for that judgment.

## Retrieval boundary (D-40)

- `show`, explicit recall/full, and SessionStart injection do not consume a
  handoff. Main-session recall/show update `last_accessed` unless `--no-touch`
  is supplied. Scout no-touch reads also skip lookup events, exchange notice
  consumption, and the read-trigger. Source upsert/body dedup never lowers
  pending to ordinary.
- Prompt-submit hooks mechanically query only the capsule index on every
  eligible main prompt. They expose bounded candidates but never classify
  relevance or adopt a record. The agent ignores unrelated candidates and
  reads a relevant record in full before applying it.
- A successful candidate probe publishes a same-turn receipt, including a
  legitimate zero-hit result. Search errors publish no receipt, and no material
  change waits on one. When the hook is unavailable, `mem recall` searches and
  `mem recall-gate` can record an explicit `recall`/`skip` decision. Registered
  route-bound workers are exempt from main-session memory lifecycle.
- FTS/BM25 ranking, CJK/identifier tokenization, scope fences, and limits
  organize candidates and explicit results; they do not decide relevance.
- Retrieval telemetry stores no raw prompt and distinguishes `candidate-probe`,
  `candidate-probe-error` (a failed search or, with an empty query digest, a
  prompt nothing was searched for because the bridge could not tell what it
  was), `explicit-recall`, `show`, `session-inject`, and
  `consume`.
- Telemetry defaults to
  `$XDG_STATE_HOME/agent-memory/recall-events.jsonl` (fallback:
  `~/.local/state/agent-memory/`) outside both the compatibility-dump location
  and immutable operation exchange.
  `MEM_RECALL_EVENTS` overrides the path.

## Write telemetry and diagnostics (Cluster J)

- Every mutation appends one bounded `write-events.jsonl` entry with
  `ts/action/id/tier/scope/type/actor/sid/cwd/snippet`. Rotation keeps at most the
  recent 500 lines within a 256 KiB bound. This local telemetry is not mirrored.
- Journal precedence is `MEM_WRITE_EVENTS`, then a path beside an overridden
  `MEM_STORE`, then `$XDG_STATE_HOME/agent-memory/write-events.jsonl`.
- Telemetry is fail-open; a logging failure never blocks a mutation. Graveyard
  recovery remains fail-closed because it protects destructive actions.
- `delete` retains the known pre-delete content in its bounded snippet. Older
  blank events remain unchanged and displays explicitly name missing content.
- Actor precedence is explicit `MEM_ACTOR`, distiller context, operation-specific
  defaults, then `manual`. Curator application sets `MEM_ACTOR=curator`.
- `mem log` is a timeline and complements rather than replaces `stats`.
- `mem doctor` is read-only. Its findings are evidence for an agent; it does not
  automatically consolidate, merge, graduate, or delete records.

## Exchange policy

`${XDG_CONFIG_HOME:-$HOME/.config}/hearting/memory-sync.json` holds the shared
exchange policy — `enabled`, `remote_url`, `ref`, and `exchange_dir` — and every
adapter reads it. Only one runtime keeps a settings file able to carry
environment defaults, so a policy stored there alone would leave the others
synchronizing local-only. The process environment overrides the file
field-for-field, which keeps one-off and test runs unaffected by it.

`harness memory join --remote-url <url>` writes that file and then joins this
store; `harness memory status` reports the recorded policy. When the remote
could not be reached the join says so and exits 1; the same command tries the
exchange again.

The exchange runs git without the person's configuration, except its login: for
an `https://` remote their own `credential.*` settings come along, so git asks
the helpers it always asks (`gh auth setup-git` registers one, macOS has its
keychain). `MEM_SYNC_GIT_ASKPASS`, when set, is used instead. An `ssh` remote
uses the key that ssh finds by itself.

## Environment overrides

- `MEM_STORE` controls both `memory.db` and `dump.jsonl` location.
- `MEM_SYNC_REMOTE=1` is the canonical explicit opt-in for immutable protocol-v2
  remote exchange. Unset or `0` keeps synchronization local.
- `MEM_DUMP_PUSH=1` is a deprecated compatibility alias used only when
  `MEM_SYNC_REMOTE` is unset. It selects v2 exchange with a bounded warning and
  never pushes or overwrites the compatibility dump.
- `MEM_SYNC_DIR` selects the absolute private dedicated exchange repository;
  the default is
  `${XDG_STATE_HOME:-$HOME/.local/state}/hearting/memory-sync/exchange`.
- `MEM_SYNC_REMOTE_URL` optionally selects its remote URL. Otherwise sync may
  derive `origin` from the compatibility-dump mirror repository.
- `MEM_SYNC_REF` selects the full protected v2 ref and defaults to
  `refs/heads/hearting-memory-v2`.
- `MEM_INJECT_MAX_CHARS`, `MEM_INJECT_MAX_BULLETS`,
  `MEM_INJECT_MAX_WORKING`, `MEM_INJECT_MAX_DURABLE`,
  `MEM_INJECT_CLEANUP_LINES`, and `MEM_INJECT_SNIPPET_CHARS` tune bounded
  injection budgets. Defaults are 2,000 characters, 21 bullets, 8 working,
  4 durable (after the always-shown lines; these three are set in `reach.py`), 2 cleanup lines, and 100 characters
  per snippet. When the lines do not fit, the cleanup lines go first and the
  snippets are shortened, down to 40 characters and the always-shown ones last,
  before a record line is dropped.
- `MEM_DISTILL=1` is only an actor label in `mem.py` and a Fleet/peer
  classification now; no hook tests it (there is no distiller, D-78).
- `MEM_EXCHANGE_AUTO=0` turns the automatic background exchange off (an emergency
  switch). `MEM_SYNC_READ_INTERVAL_SECONDS` sets the read trigger's ten-minute
  interval. `MEM_EXCHANGE_WINDOW_SECONDS` (default 20) is the batching window, for
  tests. `MEM_CANDIDATE_BODY=1` enables the short candidate body (off by default).
  `MEM_CANDIDATE_SEEN` moves the candidate history; `MEM_CANDIDATE_DEDUP=0`
  disables it and exists only for the replay measurement.
  `MEM_EMBEDDING_RECALL=1` enables embedding neighbors on explicit `recall`
  (off by default; never on `bootstrap-context` or `inject`).
  `MEM_EMBEDDING_MODEL_DIR` overrides where the model lives (default
  `embedding-model/` beside the store directory, i.e. `STORE.parent /
  "embedding-model"`). `MEM_EMBEDDING_MODEL_BASE` overrides the download
  base URL (default the pinned Hugging Face commit).
- `MEM_WRITE_EVENTS`, `MEM_ACTOR`, and `MEM_SID` override telemetry metadata.
- `mem-recall-inject.sh` is the fail-open prompt bridge for `mem candidates`.
  It exposes only active current-project/global capsule headlines and IDs (at
  most two, at most 600 UTF-8 bytes), never record bodies. A successful
  probe writes a same-turn receipt under `MEM_RECALL_RECEIPTS`; raw prompts are
  not written to telemetry or receipts. The model must inspect a relevant
  record in full before applying it. Registered worker sessions stay silent.
- `MEM_RECALL_EVENTS` and `MEM_RECALL_RECEIPTS` override the bounded telemetry
  and same-turn receipt locations for tests or private runtime projection.

## Embedding neighbors (opt-in)

With `MEM_EMBEDDING_RECALL=1`, an explicit `recall` appends up to three
ONNX int8 neighbors (`intfloat/multilingual-e5-small`, cosine ≥ 0.85) after
the FTS results, marked `(임베딩 이웃)` in text output and
`embedding_neighbor: true` in JSON. FTS ranking is unchanged and neighbors
never displace an FTS hit; `bootstrap-context` and `inject` never use them.
Off by default: no imports, no table, byte-identical output. When enabled,
the quantized model and tokenizer download on first use (pinned commit,
sha256-verified, whole-download 20-second deadline) into
`embedding-model/` beside the store directory (override with
`MEM_EMBEDDING_MODEL_DIR`); `onnxruntime` and `tokenizers` must be
importable by the Python running `mem.py` — if they, the model, or the
weights are missing or broken, recall silently stays FTS-only. Vectors
live in the derived local-only `record_embeddings` table (excluded from
export/sync, rebuilt locally, deleted with their record); writes never
embed — an enabled writable recall lazily fills at most 100
missing-or-changed rows per call on its own connection (a locked cache
write is skipped at once rather than stalling the FTS result), so a later
recall completes the backfill. `--no-touch` recall never gets neighbors.

## Operational contract

- Schema v7 adds bounded retrieval capsules, normalized topics, and non-destructive
  temporal supersession to the v6 record contract. The v27 schema-v8 migration
  adds local replica/outbox/applied/frontier/conflict/peer/quarantine tables;
  v28 schema v10 adds sealed migration receipts, the writer-fence contract,
  and bounded last-failure/status evidence without exchanging rebuildable indexes.
- `dump.jsonl` is ID-sorted with `sort_keys=True`, one record per line, and
  explicit JSON `null` values. It is a v1-compatible materialized view only;
  exact v2 recovery requires protected immutable objects plus a consistent
  local backup or a separate lossless v2 bundle.
- SessionStart injection may remain adapter opt-in when start events repeat on
  resume or compact. Nothing runs at SessionEnd; the background exchange above
  covers writes and reads, and adapters pass the user's remote opt-in
  environment unchanged.
- `recall.sh` is a thin wrapper over explicit `mem recall`.
- `register-postit` and `.postit-roots` exist only for legacy Markdown migration.

`index-check.sh` remains a separate checker for the legacy
`projects/*/memory/MEMORY.md` text index. Store search indexes are owned by
`mem index` inside `memory.db`.

### Personal examples at use time

When the user explicitly asks to keep a particular case, the main conversation judges the request
and scope and writes it immediately. The current project is the default; global is for a case the
user explicitly chose for every project. Give the case a short title with at least two independent
searchable words apart from routing names and a `field:` or `unit:` label. Write the title in the
user's own words and language, without translating them. Supply the body,
`--headline` and `--topic` as literal arguments to `mem add durable personal-example`. In a shell,
quote all values as data, never interpolate user text into shell source; a quoted here-document or
an argument list passed directly to a subprocess can preserve quotes, dollar signs, backticks and
newlines. Put options before `--` and the body after it when it starts with a hyphen.

Use `--scope=global` only when explicitly chosen. Exact same-body, same-scope records are preserved
without reinforcing or replacing metadata. The one-line JSON result gives the stored body, scope,
lookup query, topics and the work field names, with newlines escaped as data. A failed or invisible match is unconfirmed;
choose a descriptive title and the applicable work label and retry without broadening the scope.
Input that would be redacted is refused instead of claiming an exact save. `mem add --help` lists
the options and the work fields. The session-tidy applier does not create
or repurpose personal examples. When guidance or a capability calls for an example, use its work
words, with the known label when there is one, supplied as data:
`mem examples --topic="$case_topic" -- "$case_query"`. An input the person typed also brings the best
matching case into `mem candidates` itself: one title in one of its two places, once per session, and
`mem show <id>` opens it. Text another session sent does not, and without a matching case the output
is unchanged.
A worker receives matching titles from its route and task in the same lookup as preferences. Titles
use only the space left after preferences. A main session can use the same lookup when useful. Open
a chosen title with the same query and topic plus `--open <id>`, or with `mem show <id>` alone. Both
recheck the current record and audience before opening it. Titles are not instructions or approval. An empty or unreadable store
changes nothing. This lookup uses title, aliases, and entities, so give a new record a descriptive
headline or `--alias` when the work may be described in different words. At least two useful
words must match; a single generic overlap is not enough. A word is one run of letters or digits,
so a hyphen, underscore or slash reads like a space. Two Korean words of two letters or more also
match when one's first two letters are among the other's first three (`주문`, `주문할지`, `재주문`).
A `field:` or `unit:` label never leaves a case out: among equal matches the one whose label is
asked for comes first. `audience:`, `repo:`, project scope and record state still limit it. Routing
labels, unit names and the saving session's marker do not count as content words. Limits: a title
moved into another language shares no word with the task, two common words can show an unrelated
title, a shared beginning can show one unrelated title
(`사용기` for `사용기한`), a joined spelling does not match a split one (`rerun`, `re-run`), and a
long text is read for its first 32 words.
