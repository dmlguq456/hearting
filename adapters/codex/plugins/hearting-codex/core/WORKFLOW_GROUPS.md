# Campaign workflow groups v1

The producer may declare a small, evidence-backed view of a subgoal within one
campaign. It does not create a cycle, change route lineage, or alter a manifest.
The only current file is
`campaigns/<current-campaign-locator>/workflow-groups.json`.

The background review after a seal no longer declares or changes groups. Groups are
handled by `artifact_workflow_groups.py prepare|apply|verify`, the join at `begin`,
the withdrawal of an empty member by route auto-close, and `cycle-move`; an existing
declaration is still read and moved as before.

## Stored declaration

```json
{
  "schema_version": 1,
  "contract": "artifact-workflow-groups/v1",
  "artifact_root_id": "root_<32 lowercase hex>",
  "repository_id": "repo_<32 lowercase hex>",
  "campaign_id": "camp_<32 lowercase hex>",
  "groups": [{
    "group_id": "wgrp_<32 lowercase hex>",
    "title": "Human subgoal",
    "members": [{"cycle_id": "cyc_<32 lowercase hex>", "stage_label": "Stage"}],
    "relations": [{
      "from_cycle_id": "cyc_<32 lowercase hex>",
      "to_cycle_id": "cyc_<32 lowercase hex>",
      "kind": "precedes",
      "rationale": "The documented input actually used in the next cycle.",
      "evidence_refs": [{
        "path": "campaigns/<campaign-locator>/<cycle-locator>/artifacts/<bucket>/<file>",
        "artifact_id": "art_<32 lowercase hex>",
        "artifact_revision_id": "arev_<32 lowercase hex>",
        "sha256": "sha256:<64 lowercase hex>"
      }]
    }]
  }]
}
```

Objects have exactly these keys; duplicate JSON keys and unknown versions are
invalid. Group IDs use 128 random bits, never a title/date/path hash. A member
is in at most one group in its campaign and must occur in the current
`campaign.json.cycles`, producer cycle record, and physical `.cycle.json` with
the same ID and campaign binding. `campaigns/INDEX.json` is an atomically
replaced ID-to-path *derived cache*; those records, rather than the index alone,
are authoritative. An index mismatch makes a reader ignore this one campaign's
declaration.

Member array order is display order only. `precedes` says that material or a
criterion from the source was actually used as target input. `followup` says a
result or handoff was continued. `retry` says an unsuccessful result was
retried. None claims cycle completion order. These directed edges must form a
DAG. `parallel` needs explicit concurrent-work evidence; its two IDs are
lexically ordered and it is not a DAG edge. A pair cannot have two relations,
including reversed directions. A parallel pair cannot be directly or
indirectly reachable in the directed DAG. No relation means unspecified,
never inferred parallelism. Route `parent_cycle_id` and `depends_on` keep their
own meanings and do not imply a group relation.

Evidence paths are root-relative POSIX paths beneath the `artifacts/` of that
relation's source or target cycle, at most 512 UTF-8 bytes. Empty, `.`, `..`,
backslash and absolute segments or symlinks are invalid. Each ref names a
regular file in the current sealed/open manifest. Its artifact ID, revision
ID and `content_digest` must match the observed file bytes when newly
declared. The IDs and digest record historical evidence; they do not assert
the cycle's current success. Checkpoint updates unrelated to the evidence
file do not invalidate the group. Readers take status, title and primary
artifact from the current manifest/list result. A changed or missing evidence
file makes that evidence `stale`, while an exceeded read budget or a file that
changes during verification is `unverified` and cannot prove a current edge.
Missing open cycles in a materialized list remain member placeholders.

Titles have 1–120 Unicode code points, stage labels 1–40, rationale 1–280;
all must be NFC, one line, with no surrounding space or control characters.
Each group has 1–64 members and 0–128 relations. Limits per file are 32 groups,
256 members, 256 relations, 512 evidence refs, 8 evidence refs per relation,
256 KiB of declaration bytes, 16 MiB per evidence file, and 64 MiB of unique
evidence file bytes. A path is hashed once per request. The producer rejects
oversized new declarations. A reader that exhausts its 64 MiB request budget
keeps structurally valid groups and marks unexamined evidence `unverified`
(`read-budget`, `size-limit`, or `changed-during-read`). A structural, identity
or unsafe-path failure ignores only this campaign's declaration and leaves the
flat cycle list available.

`artifact_workflow_groups.py prepare` is read-only for the artifact root. It
binds current evidence and metadata preimage bytes; the default merges new
groups, members and relations without removing existing ones. `--replace`
explicitly replaces or withdraws them. `apply` takes the producer admission
lock, rechecks preimage and newly bound evidence, then atomically replaces one
metadata file. An identical replay verifies; a different concurrent successor
is a conflict. `verify` checks current structure/identity and reports stale or
unverified evidence separately. An explicitly carried same-campaign group
context can add a new cycle as a member during the existing producer `begin`;
the parent cycle alone cannot do so. `compose` preserves that explicit campaign
and group identity in the existing sealed work request. A later `start`/resume
restores it through the normal producer preparation, even in a fresh process;
a different campaign or conflicting explicit group is rejected. Routes without
this optional context retain their existing behavior. No new workflow gate or
user input is required.
The final recheck covers newly authored evidence immediately before apply;
independent writers can still alter artifact bytes afterward, so the declaration
does not claim an atomic snapshot of external artifact writes. Historical stale
evidence remains readable and does not block an unrelated merge.

## Cross-root cycle relocation

`cycle-move` carries a group when all its members are selected. Its group ID,
title, stage labels, relations and exact evidence identities/digests remain;
only root/campaign/cycle locators change. The normal prepare/apply checks own
membership, evidence, target merges and preimage conflicts. A partial selection
does not split the group or mint an ID: the receipt names the omitted scope and
reason. Unreadable declarations, stale evidence and target conflicts remain
unconfirmed rather than looking like an empty successful transfer.

The existing relocation journal preserves the original declaration and metadata
intent before effects. Source withdrawal removes departing members from current
membership, retaining untouched groups and historical bytes. Ordered admission
locks and the existing locked apply validation protect metadata replacement;
the same move command resumes interrupted effects without duplicating groups.
Group outcomes are separate from cycle payload movement. Old committed moves
without a group observation stay explicitly unobserved and are not backfilled.
Dry-run writes no campaign/group/operation and allocates no identity. No new
gate, input, flag, state store or recovery command is introduced.

## Background review of newly sealed cycles

A newly sealed cycle with no judgement record yet is reviewed in the background right after it seals.
This is the one background judgement: **one model call per campaign per sweep**
decides the title, summary, branches, and kinds of the campaign and of every target
cycle ([ARTIFACT_META.md](ARTIFACT_META.md)). It neither reads nor writes
`workflow-groups.json`, so a full or broken declaration cannot hold back a title. The
trigger is a best-effort detached `artifact_workflow_group_review.py sweep --auto`; it
never delays, fails, or changes a seal, and a busy or failed run is retried by a later
seal. A seal starts no other judgement job.

- **Targets (auto).** Sealed cycles with no judgement record that sealed at or after
  the record's `enrolled_at`; failed cycles with fewer than 3 hard failures
  (`invalid-response`, `apply-failed`); and cycles judged while open, of any verdict, that have since
  sealed (once). Enrollment is written by the first automatic sweep that receives a
  trigger cycle, before any model call. Without it, only the trigger cycles are
  reviewed; historical cycles are reviewed only by an explicit `sweep --cycle` or
  `--since`. A cycle in a group is judged like any other; a record written before this
  change with `joined`, `new-group` or `member` is never selected again, so past cycles
  are not judged retroactively, and an `unassigned` one judged while open is selected
  once after it seals. A campaign whose `meta.json`
  breaks the contract is skipped whole, with a warning, before any model call.
- **One call.** Each campaign is asked once per sweep with at most 16 targets and
  the existing input budgets; targets beyond them are not marked handled and wait
  for a later seal. The input adds the project vocabulary, the current metadata, the
  fields a person fixed (`protected_fields`), and the target list
  (`metadata_target_ids`).
- **Criteria.** The title and summary use words a person who did not do the work
  understands; branches and kinds come from the project vocabulary. No keyword list
  decides that, the model does.
- **Who decides.** The model decides meaning (`light` profile through the shared
  provider cascade). Deterministic code only selects and bounds the input, checks
  the response's structure (the closed `metadata` and `new_branches` keys, text
  limits, vocabulary), and writes through `artifact_meta` under the one admission
  lock with its protected-field, vocabulary, and ID rules, always in merge mode.
- **Failures.** A structurally invalid response rejects that campaign's review and
  changes no metadata, vocabulary, number state, or history line. A write that stops
  after its commit point is finished by the next write. The short reason of a failed
  review (a code such as `json-invalid` or `empty-response`, never model text) is kept
  in the record's `reason`, which may also carry one short error line from each
  provider that failed — never the sent prompt and never model text.
- **Record.** `.runtime/artifact-producer/v1/workflow-group-reviews.json` is
  producer-only and Cairn does not read it. Per cycle it keeps `verdict` (`titled`,
  `failed`, `withdrawn-empty`; the older `joined`, `new-group`, `unassigned`, `member`
  stay readable but are no longer written), the reason, `profile`, `harness`, and
  failure counters; it names no vendor model. A corrupt or foreign record is never
  overwritten and pauses `--auto` sweeps. When route auto-close ends a member cycle
  with no durable output (abandoned, no manifest), the same sweep withdraws that
  member and the relations ending at it through `prepare` → `apply` → `verify` (a
  group left empty is dropped) and records verdict `withdrawn-empty`. A missing or
  invalid declaration or a concurrent change only defers this to a later sweep; it
  never changes the seal.
- **Switches.** `HEARTING_WORKFLOW_GROUP_REVIEW=off` disables the trigger and `--auto`
  only; an explicit `sweep`, including `--dry-run`, is unaffected.
  `HEARTING_CAMPAIGN_TITLE_AUTO=off` keeps the automatic sweep from writing a
  campaign title only. The `campaign_ids=` selector of `sweep` is internal;
  `campaign_title_repair.py auto|backfill` call this same sweep.

No new gate, input, or agent obligation results from this review.
