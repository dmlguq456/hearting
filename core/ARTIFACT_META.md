# Artifact metadata and the history line (v1)

Campaigns and cycles carry an easy title, a one-line summary, branch tags, kind tags,
and a short ID. Everything below is **producer-owned metadata about existing
artifacts**: it never changes a manifest, a route, `campaign.json`, a cycle boundary, or
the old display declarations. **Nothing here is a gate, a required input, an approval,
or a duty of an agent or a user.** Without any of these files every reader falls back to
the old display declaration and then to the folder name.

One writer path (`utilities/artifact_meta.py`) and one recorder
(`utilities/artifact_history.py`) serve the background review, a person, and an agent,
identically for Claude, Codex, and OpenCode.

## Public files

### `campaigns/<campaign-locator>/meta.json` — `artifact-meta/v1`

```json
{
  "schema_version": 1,
  "contract": "artifact-meta/v1",
  "artifact_root_id": "root_11111111111111111111111111111111",
  "campaign_id": "camp_22222222222222222222222222222222",
  "campaign": {
    "short_id": "CMD-03",
    "aliases": ["OPS-02"],
    "title": "명령어 인식 모델 TTS 화자 추가 (V8)",
    "summary": "네 조건 중 집 적응 모델이 가장 균형 잡힌 결과를 보임",
    "branches": ["CMD", "TTS"],
    "kinds": ["학습"],
    "source": {
      "short_id": {"by": "rule", "at": "2026-10-01T09:00:00Z"},
      "title": {"by": "model", "at": "2026-10-01T09:00:00Z"},
      "summary": {"by": "model", "at": "2026-10-01T09:00:00Z"},
      "branches": {"by": "model", "at": "2026-10-01T09:00:00Z"},
      "kinds": {"by": "model", "at": "2026-10-01T09:00:00Z"}
    }
  },
  "cycles": {
    "cyc_33333333333333333333333333333333": {
      "short_id": "CMD-03.4",
      "aliases": [],
      "title": "집 적응 모델 비교",
      "summary": "집 환경에서 네 조건의 오류를 비교함",
      "branches": ["CMD"],
      "kinds": ["평가"],
      "source": {
        "short_id": {"by": "rule", "at": "2026-10-01T09:00:00Z"},
        "title": {"by": "model", "at": "2026-10-01T09:00:00Z"},
        "summary": {"by": "model", "at": "2026-10-01T09:00:00Z"},
        "branches": {"by": "model", "at": "2026-10-01T09:00:00Z"},
        "kinds": {"by": "model", "at": "2026-10-01T09:00:00Z"}
      }
    }
  }
}
```

UTF-8, `ensure_ascii=False`, NFC strings, last byte LF, replaced atomically. Every field
of an entry is optional; the writer adds fields as they become known.

- **Limits.** `title` 1–120 characters, one line. `summary` ≤ 400 characters, one line
  (empty is allowed). `aliases`, `branches`, and `kinds` each ≤ 16 entries without
  duplicates. All text is NFC with no leading/trailing whitespace and no control
  characters. A branch code is 2–5 uppercase ASCII letters; the first branch is the
  representative. `kinds` is a subset of the fixed list 학습, 데이터, 평가, 문서, 운영,
  조사, 배포 (the list is a code constant, not a file). Short IDs: campaign `CODE-nn`
  (two or more digits), cycle `CODE-nn.k`.
- **Identity.** `artifact_root_id` and `campaign_id` equal the root and the campaign of
  the folder the file sits in. `cycles` holds only cycles the producer currently
  assigns to that campaign. A file that came along when its campaign was joined from
  another root names that root until the join, or else the next write, puts this root's
  IDs in with one history line; the proof is a move from that root in the record or the
  manifest of a cycle the campaign holds now, and without it the file stays refused.
  Titles, tags, and sources stay; when a number in it has another owner here the campaign
  takes the next free one (an old number is an alias only when nobody here uses it, alone
  or in front of a cycle's), and a branch missing here brings its definition.
- **Presentation mark (optional).** The campaign entry may carry
  `presentation_kind: "archive_bundle"` — the single allowed value; absence means an
  ordinary campaign. While present, top-level `repository_id` is required and must
  equal the root's `repository_id`, exactly bound together with `artifact_root_id`
  and `campaign_id`. A cycle entry must never carry `presentation_kind`. A wrong enum,
  a wrong type, a cycle-scoped value, or a mismatched ID is a `presentation-*`
  error: the campaign's own meta is skipped with that reason while lifecycle state
  keeps folding underneath it. The writer is the official
  `set --presentation-kind archive_bundle` (a person or an agent may record the
  classification evidence in the existing optional `--reason`; the background
  model judgement never creates it), and `set --presentation-kind none` takes the
  mark off again: the field and its source go, and history keeps one `delete` line. Readers
  skip an invalid mark without repairing it.

```json
{
  "schema_version": 1,
  "contract": "artifact-meta/v1",
  "artifact_root_id": "root_11111111111111111111111111111111",
  "repository_id": "repo_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "campaign_id": "camp_22222222222222222222222222222222",
  "campaign": {
    "short_id": "CMD-03",
    "presentation_kind": "archive_bundle",
    "title": "명령어 인식 모델 TTS 화자 추가 (V8)"
  },
  "cycles": {}
}
```
- **Readers** check only the types and limits of the fields they know and **ignore
  unknown fields** (a later `groups` field does not break them). A campaign that breaks
  a rule has only its own meta skipped, with a warning; other campaigns and the
  old-declaration fallback go on. A writer never overwrites such a file to "repair" it,
  keeps unknown fields it finds, and adds none.
- **Title priority.** Valid `meta.json` title → `campaign-display-titles.json` entry →
  folder name. The old declaration is only read, never written or deleted.

### `.runtime/artifact-producer/v1/project-meta.json` — `artifact-project-meta/v1`

```json
{
  "schema_version": 1,
  "contract": "artifact-project-meta/v1",
  "artifact_root_id": "root_11111111111111111111111111111111",
  "display_name": "명령어 인식 연구",
  "branches": [
    {"code": "CMD", "label": "명령어 모델", "note": "에어컨 명령어 인식"},
    {"code": "TTS", "label": "TTS 데이터", "note": "합성 화자 데이터"},
    {"code": "ETC", "label": "기타", "note": "기존 갈래에 맞지 않는 작업"}
  ]
}
```

Exactly these five top-level fields; the fixed kinds, sources, and counters are not in
the file. The vocabulary holds at most **12 general branches**; the reserved fallback
`ETC` (label `기타`) is not counted, so the file has at most 13 entries (public limit 16).
A project with no vocabulary gets its starter list from the first judgement. When the
cap is reached, the writer replaces a proposed new code by `ETC`. The writer limits a
label to 40 and a note to 120 characters (stricter than the contract, which only needs
strings). Without a project file the default display name is the project folder name.

### `.runtime/artifact-producer/v1/experiment-catalog.json` — `experiment-catalog/v1`

What each experiment condition is called, what it changes and why it was tried, what it is compared
with, what it scored, and what the goal and deciding metric are. One file per project root, next to
`project-meta.json`.

```json
{
  "schema_version": 1,
  "contract": "experiment-catalog/v1",
  "artifact_root_id": "root_11111111111111111111111111111111",
  "revision": 3,
  "updated_at": "2026-11-13T10:00:00Z",
  "terms": [{"term": "fix", "meaning": "화자 수 2명 고정 모델(원고의 기준)", "note": ""}],
  "groups": [{"id": "grp_0123456789ab", "display_name": "가상 모델 개선",
              "goal": "AMI Dev에서 var WER이 fix 19.99%보다 낮은가",
              "metric": {"key": "wer", "unit": "%", "direction": "min", "split": "validation",
                         "scoring": "AMI Dev, oracle VAD"},
              "target": {"kind": "fixed", "label": "fix", "value": 19.99, "split": "validation",
                         "scoring": "AMI Dev, oracle VAD"},
              "status": "running"}],
  "conditions": [{"id": "cnd_0123456789ab", "group": "grp_0123456789ab",
                  "display_name": "0.3초 이하 짧은 발화 유지, 최대 10명", "aliases": ["retain030"],
                  "former_names": [], "changes": "short_speech.mode=retain, max_n_spks=10",
                  "compared_to": null, "problem": "짧은 발화에서 화자 누락",
                  "refs": {"runs": [{"run_id": "example-run-001", "row_id": null}],
                           "output_dirs": [], "configs": []},
                  "results": [{"metric": {"key": "wer", "unit": "%", "direction": "min", "split": "test",
                                          "scoring": "cont, midpoint order"},
                               "value": 12.3, "measured_on": "example eval set, 7 channels", "epoch": 30,
                               "checkpoint": null, "measured_at": "2026-11-13", "run_id": "example-run-001",
                               "output_dir": null, "evidence": "campaigns/<campaign>/<cycle>/report/REPORT.md",
                               "note": ""}]}],
  "merged": []
}
```

- **Owns names, goals, comparison meaning, and scored values.** A running run's progress values
  (progress, ETA, metric points, stagnation) stay in the public run record
  (`resource-runs/<run_id>.json`) and are not copied here; a scored value goes into the condition's
  `results`. A run joins a condition through `refs.runs` (`run_id`, optional `row_id`).
- **Results** (`conditions[].results`, optional). `metric` has the group metric's shape and check.
  `value` is a number, or `null` with the reason in `note` when it could not be measured; a value not
  measured yet has no row. `measured_on` says what it was scored on (data and input conditions);
  `epoch`, `checkpoint` (words), and `measured_at` (date) are one field each. A scoring run is a result
  of the condition that made its checkpoint, not a condition of its own.
  A value recorded again for the same condition, metric, split, scoring, `measured_on`, and time point
  (`epoch` and `checkpoint`; the date when neither is given) replaces that row, and history keeps the
  value it replaced; any other adds a row. `merge` carries results over and keeps the target's row
  where both have one, naming the other in `dropped_results`.
- **Editing by name.** `register` with a name the catalog already has edits that condition and adds its
  runs and aliases; with a group it looks only in that group (and creates the condition there when the
  group lacks the name), without one a name two conditions carry writes nothing and names their groups.
  A group name the catalog already has is that group; two groups of one name are refused with their ids.
- **Not `project-meta.json`.** The branch vocabulary classifies work and is closed at five
  fields; condition names change during a run. **Not `shared/`.** That folder holds admitted,
  immutable revisions and is protected by the locator and metadata amendments, so a file that
  changes while a condition is renamed does not belong under it.
- **One write path**: `utilities/experiment_catalog.py` under the root admission lock, one
  atomic replace, and one `kind=meta` history event (`target.type=project`) per changed place.
  Two writers at once both land (each mutation runs on the latest file inside the lock). A
  rename keeps the old name in `former_names`, so notices and cards written earlier still
  resolve; earlier notices are not rewritten.
- **Project boundary.** The file carries `artifact_root_id`. A file whose id is not this root's
  (copied from another project, or the root has no identity) reads as invalid
  (`foreign-root` / `root-identity-missing`): it is never used for names and never written.
  A broken file is never overwritten to "repair" it. Readers ignore unknown fields and a
  writer keeps the ones it finds.
- **A gap is a warning, never a gate.** `lint` and `status` report a missing name, a name equal
  to a run id or file name, a duplicate name, a missing goal, metric, unit, or target, with the
  place in the file (`conditions[<id>].display_name`) and exit 0. Nothing here stops a run, a
  write, or an answer. A name, alias, former name, or run id that two conditions answer to
  resolves to neither (`name-overlap`): a write by it is refused naming both places, and the
  condition id always works.
- **Comparison.** `status` gives a difference only when both values are the condition's latest
  value of the declared metric on a comparable basis: a fixed baseline must declare the same
  split and scoring as the metric; a condition baseline must be declared by its own group with
  the same metric key, unit, direction, split, and scoring, and be at the same epoch. A percent
  difference is in points (`%p`) with the relative change kept separate. A best value is never
  mixed into a latest comparison. Anything else is `no-data` or `not-comparable` with the
  reason; no number is invented. A linked row is read on its own: a row that has ended is not
  running and has no expected time, and the run's progress or ETA never stands in for the row's.
  Two `results` rows go side by side only when metric, unit, direction, split, scoring,
  `measured_on`, and time point all agree (`result_mismatch`).
- Commands: `python3 utilities/experiment_catalog.py show|status|lint|leaderboard|register|result|rename|merge|link|add-term`
  (`--artifact-root ROOT` or `--path PROJECT`; writes take `--dry-run`). `register --why` writes why a
  condition was tried (`problem`). `status --json` carries each condition's `results`.
- `result <condition name|alias|run> --value V --measured-on "..." [--epoch N] [--checkpoint "..."]
  [--split S] [--scoring "..."] [--metric K --unit U --direction min|max] [--run ID] [--evidence PATH]
  [--note "..."] [--measured-at YYYY-MM-DD] [--group G]`: without metric options the group's metric is
  used, and another metric key takes nothing from it. Several rows go in one `--file` (a JSON list or
  one object per line, each with `condition`), all or none.
- Advice: `python3 utilities/experiment_catalog.py scan [--file F]` reads a text on stdin or from a file and
  reports run ids, aliases, and former names the text uses without the condition's catalog name (JSON, exit 0;
  it never blocks, rewrites, or asks). It stays quiet when unsure: one-letter, plain-word, number, and version
  aliases (`E`, `base`, `0.3`, `v2`) and tokens in code, quotes, paths, URLs, file names, or commands.

### `현황.md` / `STATUS.md` — the project status document

One short page a person reads first to see where a project stands. Fleet puts its one
line on the project's OVERVIEW rule and its parts at the top of the project page.

**The campaign document is made by code. A main session does not edit it by hand.** The
entrance refresh worker (`utilities/campaign_document.py`, one turn after a begin, any
close or a seal; the generator leaves a close that is not proven out of the document) writes `campaigns/<campaign>/campaign.md` for each campaign that
moved: the sections `## 하는 중` → `## 최근에 끝난 것` (→ `## 나중에 할 것`,
not yet written), one line per piece of work, routes of one PR joined. It creates the file or
replaces one whose first line is its marker `<!-- hearting:campaign-document v1 -->`; a
`campaign.md` without the marker, a link, a directory and a hand-written `현황.md` /
`STATUS.md` are never written. Nothing waits on it: without a document, Fleet builds the line
from the routes, questions and results it already shows. **The document says nothing about what
waits for a person's answer: that is a registered question, and a question stands on the
question screens only** (the panel's QUESTIONS, Fleet's question board). An older generated
document that still has a `## 기다리는 것` section is read without it, and the document is
written again as the work moves, without the section.

- **Record pages.** Each line of the document ends `[기록 N ›](<records/<key>.md>)`, a link to
  the record page of that work: `campaigns/<campaign>/records/<key>.md`, where `<key>` is
  `pr-<N>` or, with no PR, the folder name of the cycle its first route stands on (the sealed
  cycle that started last, else the cycle that started last; an ASCII letter or digit first,
  then letters, digits, `.`, `_` or `-`, at most 200 characters; any other name gets no link).
  The same code writes it: first line `<!-- hearting:campaign-record v1 -->`, one line per record
  (a route, a publish, or the supervisor's `RV-…PR<N>….md` review file, found by name and not
  counted in `N`; a review route's rounds share its one line). It writes the pages of the lines
  the document shows. It also draws again a page it already wrote for work that is no longer a
  line (a line that folded after its close, or a close that was not proven), under every name
  the work has had (the PR number became known; a later cycle of a route began in another
  folder): the folder name of each cycle of its routes. Only a name `records/` already holds is
  drawn, so no name is made that was never a page. A work's own page name stays that work's: a
  line's page is drawn first, then a folded work's own, and only then the old names, which never
  take a page a work still owns. A work that went quiet while open stays as it was drawn. A page
  is written only when its text changed. A close that was not proven stays off the document, but
  its page is drawn again with `미확인` where `하는 중` or the day stood (it closed; passing is
  not shown), and with the day once the close is proven. It never deletes a page, and a file of
  that name without the marker, a link or a `records` that is not a folder is left as it is and
  its line has no link.
  A route that closed with a commit (`head_commit` differs from `source_commit`) but no PR
  number is joined to the pull request merge that brought its head in: the first
  `Merge pull request #N` between its head and `origin/HEAD`, `origin/main` or `main` whose
  first parent is not already a descendant of the head. A head on that base's own first-parent
  line has no PR: a commit pushed straight to `main` (even when a longer branch later took
  `main` in by a pull request and came back) or a head that is itself a merge there. A head that
  went through a longer branch is joined to its own pull request into that branch, and a merge
  with three or more parents counts by its subject. Only a full 40-hex `head_commit` and
  `source_commit` are asked; a pass makes at most 40 `git log` calls (its `rev-parse` base
  lookups are not counted) and one timeout ends git for that pass; read only, no fetch. A
  number already known is never changed. `records/` is not a cycle folder:
  the locator, tidy, closeout and residue passes skip it as they skip `journals/`.
- **Where.** `campaigns/<campaign-locator>/campaign.md`, directly in the campaign
  folder, made by the code above. Fleet prefers these campaign pages, reads up to three
  newest summaries on the repo page, and keeps the newest summary on OVERVIEW. A
  hand-written `현황.md` / `STATUS.md` left in the same folder stays but is not shown once
  a `campaign.md` is there, and nothing edits it. Editing a page in place is observed even
  when the campaign directory's timestamp is old.
- **Legacy documents.** With no campaign page, Fleet reads status documents directly
  in a cycle's `artifacts/`, not the chronological research folders. When
  `finalize` picks the
  primary itself, this file is the cycle's primary (`현황.md` first, then `STATUS.md`,
  after the official spec PRD; an explicit `--primary` still wins), and its row carries
  `audience: "user"`; Fleet's project line reads the same file
  (`core/CORE.md` §3, primary selection). Names match NFC-normalized and case-folded. A
  file at the cycle root (`campaigns/<campaign>/<cycle>/현황.md`) makes the seal fail
  with `file-outside-artifacts` and is not read; copies under `_internal/` or
  `versions/`, or deeper inside `artifacts/`, are not read either. These cycle documents
  are legacy: nothing keeps them current now (a finalized cycle still takes writes, D-123).
- **`campaign.md` first.** A campaign folder's `campaign.md` is opened by name before
  any older name (no folder listing, no ownership marker required); too large or unreadable,
  it is unknown and no older name stands in for it.
- **One selection rule.** Fleet and the artifact entrance use the common campaign-document
  reader. Conflicting campaign-root `STATUS.md` / `현황.md` candidates remain ambiguous;
  neither mtime nor a legacy copy resolves that conflict. Unreadable, oversized or symlinked
  canonical candidates remain unknown. Legacy-only pages (a hand-written `현황.md` /
  `STATUS.md`, or one in a cycle's `artifacts/`) keep their read compatibility; the runtime
  never edits them.
- **Other campaign documents.** Optional handoffs and topic Markdown documents
  also live directly under the campaign. The common entrance lists them as
  campaign documents, with their existing ownership and locator; it creates no
  cycle or authority ID for them. Missing identity remains unknown. This does
  not move historical research/cycle documents or require a new page.
- **Reading.** Readers take the one-line paragraph (else the first paragraph above the first
  section that is not the `갱신`/`Updated` stamp, else the title), count the top-level
  bullets under the decisions heading of a hand-written page (`## 결정 필요`, `## Decisions needed`;
  a generated `campaign.md` has none, and a `## 기다리는 것` left in an older one is not counted)
  and take the first bullet under the next heading (`## 나중에 할 것`, `## 다음`, `## Next`).
  A section that records decisions already made (`## 사용자 결정 기록`, `## Decision log`) is
  not counted. The file's modification time is when the status last changed. Fleet shows the
  age in front of a document older than three days. The shell's status popup opens a generated
  `campaign.md` on a list of its sections' own words (what is in progress first, the
  other headings folded, `full document ›` for the whole page) and any other page as it always
  drew it (`core/references/session-shell.md`); a section it does not know is a folded line,
  so a new heading never breaks it.

### `.runtime/artifact-producer/v1/deliverable-decisions*.jsonl`

The append-only decision ledger holds a `deliverable-decisions-header/v1` header
with the root identity and display-only `started_at`, then numbered pieces of
`deliverable-decision/v1` events. Every event has `deliverable_id`, action,
`event_id`, `at` and actor (`session` with harness and SID, or `cli`); `path` is
a display path and `move` also records `from`. Optional `reason` records why;
`add` and `move` carry the result row for the new location and its command-time
version. The first piece is `deliverable-decisions.jsonl` and later pieces are
`.2.jsonl`, `.3.jsonl`, and so on. Pieces hold at most 4 MiB and lines 64 KiB.
Automatic inclusion follows the record format, not the header time. `add`,
`confirm`, `retire` and `move` record the person's decisions without moving
files. An occupied location is refused. A path confirmation resolves the read
copy first and then a completed cycle source; an unknown or ambiguous path
writes no event and exits 1. Events for an ID not yet read apply when it appears.
Numbered pieces are read in order; invalid lines make coverage partial and remain
intact. A foreign root identity refuses the ledger. Writes append under the
ledger lock and never shorten existing history. Occupancy is checked under that
lock against the published decision offsets, location summary and later ledger
events; a conflicting move exits 2 and an already-listed add exits 0. A decision
is applied to the read copy immediately when possible; a busy updater leaves it
for the next worker and reports that it was recorded.

| Deleted | Effect |
|---|---|
| read copy only | rebuild from sources and decisions; coverage is partial while rebuilding |
| ledger only | person decisions disappear; route-sealed `chosen` remains |
| both | rebuild automatic results from sources; manual additions must be added again |

### `.runtime/deliverables/`

This is a rebuildable read copy, not the source of results. `state.json` holds
the cursor, 60-second rescan window, seen sources, decision offsets, failures,
coverage and remaining work. `sources/` relates sources to their facts;
`groups/` holds summaries and bounded fact pieces; `keys/` maps IDs, aliases and
locations to groups; `recent.json` holds at most 500 recent summaries. Only an
update writes keys. A lookup finding a missing or stale key may write a request
in `repair/`, which the next worker verifies and repairs under the update lock.
The worker processes sources in bounded batches and resumes remaining work;
foreground commands apply decisions and eligible retries without scanning sources.
Failures remain visible as partial coverage and never block a finish or seal.

Cycle records may carry `completion` once, when a completed document is first
sealed or the transaction's previous manifest state is known and was not
completed. An already sealed cycle with unknown previous state, or a previously
completed cycle with or without a `cycle_state` cache, does not gain it on refresh.
For a Git document stage, optional `completion.candidate_ids` is a bounded pool
of opaque artifact IDs allocated in the pre-publication journal. It gives each
sorted commit-diff candidate without a declared target a stable ID across a
rebuild, including when Git was unavailable at sealing; recovery reuses the pool.
The route's optional `delivers`, `replaces`, `applies` and `chosen` fields carry
purpose, requested replacements, approved replacements and a chosen design.
`applies` records `path`, `repo_path`, `copy`, `sha256`, `cycle_id`;
`repository_paths` records `prefix`, `checkout_top`, `primary_top`; `chosen`
records `path`, `sha256`, `match`, `artifact_id` and, when bound to a cycle,
`cycle_id`, `rel`, `completed_sha256`; its optional `at` and `unit` preserve the
choice time and whether the selected result was a file or folder. `deliverables apply-check` reads and
checks the sealed copy without writing project files. A replacement is linked
only when the commit blob's original bytes hash to the sealed copy's sha256;
filters are not run, and differing bytes wait as `applied-bytes-differ`.

### Root `README.md` / `index.html` — the read entrance

Ten files directly under the artifact root, written by `utilities/artifact_entrance.py`:
`README.md` and `index.html` (the entrance), `all-deliverables.md` / `all-deliverables.html`
(results), `all-campaigns.md` / `all-campaigns.html`
(every campaign), `all-spec.md` / `all-spec.html` (every spec topic, plus the contents line below) and
`recent-route-reports.md` / `recent-route-reports.html` (the recent route reports). They are a derived reading surface, not canonical records: admission,
census and residue never take them as input, and deleting them is safe — the next publish
recreates them. They are classified `C-RT` in `core/CORE.md` §3.

- **When.** Right after a seal (the first seal and a re-seal refresh alike), and whenever
  `hearting reports` or `hearting open` runs. No other write path touches them.
- **Content.** The entrance has up to five sections, top to bottom: **results**
  (up to five recent results and a link to `all-deliverables.*`), **spec** (the 3 most
  recently changed spec topics, each with the day it was last changed and its title, and
  one "N more" line, N being the topics not shown, absent when none is hidden, that opens
  `all-spec.*`), **campaigns** (the 3 most recent campaigns with date, title and the
  campaign's one-line summary from `meta.json`, then one "All N campaigns" line, N being
  every campaign, that opens `all-campaigns.*`), **backlog** (one line that opens the
  root's `backlog.md`, see the next section; its meta gives named topics, open items, the count of each kind, the
  count in Discuss and the file's `갱신` date (`0 topics · 6 items · FIX 2 · TASK 1 · NOTE 1 · TBD 2 · Discuss 1`,
  `TBD n` only where some job has no kind; a document with no kind written on any line says `FIX ? · TASK ? · NOTE ?` and its `TBD`; a document with a
  topic says its topic count and its job count first instead of the total, `3 topics · 5 items` (`주제 3 · 할 일 5`), and an ungrouped document with five jobs says `0 topics · 5 items`); there is no section when that regular file is absent or a link, and
  `Counts unavailable` instead of the counts when it cannot be read or is over 1 MiB) and **records** (a link to the recent
  route reports page and a link to the ID index `campaigns/INDEX.md`), plus the root
  totals. The line counts are the constants `ENTRANCE_SPEC_LINES` and
  `ENTRANCE_CAMPAIGN_LINES` (not settings). Under the spec, campaigns and backlog titles one
  explanatory line says what the section is (the spec line carries the topic count), and
  the "recent route reports" line carries one line saying the page is not usually opened;
  none of these lines is numbered. `all-spec.*` lists every spec topic in the entrance's
  form and order (date, linked title) with a link back to the entrance, or "No documents
  yet." when there is none. A spec topic is a component's `prd.md`, or the top `prd.md`
  of a reference that has no component folder (titled by its first heading, else the
  reference's title). The top `prd.md` of a reference with components is a table of
  contents, not a topic: it is not counted in "N topics" or "N more" and only
  `all-spec.*` shows it, as one line above the topics (its first heading, else
  "Contents"; the day follows the topic rule). The recent
  route reports page lists the 20 most recent user-facing documents as a bulleted list
  (date, title, one-line summary, "+N more"; no numbers, which belong to the entrance's
  lines), with a link back to the entrance. Every link is a
  relative path; there is no absolute path, host name, user name, script or external
  resource in any file.
  Results show their place, version, producing work and links to its records and
  materials. Pages link only inside the artifact root; an outside result instead
  gives `hearting open <id>`, which prints its checked path without launching an
  external program. Candidates, pending choices and incomplete coverage remain visible.
- **Reading rule.** A document row marked `audience: "user"` is user-facing; a row without
  that key (an older sealed cycle) follows the same name rule described above. The
  representative document per cycle is ranked by name only (`현황.md`/`STATUS.md`, then
  `final_report.*`, `report.*`, `summary.md`, `audit-report.md`, `prd.md`), never by a
  manifest `primary`. Manifests are read newest first, up to 300 or 16 MiB each; there is
  no full scan and no cache.
- **Row sources.** Rows come from sealed cycles today; a source of rows that are not cycle
  folders plugs in through `artifact_entrance.ROW_SOURCES`, and its rows join the same
  list. The spec topic rows (`canonical-topic`) go to the spec section (a reference's
  contents `prd.md` only to `all-spec.*`); every other row goes to the recent route
  reports page.
- **Commands.** `hearting reports` prints the entrance's numbered lines in the terminal
  (campaign summaries included; the derived chapters are named by their `.md` file) and
  `hearting open <number|words>` opens that line (a spec topic, a campaign folder, a page)
  or, with no argument, the browser entrance. A lone number that is not an entrance line
  prints one line on stderr and exits 1; it is never searched as a word. Words search the route reports and the spec
  topics; when several match, the list is printed without numbers and the words are to be
  narrowed. Both names are reserved by the one launcher (`tools/install/harness.sh`) in
  every runtime and are not installer subcommands.
- **Write order.** The chapters the entrance points at are written first and `README.md`
  and `index.html` last, so an interrupted publish never leaves an entrance pointing at a
  chapter that was not written.
- **Ownership.** Each file starts with `<!-- hearting:artifact-entrance v1 -->` (an HTML
  file keeps `<!DOCTYPE html>` above it). A same-named file without that marker, or a
  symbolic link at that name, is never overwritten, followed, or moved — it stays its
  owner's; this holds for all ten files. Rewriting is byte-deterministic: identical root
  content and declared language produce identical bytes.
- **First record.** When a root first shows a user-facing document, one call with a
  cycle id writes `.runtime/artifact-entrance.json`
  (`{"schema": 1, "first_cycle_id", "first_cycle_path"}`) once; it is never rewritten. A
  completion summary whose primary report lies in that cycle adds one "Artifact list:
  `<root>/README.md`" line above its artifact line. Only the first user-facing cycle
  qualifies, so a root whose entrance was made by hand from the CLI stays quiet.

### `backlog.md` — what was put off

- **Place.** One file at the artifact root: `<artifact root>/backlog.md`, for the whole repo; the jobs
  that are done leave it for one closed record beside it, `<artifact root>/backlog-closed.md` (see
  **Done** below).
- **Form.** A title line, then `갱신 YYYY-MM-DD HH:MM`, then one `## <campaign folder name>`
  heading per campaign, with `## Unassigned` for work with no campaign. Under a campaign, one or more
  `### <topic>` headings (the result the person wants; see **Topic heading** below), and under a topic
  the jobs. A job is one top-level `- ` bullet (a title line of at most 60 columns) with optional
  indented `date:`, `source:`, `note:`, `kind:`, `area:`, `state:` and `priority:` lines (when it came
  up, where from, what the person said then, what kind of work it is, where in the repo it mainly lands,
  how far it is, and the order the person gave it).
  The title line carries no tag, status or owner mark; the kind, area, state and priority are those
  optional lines alone.

  ```text
  ## 2026-11-02_v4-open
  ### 질문에 한 번 답하면 어디에 전달됐는지 안다
  - Resuming a route loses its stage
    date: 2026-11-26
    kind: fix
    area: Routing
    state: discuss
    source: the person, while resuming
    note: what was seen, and what the person said then
  - The answered question says where it went
    date: 2026-11-27
    kind: task
    area: Questions
  ```
- **Topic heading.** A `###` line names the result the person wants to be able to do or see when the
  work under it is done (`질문에 한 번 답하면 어디에 전달됐는지 안다`), not a part of the repo, a step of a
  plan, or a batch of work: a campaign's own plan is not a topic. The part of the repo belongs to
  `area:`, and one topic may span several areas. The name is read with its ends cut and its runs of
  blanks folded to one; the first spelling written is the name shown. A job written under a campaign
  with no `###` heading above it stands in `No topic`; a campaign may keep that form and gain topics
  later. Jobs without a topic stay accessible on the board and in the document.
- **Backlog count.** In conversation, reports and UI summaries, the backlog count means the number of distinct named topics with open work. Adding or closing one job within a still-open topic keeps that count. A new topic increases it, and closing its last job decreases it. Report a job count separately as items (할 일), and the installed jobs not seen working yet as a third number beside them, in neither. A readable file with only ungrouped jobs has zero named topics.
- **Topic identity.** A topic is its campaign heading and its folded name together: the same name under
  the same campaign is one topic however many times it is written, and the same name under another
  campaign is another topic (the board joins the campaign's name where it shows two of them together).
  Topics are never merged for looking alike, by a reader or by a writer: only a person moves jobs from
  one topic to another, and the moved jobs' `note:` lines then name the old topic.
- **`kind:` line.** An indented line under a job, `kind: <value>`; the value is `fix` (the flow or
  result in use keeps a problem, however it is to be solved), `task` (something to do: an
  improvement, a new piece, a test, a clean-up, a look into something; an observation that now has
  something to check is a task) or `note` (worth knowing, with no follow-up). The earlier value
  `improve` is read as `task`. Case and the blanks around the value are not read. A job with no
  `kind:` line, a value that is none of these, or two different kinds is unsorted (shown `TBD`):
  nothing is refused, warned or gated, and a document with no `kind:` line at all opens as before,
  every job unsorted. A `kind:` line counts only under a job (not under a heading or other text,
  not inside a code fence).
- **`area:` line.** One area per job, the part of the repo the work mainly lands in (where it
  spans several, the one to look at first). Case and runs of blanks are folded, so `routing` and
  `Routing` are one group; the first spelling the document writes is the group's name. A job with
  no `area:` line, an empty one or two different areas stands in `No area`. A repo keeps to a
  handful of names (six to ten); a new name is simply a new group.
- **`state:` line.** `discuss` (the direction is to be settled together; there is no concrete
  question to put yet), `ready` (the next step is written down; starting it follows the normal
  flow) or `waiting` (it waits on something that can be named: an earlier job, an environment, a
  time). No line, another value or two different values is no state (shown `—`). Once a concrete
  choice or confirmation needs the person's answer, it is not put here:
  register it as a question, which stands on the question screens (the status document does not
  list it).

  The decision seat is the question screens alone. When a job needs the person's answer, the
  session that finds it runs `hearting run questions ask '…' --choice … --recommend N` (naming
  the recommended choice), adds one note line to the job naming the question
  (`question: S4:<id>`, by `hearting run backlog note`), and leaves the job at `state: waiting`.
  When the answer comes back to that session, that session moves the job — `state: ready` when
  the answer lets the work start, or closes it — and notes the chosen answer and the question id
  on the job. `discuss` is only for a direction still being settled between sessions; it never
  holds a decision waiting on the person. No new state, field or check carries this.
- **`date:` line.** `YYYY-MM-DD`, the day the job came up; a date that does not exist or two
  different dates is no date (shown `—`).
- **What the person said is done when it is seen working where they met it** (12-23, artifact-path-contract U11a), not
  when it is installed. It holds for a job whose first `source:` names the person, or that has a `correction:` line.
  - `close` never refuses: it keeps such a job in place under one `installed: YYYY-MM-DD <what was done>` line, shows the
    person's words and what to do once it is seen; `close … --seen '<what was seen, and where>'` closes it at once. After
    eight days the next write moves the ones not said again to `backlog-closed.md`.
  - Said again, that job opens again with what was done then as its note: by `note '<title prefix>' '<their words>'
    --correction`, or by `add` with its exact title. `add` shows up to three installed jobs a new one may be. New work
    that takes the job on (`link`) opens it the same way.
  - `correction: <words> · at <UTC time>` is the person's words alone (`--correction`, or an `add` whose `--source` names
    them); a session's own remark is a `note:`.
  - A job may carry `verify: <what counts as done>` and `route: <route id> · linked <UTC time>`, newest last (`add
    --verify --route`, or `link '<title prefix>' <route id> [--verify …]`). That the work ended confirms nothing.
- **`priority:` line.** A session may assign 1 to work the person requested, 2 to defects that stop
  work, and 3 to the rest, without lowering a priority the person set. Order is by positive whole
  number, 1 first (`priority: 1`), then by newest `date:` (no date
  last, then the document's order). The panel's BACKLOG part shows the first jobs in this order; a
  job without one follows the ranked ones, the newest first (the board neither sorts by nor changes
  the number). The value read is 1 to
  999999; another value (`0`, a sign, a fraction, a word, seven digits or more) or two different
  numbers is no priority.
  A wrong value in any of these lines leaves only that cell undecided; the document still opens.
- **Counting rule.** Lines are read by their shape, not by what Markdown makes of them (lines end
  as Python's `str.splitlines` ends them). A job is a line whose first two characters are `- `,
  below the first heading line and outside a code fence.
  - A heading line is `##` followed by a space, a tab or the end of the line, after at most three
    spaces: ` ## C` is a heading, four spaces make it no heading, and `###` is none.
  - A topic line is `###` followed by a space, a tab or the end of the line, after at most three
    spaces: ` ### T` is a topic, four spaces and `####` are none, and a `###` before the first `##`
    heading is no topic. An empty `###` names `No topic`.
  - A job's topic is the nearest topic line above it in its campaign; a job with none above it in its
    campaign (or in a campaign with no topic) is `No topic`. A topic line closes no job: only a `##`
    heading, a fence or another line at the left edge does.
  - The number of topics is the number of topics holding at least one job: an empty `###` (one with no
    `- ` under it) is not counted, and neither is `No topic`.
  - A `- ` line before the first heading is not a job. Neither is any line that does not start
    with `- ` at its left edge: `*`, `+` and numbered items, `-` with no space after it,
    indented lines, sub-bullets, `> - `.
  - Markdown's meaning is not read: `- - -`, and a `- ` line inside an HTML comment, each count
    as a job.
  - A fence line is at most three spaces, then three or more of one character, `` ` `` or `~`;
    the rest of an opening line is not read. A fence closes only with a line of the same
    character, at least as long, followed by nothing but whitespace; an unclosed fence runs to
    the end of the file. Fence lines and everything between them are not counted and are no
    heading.
- **`갱신` line.** Read only before the first heading line and outside a code fence, in the shape
  `갱신 YYYY-MM-DD HH:MM` (ASCII digits) with a date and time that exist; surrounding
  whitespace is ignored. The first line of that shape and a real time is the date; any other
  line, or `갱신 2026-13-45 99:99`, is no date.
- **What is a job.** Work someone still has to do: a defect seen in use or reproduced on main, or
  the person's request. A review's or root-cause report's remarks that block nothing (a verdict's
  🟡, "later", side findings) stay in that verdict or report, where the next look at the same code
  reads them; one becomes a job only once it is seen in use or the person asks for it (11-28, the
  person, with the backlog at 158 lines: "42줄 내리고, 앞으로는 판정 기록에만").
- **Who and when.** The session that puts a job off adds one line, at that moment, under its campaign
  (and refreshes `갱신`), with its `date:` line and its `kind:` line then, and an `area:` and a
  `state:` line where they are known (each left out when it is not known). A person writes it by hand.
  A new request first looks for the topic of the same result, then:
  - another case of a job already written → one indented line under that job
    (`noteN: [MM-DD] … — source …`, the file's own habit), the job's other lines unchanged;
  - a job finished apart from it → a sibling `- ` under the same topic;
  - another result → a new `###` topic under the campaign;
  - not sure which → a new topic (names are never merged for looking alike, and a wrong pairing is
    worse than a second topic).
- **Done.** A finished job is not deleted. Take the job's block — its `- ` line and every indented line
  under it, up to the next line at the left edge (never a text replacement) — and append it at the end
  of `<artifact root>/backlog-closed.md`, under a `## <campaign>` and `### <the same topic>` heading
  when the last thing written there is not already those headings; and add one indented line under the
  job, `closed: YYYY-MM-DD <the decision and its evidence: the PR, the board, the person's answer>`.
  The job's siblings stay under the topic in the
  open file; when the last job of a topic leaves, its `###` heading leaves too. A new closing always
  appends to `backlog-closed.md` only: the older
  `backlog-closed-*.md` files (such as `backlog-closed-1127.md`) and their `판정:` lines are read-only
  history, and nothing is appended to or rewritten in them.
- **Recurrence.** A request that is the same result again: find its topic by name in the open file
  first, then in `backlog-closed.md` and the older `backlog-closed-*.md` files (a text search is enough;
  no ID is needed). A closed topic is opened again with the same words as a `###` heading, and the new
  job's `note:` names the history it continues:
  `이력: backlog-closed.md "### <topic>"`.
- **`backlog-closed.md`.** The closed record beside the open file: same place, same form (`##` campaign,
  `###` topic, the job's block as it was, then `closed:`), append only — never inserted in the middle,
  never rewritten. It is read as one history together with the older `backlog-closed-*.md` files, which
  are never written; only the open `backlog.md` decides what is still open.
- **Readers.** The panel's BACKLOG part, its board and the entrance only read it. It is written by
  `hearting run backlog add` (one job in this form, `utilities/backlog.py`) or by hand, which needs only this rule.
- **Commands.** Beside `add`, the same tool edits one job block at a time, by exact title prefix
  (exactly one match or nothing is written): `hearting run backlog close '<title prefix>' [--text '<decision and evidence>'] [--seen '<what was seen>']`
  (the block moves to `backlog-closed.md` with its `closed:` line, or stays as `installed:`, above), `hearting run backlog state '<title prefix>' <state> [--note '<text>']`,
  `hearting run backlog note '<title prefix>' '<text>'` (the next `noteN:` line), and `link` (above). All share `add`'s lock,
  `.backlog.md.bak` copy and whole-file swap, and no byte outside the edited block (and the `갱신` stamp) changes.
  All three read the jobs, their lines and their topics by this one rule (`utilities/backlog_items.py`)
  and count each kind (`FIX`, `TASK`, `NOTE`, `TBD`) and state the same. With a topic in the document
  the board opens grouped by topic (`o`; `k`, `a`, `d` the other groupings), an opened job's lines carry
  its `topic`, and the board's head and the entrance say both numbers (`39 topics · 99 items`,
  `주제 39 · 할 일 99`); without one they say `0 topics · 99 items`. The entrance reads it by
  name, never through a link, at most 1 MiB, the panel's own limit. Reading it needs no command, setting
  or step.

### Optional local artifact viewer

`hearting view` serves the existing entrance and artifact files read-only on
`127.0.0.1:8765` by default in the foreground; Ctrl-C stops it. If that port
is occupied, `hearting view --port 8766` selects another port, or `--port 0`
asks the OS for a free one. Use the URL printed by the viewer; custom ports
are not discovered by `hearting open`. It uses only the Python
standard library and never generates or updates the entrance. Directory browsing
is available when the entrance is absent. HTTP access excludes `_internal`,
`.runtime` and `_scratch` at every depth and rejects symbolic links and special
files. Host and path validation and descriptor-relative no-follow reads protect
the boundary. These HTTP exclusions do not change artifact classification.

While a viewer for the same root is running, `hearting open` additionally shows
its local URL. The original path remains available and all entrance operations
continue without the optional viewer. Entrance files retain relative links. HTML
is served unchanged in a sandbox; absolute filesystem links inside existing HTML
are not rewritten. Markdown is rendered at its original URL with a raw view.
In rendered Markdown, an absolute link outside the root that runs through
`<repository>/.agent_reports/` (or `.claude_reports/`) of a repository folder with
the current one's name opens the same file below the current root when it is
there — a moved or copied project; anything else stays blocked, and the document's
bytes are not touched. New documents write their links relative to themselves.

### Handing a page to the person

`hearting show <page|file|folder> [--name <english-name>]` hands a page or file
to the person the same way from every runtime. It checks the bundle, registers
it with the person's preview server, fetches the served files, copies the bundle
to the laptop when configured, and prints two blocks. The first is headed as not
for the person:

- `file:///.../<laptop dir>/<name>/<page>`, once the laptop copy arrived, or one
  line saying there is no link to open on the laptop and why (with Cairn set up,
  its registration line instead, or after these when its setting keeps the
  laptop copy);
- `file:///.../<laptop dir>/index.html`, the laptop's one-page list of hand-overs;
- the server's self-check, the last browser request, the laptop arrival, and
  one state: request from the person confirmed, arrival on the laptop
  confirmed, or handed over and not yet confirmed.

The last block, printed once every answer is here, is all the person is given
(`--json`: `for_person`). A page Cairn has received is one line: its title and
version as Cairn shows them, and nothing about where its files are. One just
received says where Cairn's 산출물 screen puts it: 지금 볼 것 when the person
was asked something or given a reason and it was handed today or yesterday, else
건넨 것. One received before, and `--status`, name no section. Changes this call
could not make and a note that the line is from an earlier hand-over stay with
it. A page Cairn does not have is the reason and then the link or no-link line;
without a Cairn setting it is that line alone.

When Hearting runs on the person's own computer (macOS or Windows) there is no
laptop to copy to: the preview server's `http://localhost:<port>/...` address is
printed as the link, by `show` and `--status`, and `hearting view` and
`hearting open` print their viewer address the same way. With Cairn set up the
lines are the same on every platform.

`hearting show --status [<id | name | path>]` prints the same later, and on a
server alone prints the preview server's `http://localhost:<port>/<name>-<code>/<page>`: that
address opens on the server's own screen only, not on the person's laptop, and
is never handed to the person as a link (`--json` keeps it in `url`). A browser
request appears there once the person opens the page. These lines are output
only: nothing waits for them and nothing refuses work because of them. With
Cairn set up, `--status` also says whether each page Cairn received has reached
the laptop (**Reaching the laptop**, below).

**One server per user, one port.** A session opens no port of its own. It
registers the folder, and the command that finds the server down starts it
again while it holds the user's state lock, so sessions handing pages at the
same time share one server and one port. The port is recorded once in
`~/.config/hearting/show.json` (`"port"`): the first run takes the first free
number from 5501 (5500 stays with servers people start by hand). When another
account or program holds the recorded number, the next free one is recorded
and kept from then on. The server listens on `127.0.0.1` only, accepts a
`Host` of `localhost` or `127.0.0.1` with any port (a forwarder may choose
another local port), lists no folder, and serves a folder only under an
address carrying an unguessable code; hidden names and symbolic links are not
served. Pages are served as they are, without the viewer's sandbox, so
`fetch()` and module scripts work; `Referrer-Policy: no-referrer` keeps the
address away from outside resources. Requests are logged with their
User-Agent in `~/.local/state/hearting/show/access.log`; the command's own
checks and headless browsers are logged apart and never count as the
person's. The server drops the dispatch and verification cleanup tags of the
session that started it, so it outlives that session or worker.

**Checks before handing over.** A reference the page needs (image, video,
style sheet, script, frame) that points outside the folder, uses an absolute
path, is missing, or differs from the file's name only in Unicode form, two
names that become one on the laptop (case or Unicode form), and a file name
that is not UTF-8 text stop the hand-over with the list to fix. Links to other
pages, icons, manifests, preload or prefetch hints and guessed module imports
are only reported. A folder hands over its visible regular files. Its entry
is `index.html` or the only HTML page at the top level. In a folder with no
HTML pages, the first relative file path in lexicographic order opens first,
and every file (at most ten) is named to the person: with its own link, or in
the one line of a page Cairn has received.
A single file carries itself and any references it reaches, including linked
pages. Hand over the folder when a page loads files by script (`fetch()`).
Files are served in place, so an edit shows on reload. Handing the same folder
or file again keeps its address.

**Laptop copy.** With `"laptop": {"ssh_host": ..., "ssh_port": ..., "ssh_user":
..., "dir": "~/<folder>"}` in the same file, the folder is delivered over ssh
as a **version**. Three IDs stay apart: the artifact ID (the producer cycle
manifest's `artifact_id` when it lists the page, otherwise one derived from the
artifact-root or source path; fixed the first time the page is handed over and
kept by every later hand-over of the same entry path, as a file or as its folder,
a producer ID listed later riding beside it as `producer_artifact_id` in new
versions' lists), the version ID (the first 16 lowercase hex
digits of the bundle hash: sha256 over one `<sha256>\t<bytes>\t<path>` line
per sent file, sorted by path), and one attempt ID per transfer; sending the
same version again keeps the first two. Each transfer receives into a hidden
folder of its own, `<dir>/.hearting-delivery/<id>/incoming/<version>.<attempt>/`;
only when every file's sha256 matches and nothing extra is there does that
folder become `v/<version>/` in one rename, a fixed path whose files are never
written again, and the `<dir>/<name>` alias move to it in one rename. The printed laptop link and every
recorded open link name that fixed path, so a version keeps opening its own
content after newer ones arrive. Nothing is decided on the laptop until the
control part of the transfer arrived whole (its last member is there and the
file list hashes to the bundle hash), and the state file is replaced only when
written whole; an unreadable one is kept beside it. A failed or cut-off copy
changes nothing that opens, and a version is published only when the end of
the transfer arrived too. A copy cut off earlier continues next time with only
the files whose sha256 does not match yet: the next send copies the ones that
match from the cut copy into its own folder (never moving or linking them) and
receives the rest, so a copy cut after its last file is published without
sending a file. A
version the laptop already holds is not sent again: it is checked where it is,
and files changed there since are recorded, never written over. A version
opens only while every file its list names is on the laptop (changed content
opens as an edited copy): `openable` is read for every version, and `verified`
and the alias follow, of the whole versions, the one handed over last among
those that arrived, else the newest, or nothing. The order of hand-overs is the
sender's own: each hand-over of a page gets a value strictly above the one
before it, whatever the clocks say. **Sends may overlap and none waits**: no two write the
same place. A send writes only into its own folder and records; a version is
published by one rename of a folder checked whole, and when another send
published it first (ours lands inside it) only ours is taken out and theirs is
checked; that copy is never counted as a file of the version. `delivery.json`,
the alias and the list are not edited but worked out again from what is on
the disk (the version folders, their lists, the records of each hand-over) and
replaced whole, then read again and rewritten if the disk changed meanwhile
(at most three times), so whichever send writes last the same disk gives the
same state, and a version handed over earlier that ends later never takes back
what opens. Every file there that sends share changes only by one rename of a
copy written in full; a send that could not write the state, the alias or its
own record did not arrive (what it published stays, and the next send finds
it there). Nothing looks at processes on the laptop: whenever a send ends,
arrived or not, it clears, by age only and never failing for it, the folders
left by sends that are gone (a day old, or ten minutes once their version is
published, and nothing in them changed in the last ten minutes) and a send's
own copy left inside a version (named `<version>.<attempt>` and holding that
attempt's own mark; a person's copy there is never cleared and reads as a
change there), never the one it copied from nor a folder others share; a send
whose folder was cleared while it ran fails or finds the version published;
it never publishes wrongly or loses a file there. On this computer, what a
send handed over earlier ends with never replaces the record of one handed
over later (handing a page over again starts its record afresh), except an
arrival of the very version that later hand-over wants. What opens
there (`laptop_current`) is as new as what the laptop had seen when it
answered, the latest hand-over among the checked records there: an answer
given before another send published never replaces a later one, whichever
is recorded last, and one that saw every publish may go back to an earlier
version, or to none, when a version broke there. The stream is unpacked only inside the send's
own folder, never in the laptop folder itself; the command's size does not grow with the versions
kept. A file whose name holds a backslash cannot be opened here and is left
out, named in the output; an entry page named so is not sent, and the output
says why. When the laptop cannot say in time whether the version is there,
nothing is sent. No version folder is removed. The same IDs with other content are kept as a conflict and nothing is
rewritten. A folder of the earlier format (a plain `<dir>/<name>/` with this
hand-over's mark) still opens until a checked version replaces it, and is then
kept as a version of its own. `<dir>/cairn` belongs to Cairn and is never
written. `delivery.json` beside the versions records, for other programs on the
laptop, the attempted version (attempt ID, state, missing, mismatched and extra
paths, reasons), the verified version that opens, every kept version with its
open path, and the last attempt and last success apart, so a failure never
hides the last success; `manifests/<version>.json` lists the entry page and each
sent file's path, size and sha256 with the bundle hash, plus the original's
root, path and hash, a display name and the campaign and cycle when known. Files
only: nothing is opened on the laptop. A name that the command did not create
is left alone and `<name>-<id>` is used; `"dir": "~"` is the
laptop's home folder. When the laptop cannot be reached the output says the
page has not arrived; folders over 1 GB are not copied. Handing a page over
again clears the earlier arrival: until this hand-over's copy is checked,
`--status` says it has not arrived, also when that copy was cut off, and names
the last checked copy that still opens; when the laptop said none is whole,
`laptop_current` is null and the list links nothing for that page. Within the
same ssh calls each copy reads the laptop folder (names, times, file counts,
sizes, hand-over marks) and rewrites `<dir>/index.html` by rename once the
check has decided: hand-overs by
project, newest first, with the page title, the work (campaign and item from
the source path and `meta.json`), arrival and a link only to a checked copy;
older than
seven days folded, folders from outside Hearting listed
only, and no auto-reload. A page made in a temporary folder (`/tmp`,
`/var/tmp`, `/dev/shm`) is a hand-over like any other: its path names no
project, so it is listed under the project of the folder `hearting show` was
called from (the main one for a linked worktree; the one known before when
called from none), kept in its record as `caller`. When another hand-over
rewrote the list meanwhile, it is read and made again, so neither page's row is lost. An `index.html` it
did not write is left alone, and a
list that cannot be written is one output line, never a failed hand-over.
Outside folders are counted for at most five seconds after their names are
read, so a large one (or `"dir": "~"`, which lists the whole home folder) never
holds the copy; one not counted in time shows that instead of a size. A folder
with a hand-over mark the record lacks is listed apart and not counted.

**Registering on Cairn.** With `~/.config/hearting/cairn-register.json`
(under `$XDG_CONFIG_HOME/hearting/` when that is absolute, as for `show.json`:
`{"schema_version": 1, "cli_path": "<Cairn's .mjs, an existing file>",
"server_root": "<its server folder>"}`, and `"synthetic": true` only in
isolated tests; `server_root` must be a folder on the server's local disk, since
Cairn refuses one on a network mount), each hand-over registers its version on
the Cairn server of the same host with one command, `node <cli_path> register --root <server_root>
--request <file>` (contract `cairn.instant-registration/v1`; the command gets
only PATH, HOME, LANG, LC_*, TZ, TMPDIR and, when the caller has it,
CAIRN_WORK_HOME_ALLOW_SYNTHETIC), and makes no laptop copy over ssh: Cairn
alone brings files to the laptop, so no laptop line or link is printed.
The same way has a second form, `{"schema_version": 1, "cairn_command":
"<absolute path of the `cairn` command>", "server_root": "<from `cairn
contracts`>"}`: the call is `<cairn_command> register --request <file>`, and
everything kept by `server_root` carries over, so what an earlier `cli_path`
setting of the same folder received stays received. This form may hold
`blocked_folders`, unused: nothing leaves this host, and they stay for the way
that sends elsewhere.
**Connecting** is `hearting connect cairn` (`hearting disconnect cairn` undoes
it). It takes this computer's `cairn` command; without one it asks the
registered servers over ssh and takes the one whose own setting names a Cairn
(`--server <name>` picks among several) as `cairn_server`. It asks `cairn
contracts` (`cairn.contracts/v1`: `state`, `server_root`, `accepts`), runs
`cairn on` when the state is `off`, writes the setting, and then says
"connected" only when two looks succeed: a trial page (`"synthetic": true`, its
own project and work, the server's name and the time in it, so no two are the
same) is registered as `stored`, and `cairn listed` (`cairn.listed/v1`) answers
`listed` for it. Cairn takes the trial away by itself. `contracts` and `listed`
are the `cairn` command's alone, so a `cli_path` setting is asked through that
command when the computer has one. A shared inbox takes no trial: such a setting
is said to be set up and not checkable, and left as it is. Short of both, the
setting stays and the line says it is set up and what is not known. Exit 2 is
called an older Cairn only when `contracts`, asked again, shows it; hand-overs
never ask `contracts`. A setting already there is checked as it is and never
written over: one naming another Cairn is shown and left, and one that cannot be
read is to be fixed where it is. A `cairn_server` setting is asked `contracts`
first, and no trial goes while that Cairn is off or cannot be asked. When the
setting is no longer the one tried, "connected" is not said. `disconnect` moves
it to `cairn-register.json.off` in one step (an earlier one is kept beside it),
turns nothing off, and leaves records and waiting copies; connecting again
brings back the person's own values (`laptop_copy`, `blocked_folders`, unknown
keys). A `.off` that cannot be read is never taken as empty: nothing is written
and it is named. Without a `.off`, a computer that copies hand-overs to a laptop
gets `"laptop_copy": "keep"`, so the copy goes on. `hearting connect` shows one
Cairn line, on or off, set up, and the last check, only where the command or a
setting is, and how to connect where the command is without a setting; it sends
nothing.
**What goes** is the whole file bundle for a folder with no HTML pages. A
single file carries what its references reach. An HTML folder includes what
its entry page reaches and what its reached scripts name, including their
references, within the selection and resource limits. The output counts the
other files in an HTML folder and names those copied to the laptop in one
line and in `bundle.cairn.skipped_files` in JSON. A file a hint names (an icon, a
`preload` or `modulepreload`) goes when it is there; one that is not there is
not sent and nothing stands in for it. The version ID is that set's bundle hash. The request carries it with
the page's artifact ID, the one fixed at its first hand-over (`page_artifact`,
the same ID the laptop copy uses), and, on a new request only, the producer's
ID once it is known (`artifact.producer_artifact_id`; a request already made
keeps its words); a label (`v1`, `v2`, ... in the order this host first
saw the artifact's versions) and the time it first saw the version (in
milliseconds, strictly rising with the label: Cairn takes the latest as the
current version, so an older waiting version sent later never replaces it); the
project (the artifact root's repository ID and the project name); a
provisional work, marked so in its title, since Hearting names no work of its
own (the campaign, with an ID from the project and the campaign, or the
project's one unsorted work); the page title (an HTML page's `<title>`; a
Markdown file's `title` in its leading metadata block, else its first `# `
heading outside code blocks; else the bundle's name); `--kind` (a document by
default; a page or Markdown file that goes as `document` or `other` gets one line
telling the agent which kinds there are); and what the person is asked, `--ask review|select|approve` (a new
result by default) with `--reason` (a default line per kind otherwise;
`attention.stated` says whether the line sent is the given one, and a page with
neither gets one line telling the agent that Cairn folds it away);
`synthetic` is always a boolean. The attention ID follows (project, work,
artifact, kind) and stays across versions; the registration ID follows
(artifact, version, attention). No absolute path, `show.json` or access log
goes in. A page whose path names no artifact root (a temporary folder, a raw-data
folder, any folder outside one) goes under the project it was called from (above)
when that project's artifact root has an identity: its repository ID, also in
`origin`, and its name. Otherwise the project is named and identified as before
(by the page's path; a temporary folder by the calling project's name). A record
made without a repository ID keeps the folder it was looked for in, by real path
and inode: the artifact root the page is under, else the calling project. Once
that folder has an ID, the next hand-over that carries it tells Cairn the same
ID for the registration (`origin`, contract `cairn.registration-origin/v1`, once
each and within ten seconds in all, after the output). Another folder in its
place, or a record from before the folder was kept, is left alone, and an inbox
is told nothing. Through
an inbox with `blocked_folders`, a page made in a temporary folder goes only when
this very call was made in a known project outside every blocked folder (and
outside the temporary folders); otherwise it stays here and the line says why.
**Beside these, and in no ID**, a new request carries what
Hearting knows and leaves out the rest: `revision.summary`, what was done, on
one line of at most 4,000 characters (`--summary "<line>"`, never required;
else the page's own `<meta name="description">`; else, for a page below a
cycle, the cycle's title); `origin`, the original's `repository_id`, `root_id`,
`campaign_id` (or `campaign_key` when it has none), below a cycle `cycle_id`,
and the laptop list chip's `campaign_short` (else the shortened campaign key)
and `item`, each on one line of at most 200 characters; and `handed`: `at`, when
the page was handed over, `not_sent_files`, how many files of the handed folder
stay here (left out when none), and, on a host that registers itself and copies
to the laptop,
`laptop`: `state` (`arrived`, or `missing` whatever the cause), when that was
seen (`at`) and the `version_id` of what was sent there. `handed.laptop.version_id`
covers the whole handed folder and `revision.id` only the files the page
reaches, so the two may differ for an unchanged source: compare a hash only
with one of the same set, and never read "changed" from these two. A
request keeps its first words, so a copy that arrives later is not in it.
**One record per registration** is the only truth about it:
`~/.local/state/hearting/show/cairn/records/<artifact key>/<server root
key>/<registration ID>.json`, written whole and moved into place, with the
request first made (word for word), its label, first-seen time, state and
sequence. One function writes every record: it holds the registration's lock
and reads the record first, never turns received into another state and
never replaces a readable record with one made again, so a state only moves
forward; refused stays until the page is handed over again. `bundles.json`
holds no Cairn state. A hand-over's line and `--json` come only from the record
of the version and request that hand-over worked out, never from another
version's or request's receipt; when it has no record or it cannot be read,
the line says why and either that the next `hearting show` tries again (only
when its waiting copy is there) or that handing the page over again registers
it (`deferred`). `--status` shows, with its label, the version the page's last
recorded hand-over names (`cairn/pages/<token>.json`, identity only; an
earlier hand-over ending late never replaces a later one's, by the page's
strictly rising `order`) and says so when the page's last hand-over is not
noted there (the line is then from the hand-over before it). That pointer is a side note, never a condition of registering:
one that cannot be read counts as none (overwritten by the next hand-over, and
`--status` shows no registration for the page meanwhile), and one that cannot be
written (or whose lock cannot be had) does not stop the registration.
When another command holds the registration, the line says so and points to
`--status` for the result, promising no retry. Before the first call the
request and a real copy of the sent files wait in `cairn/pending/<server root
key>/<registration ID>/` (0700, files 0600), checked against the record before
every call; only a copy whose contents really differ is not sent as that
version. Exit 0 with one stdout line of JSON saying `ok`, `stored` or
`duplicate`, the same registration ID and a positive sequence counts as
received; the copy goes, the record and its request stay. Exit 2 or 4 is kept
as refused with Cairn's `reason` code and, when Cairn gives one, its one-line
`detail` (filtered and cut, never rewritten): the line shows the detail, then
to fix it and hand the page over again, then the code (without a detail, the
code and then what to do), and `--json` keeps `reason` (Cairn's code),
`detail` (Cairn's words) and `note` (Hearting's guidance) apart; anything else
waits. The time limit holds even
when the command leaves a child holding its output. Registrations are apart
for each server root, and moving the server root leaves the earlier root's
records and waiting copies behind. A hand-over registers its own version first; then it,
`--status`, and the entrance refresh worker once its own work is done and its
ownership released, try what waits once more, least recently tried first,
within a time limit (no daemon, no polling; without a setting the worker's
turn is one file check). The same (artifact, version, attention) handed again
keeps its first request (once received, nothing is called), and the line and
`--json` (`not_taken`) name this call's reason, kind or title it does not
carry (a Markdown title is read from the version itself, so it is never named
here); another `--ask` is another request. What earlier registrations tried
again come to (received, refused, still waiting, not registered) is one group
after the pages' lines and before the lines for the person, headed "earlier
Cairn registrations", each line naming
its page as its block is headed (`name [id]`, or the title for one recorded
before) and its version; "this page" is said only in the page's own lines, and
`--json` (`cairn.retried`) gives each one's `page` and `label`. Records or
copies that could not be read now are counted on a line of their own after
it, never inside it. A record, copy,
folder or lock that cannot be had now (permissions, a full disk, an I/O error,
broken contents, a lock another command holds) is left as it is and the
registration waits or is deferred, in one line (`--json` names what was
blocked, below the state folder, or the error); a hand-over that could not do
its work says so even when an earlier attempt of the same version was refused
(only received stays received); a folder that cannot be listed is never taken as empty,
and a missing or broken record is rebuilt from its waiting copy's request
when one is there, never made anew. Nothing on the
Cairn side fails `hearting show` or `--status`: the page's lines and the rest of the
output always come. A received one's copy goes at once, refused copies after
seven days (only while no command holds the registration) and half-made ones
after one; records stay, and what still waits is never tidied. Received on
the server is not arrived on the laptop. Without the file nothing above
changes; a file that cannot be used is one setting-error line, nothing is
registered or guessed, no laptop copy is made and what waits is left as it is.
**Reaching the laptop**: received on the server is not arrived on the laptop.
`--status`, and no other command, asks the Cairn the setting goes to once for
all the shown pages it received: `cairn reached --request <file>` (contract
`cairn.reached/v1`, `{"schema": "cairn.reached/v1", "registration_ids":
[...]}`, at most 100, the newest pages first), waited for at most four seconds;
a `cli_path` setting is asked through this computer's `cairn` command, as above.
Each page it answers for gets one line directly under its received line, with
times on this computer's clock: arrived and when; not fetched yet, and the
laptop's Cairn app is on (it asked within ten minutes), or when it last asked,
or, where Cairn does not know that, only that the app has to be on; or that the
page is not sent down to the laptop. A
page waiting for an app that has not asked within ten minutes also says so at
the end of its line for the person. `unknown` adds no line. A version Cairn
received under another request is asked by that number too, since Cairn may
know it only by the first. `--json` adds `cairn.reached`: `status`, `at`,
`laptop_seen_at`. Nothing is asked with `"laptop_copy": "keep"` (the copy says
it) or through an inbox, and a Cairn that does not answer in time or does not
know the question (exit 2, or a receiving Hearting from before it) adds no line
and fails nothing.
**A question about a handed page**: `hearting run questions ask … --about <id or
name>` (repeat for several) says which hand-over the question is about, by the ID
`hearting show` prints (`[3b9d8c8e]`) or its name. The agent says it; nothing is
linked because a name or a time is alike. A page that is not found, a name
several pages have, or a page without a registration is one line and the question
is not asked; without a Cairn setting that can be used, or with an inbox, the
option is taken and nothing is sent. A hand-over with `--ask select` or `--ask
approve` that was registered prints that question command with its `--about`, as
one line for the agent; `--ask review` prints none, since it mostly ends in the
conversation. Cairn then hears how the question stands with `cairn told --request
<file>` (contract `cairn.told/v1`), one request for each registration and
question, each time the whole of it: `registration_id`, and `question` with `id`,
`state` (`asked`, `answered`, `withdrawn`), `asked_at`, `ended_at` once it ended,
and for an answered one `where` (`panel`, or `session` for the asking window) and
`answer`, what was chosen and the note beside it on one line of at most 200
characters. A `--secret` question sends no `answer`, nor does one without choices
that ended with the next words typed in its window: whether those answered it is
not known. An answer checks nothing off in Cairn; only the person does. A process
of its own sends it (`human_wait_state.flush_message_decisions` starts it, where
ended questions are handed to memory; no daemon, no polling), so no question
command, panel or hook waits for Cairn. It goes only when `cairn contracts` names
the contract (a `cli_path` setting is asked and told through this computer's
`cairn` command, as above) and once Cairn has received the page. What Cairn took
is noted on the question and not sent again; the rest is tried again no sooner
than five minutes later and for a week. A registration Cairn does not know is
told no more.
**Keeping the laptop copy beside it**: `"laptop_copy": "keep"` in the same file,
on a host with a Cairn server or with either way below, leaves the laptop copy
and its one-page list exactly as they are without the file, and each hand-over
is registered besides. The page is copied first and its link lines are printed
before Cairn is called, so a registration on this host's own Cairn carries what
came of the copy (`handed.laptop`; through the inbox, `handed` has no such
field); the registration's line follows, in `--status` too, where a page handed
over before the line was added reads as not sent at that time. A
laptop that cannot be reached does not stop the registration, and a refused,
slow or failed registration does not hold back the copy or its link. The
refresh worker tries waiting registrations only, never a laptop copy. The line
counts whenever the file reads as a JSON object, so a file that is unusable for
another reason still copies to the laptop beside its setting-error line; a file
that cannot be read as JSON does not tell, and any value but `"keep"` is itself
a setting error: then the setting-error line says that no laptop copy is made
either. On the person's own computer nothing is copied over ssh, so the line
changes nothing there. `harness config status` names a wrong value, and with
`--verbose` says whether the copy is kept. A Hearting release from before this
line ignores it and stops the copy, so update the host first.
**Pages handed over before the setting was there** are registered by
`hearting show --earlier [<id | name | path>]`, oldest first and one after
another, with the request of any hand-over and `handed.earlier: true`,
`handed.at` the time recorded then, and `handed.laptop` as recorded (no
`version_id` when none was kept). The source goes as it is now.
`handed.source_changed` says whether it changed since, by comparing the hash of
what the laptop was sent with the hash of that same set now; without a recorded
hash only another number of files or another size says so (`true`), and
otherwise the field is left out. Title, project and what was done are read now by
the rule of every hand-over; a project that rule does not give stays unknown. A
page whose source is gone, that is too large or lies under a blocked folder is
not sent, and its line says why. Each page is judged from its records as they
stand right before it goes: one another command is copying to the laptop at that
moment is left to that command, and one handed over and registered meanwhile
does not go again. A page recorded both as a file and as its folder is one
registration, of the later hand-over. Running it again goes on with what is
left: a page whose last hand-over is registered is not sent again whatever
became of its source, and a waiting one goes as its first request, word for
word. `--dry-run` says what each page would come to, with totals and each
project's, and sends and writes nothing; it also works where the setting is
missing, and says so. Without `--dry-run` such a host sends nothing and says why
in one line. The last block, for the person, names each page the run registered
by its title, says what came of the others it sent, and ends with the totals
(after `--dry-run`, only that it was one, and the totals). The laptop, its list and `bundles.json` are not touched. The exit
code is 1 while something that should go has not gone.
**On a host without a Cairn server** the same file names a shared folder
instead, Cairn's inbox: `{"schema_version": 1, "inbox_path": "<absolute
folder>", "host": "<this host's name, [a-z0-9-]{1,40}>", "blocked_folders":
["<absolute folder>", ...]}` (`blocked_folders` is empty when left out; both
ways in one file is a setting error). No path is built in: moving the inbox is
a new `inbox_path`, and what waits follows. Everything above holds except the
call: the waiting copy is placed as `incoming/<host>/<registration ID>/` with
an envelope (`hearting-inbox.json`: inbox, host, attempt, time, the sha256 of
the request and manifest), written whole in a dot folder beside it, synced and
renamed, and the command returns at once with the registration waiting. The
next `hearting show`, `--status` or refresh worker reads
`results/<host>/<registration ID>.json`, whose exit code and answer mean what
the command's do; one for another attempt or request is never used. A bundle
still there is never written over, and one gone without a usable answer is
placed again (not within two minutes of placing it, since a shared folder shows
files late). Nothing is placed when `inbox.json` is missing or of another
schema, or does not accept `plain`. Its `paused` is Cairn's reason why answers
are late, maybe for one bundle only: pages are placed all the same, and the
waiting line shows it until it is lifted. When
the real path of any file to send is under a blocked folder, or of any metadata
file the request has words or IDs from (a campaign's `meta.json`, a cycle's
`.cycle.json` and manifest, `root-identity.json`; for a page made in a
temporary folder, the folder it was called from), nothing is placed and the
line says so; a request that never left is made anew once those files are
elsewhere. A page's artifact ID never changes for this: with folders to block,
one the producer's manifest gave goes only when the file it was read from is
known, now or from an earlier registration's record, and is not under a blocked
folder; otherwise nothing is placed and the line says why. What was placed before its folder was blocked is
not taken back and not placed again: its answer is still read, and its line
says the folder was blocked afterwards. A copy or a hard link of a blocked file
is not recognised. `hearting show` prints the page's lines before it touches the
inbox (its lines for the person follow the inbox). One command waits ten seconds
in all for the shared folder, whatever it does there (`--json`, `--status`, the refresh worker and `harness config
status` too); then the registration waits, the line says the shared folder does
not answer, and the next command tries again. When the time runs out while a
bundle is being written and the folder answered within the last quarter of that
wait, the line says instead that it is being placed in the background, is
recorded when done and shows in `hearting show --status`. The calls run in a child process,
since one on a network folder that does not answer cannot be interrupted. A
placement cut off so goes on by itself when the folder answers again; until it
ends it keeps the registration's lock, so no command places the same one beside
it, and what is visible in the inbox is only ever a whole bundle. Both files are another program's: read up to a limit, no
link followed, absolute paths left out of what is shown. Only Cairn clears the
inbox; Hearting removes only a dot folder it could not finish. Since several
hosts share one Cairn, through an inbox and over ssh (below) only, the host's name is part of the
registration ID, of the version label in the request (`v2 · <host>`; the
record and the output keep `v2`), and of an artifact ID made from a path alone
(a page outside every artifact root, or below one without an identity); a page
below a root with an identity, or listed by the producer, is one artifact on
every host.
**On a host with neither a Cairn server nor its shared folder** the file names
another registered server that has one: `{"schema_version": 1, "cairn_server":
"<its name in compute-hosts.yaml>"}`, with `blocked_folders`, `laptop_copy` and
`synthetic` as above (any key of the other two ways beside it is a setting
error). Everything above holds except the call: the waiting copy (request,
manifest, `reading/`) goes as one tar on the standard input of one ssh call,
with the ssh options and the failure names of messages between servers
(`peer_servers.py`), and no file name or content on a command line. The
receiving Hearting (`cairn_register __arrive`, hidden) takes it only when its own
setting names a Cairn on that very host, so nothing is ever sent on to a third
server. It unpacks into a folder of its own, refuses a link, an absolute path,
`..`, a file the manifest does not name or names with other bytes, a missing
one, and more than a bundle may hold, runs the same `register` command as a
hand-over there, answers with that command's exit code and line, and removes the
folder however it ends (what a killed one left goes after a day, like any
half-made copy). `contracts`, `listed` and
`reached` cross the same way, as their request alone. The sender judges the answer as its own command's, so a copy
whose answer was lost is sent again and is a `duplicate`. The line says why one
waits: the server does not answer, ssh to it is not open, its Hearting is from
before it took copies, it has no Cairn setting of its own; after such an answer
the command sends nothing more to it. The call runs in a process of its own
that holds the registration's lock and writes the result in the record. The
command waits for it as long as for its own Cairn (30 seconds) and then says
the page is being sent in the background; the process goes on as long as bytes
go, without a time limit, and ends with that one copy, so a large file on a slow
line is never cut off and begun again. Only a call that stands still is ended: a
connection that died within about a minute, a copy of which nothing more
arrives after two minutes, a command there that neither reads nor answers after
ten. The next `hearting show`, `--status` or refresh worker sends it again.
With `"laptop_copy": "keep"` a late arrival on the laptop (`arrival`) is told
the same way, and so is a repository ID known later (`origin`). The host's name
in the IDs and the label is this server's name in `compute-hosts.yaml`.
`harness config status` reads the file beside `show.json`. An OpenCode v1
worker sees its own masked XDG folders, not this setting, so a page it hands
over is not registered.

**After a reboot** the server starts again at the next `hearting show` or
`--status`, at the same address. No boot unit is installed: that would add an
installation surface for every user, and the next command already revives it.
Without the laptop entry, a person who reads from another machine still needs a
forwarded port. claude.ai upload stays outside this path and is used only when
the person asks for it. `hearting view` (8765) remains the separate viewer of
the artifact root.

### Shared spec revisions and the latest view

A spec revision's `files[]`, `file_count`, `byte_size` and `content_digest`
describe its complete logical inventory. Physical storage is a separate fact.
Full-tree revisions remain readable. Schema 1 `stored_in` maps a logical path
to the same path in an earlier revision; schema 2 maps it to
`{revision_id, source_path}`. Each source is a regular file in an earlier
revision of the same reference, with the declared digest and size. A source
names actual bytes, not another storage reference. Logical revision identity
and the physical provider's identity remain distinct.

The common reader resolves inventory, files, transaction seeds and history
before a delta writer is introduced. Missing, corrupt, linked or ambiguous
storage remains an integrity error, rather than a successful partial tree.
Unselected components, exact preimages, explicit deletion, merge/CAS and
publication proof keep their existing meanings. New storage leaves old
immutable revisions untouched and measures physical and logical size separately.

`shared/spec/<ref>/current/` is a derived latest view, maintained by the normal
writer with atomic file replacements and the latest ID/content digest. It is
neither authoring source nor historical proof. A missing or drifting view reads
through the verified immutable revision. Read-only lookup does not repair it;
view failure does not overturn an already admitted revision. Directory-copy
and external mirror consumers need the logical reader before delta publication.
Canonical-topic entrance rows use the existing reference/component and logical
revision, retaining unknown ownership instead of deriving new IDs from paths.

`artifact_reader.py resolve --artifact-root ROOT --path <logical-path>` returns
the logical revision and verified physical source separately. `spec-dir` and
`bucket-dirs --bucket spec` expose `logical_files` with their exact source paths,
digests and sizes, plus `physical_complete`. Directory locations are not a promise
of a full physical copy. File and directory-copy consumers use these addresses;
they must not infer a revision ID from `current` or copy a sparse revision blindly.
The viewer serves the same logical files and directory inventory without
materializing them. Exact read markers continue to name immutable PRD sources.
Changed public files store full bytes; new history slots can reuse a matching
old PRD at a different source path. Single-component logical behavior is preserved
while versioned physical storage and its separate size metrics can change.

A committed spec revision is read-only on disk, files and directories, so an
edit fails where it is made; spec changes go through publication. Publication
seals the new revision and the earlier revisions it still reads files from,
including ones published before sealing. A size or hash mismatch names the file,
the recorded size and digest, and any copy in the reference that still holds the
recorded bytes. Removing an artifact root by hand needs `chmod -R u+w` first.

## Internal files (no reader duty)

- `.runtime/artifact-producer/v1/artifact-meta-state.json` (`artifact-meta-state/v1`):
  per-branch and per-campaign number high-water, the spent short IDs with their owners,
  and the source of project fields. `issued` holds every campaign number, but not every
  cycle ID: a campaign number is never given to another campaign and a cycle keeps its
  suffix when its campaign is renumbered, so one cycle row per campaign and suffix
  answers every `<campaign number>.<suffix>` of that cycle. A row that cannot be read
  that way (another cycle holding the same suffix under another number, a prefix with no
  campaign row) stays as it is. Every write stores this compact form, also over rows an
  older writer added. This one file is read up to 64 MiB (other files 8 MiB), so an
  oversized state is compacted by the next write and needs no separate migration.
- `.runtime/artifact-producer/v1/artifact-meta-transactions/`: at most one write-ahead
  intent per write, plus staging for history lines (see *Write path*).

```json
{"schema_version":1,"contract":"artifact-meta-state/v1","artifact_root_id":"root_11111111111111111111111111111111","branch_high_water":{"CMD":3,"OPS":2},"cycle_high_water":{"camp_22222222222222222222222222222222":4},"project_source":{"display_name":{"by":"human","at":"2026-10-01T09:00:00Z"},"branches.CMD":{"by":"agent","at":"2026-10-01T09:00:00Z"}},"issued":{"CMD-03":{"kind":"campaign","id":"camp_22222222222222222222222222222222"},"OPS-02":{"kind":"campaign","id":"camp_22222222222222222222222222222222"},"CMD-03.4":{"kind":"cycle","id":"cyc_33333333333333333333333333333333"}}}
```

## Short IDs

- Campaign = representative branch code + (highest number ever used with that code) + 1.
  Cycle = campaign ID + `.` + the next number inside that campaign (start order when
  several are numbered together). A removed, renamed, merged, or replaced ID is never
  issued again to anyone else; its owner may take it back.
- The ID changes when a person edits it, when a person changes the representative branch
  (`set --branches`, `branches rename`/`merge`; the new branch's next number), or when a
  cycle's current campaign changes (the entry follows, with the new campaign's next
  number). The old ID goes to `aliases`. Only the newest 16 aliases stay public; every
  spent ID still resolves through the internal state, so ownership is kept, and a reader
  of the public file finds an old ID by `aliases` only within those 16.
- A background judgement never renumbers: in a campaign that has a short ID it keeps the
  representative branch first and updates only the tags after it. `release` hands the
  tags back on the same terms — to move the number afterwards, a person sets the
  branches.
- A renumbered campaign's cycles keep their suffixes. `<campaign number>.<suffix>` names
  the cycle that holds that suffix in that campaign, even for a combination that was
  never shown, and it is not given to another cycle.
- The stable `camp_…`/`cyc_…` is the identity; links never use a short ID.
- A missing state is rebuilt, in the compact form, from the public files and from the
  history lines; a damaged state is a typed failure and is not replaced.

## Who wrote a field (`source`)

`source.<field> = {by: rule|model|human|agent, at: UTC RFC 3339}` per field; session and
reason live only in the history line. The model never overwrites a field whose source is
`human` or `agent`, or whose source is unknown; it fills the other fields. `release`
(`--field title` …) keeps the value and hands the field back to the model (`short_id`
goes back to `rule`); the next ordinary judgement refills it. A rewrite with an
unchanged value changes neither value, source, time, nor history; a person who sets a
model-written value to the same text only takes it over (the source becomes `human`, one
history line for the source). The representative branch of a campaign that has a short ID
is not the model's to move (*Short IDs*).

An old display-declaration title carries no source, so it counts as a person's title: the
first writer copies it into `meta.json` as `human` and the automatic review never overwrites it
(`release` hands it back). A declaration that cannot be read protects every campaign's
title the same way. The one exception is the explicit, supervised backfill
(`artifact_workflow_group_review.py sweep --campaign … --replace-legacy-titles`, refused with
`--auto`): it shows the old title to the model as `previous_title` and lets a plain title
replace a title that only the old declaration holds (none in `meta.json` yet, or the copied
`human` value still equal to it). The history line keeps the old value; a title a person set
through `artifact_meta.py` differs from it and stays protected.

## The history line: the one recorder

`utilities/artifact_history.py`: `make_event(...)` builds and validates one event,
`publish_events_locked(root, events)` publishes events and **assumes the producer
admission lock is held** (a caller already inside the lock, such as cycle-flex, calls it
there). `publish_events(root, events)` is the thin wrapper for a caller outside the lock:
it takes the same lock, then calls the locked one. Every change to producer metadata
records its meaning with these; lifecycle, file, and flow changes (the sealing-removal
work, `cycle-flex-spec`) use the same functions. There is no second recorder and no
second change signal: a reader that watches for changes watches these lines.

Location: `.runtime/artifact-producer/v1/history/YYYY-MM/<event_id>.jsonl` (UTC month of
`at`). One file holds exactly one LF-terminated JSON line. A published file is never
modified, truncated, renamed, or deleted; a new month starts a new directory; there is
no destructive rotation or retention. File names and directory order are **not** a
global sequence; use `at`. Re-publishing an event with the same bytes is harmless (no new
file), the same `event_id` with other bytes is a conflict.

`history/LATEST.json` = `{"event_id", "at"}`: the last event a publish created and its `at`.
It carries no count, because counting would list every event file under the lock. It is rewritten (same-directory temp file, fsync,
atomic rename) inside the admission lock after a publish created new files, and not at
all when nothing new was written. It is a convenience signal for a watcher: if that update
fails the publish still succeeds and the next publish brings it back in step.

A publish that fails raises `HistoryPublishError` (a `HistoryError` with `.code`:
`admission-lock-required`, `admission-busy`, `event-invalid`, `event-conflict`,
`event-duplicate`, `history-unreadable`, `history-write-failed`); nothing is hidden. The
caller decides: cycle-flex leaves its manifest unchanged so the next change attempt finds the
same change again; a command keeps the unpublished line (`history_pending`) and the next
trigger publishes it again, which is safe because of the identical-bytes rule.

Keys, in this order: `schema_version`, `contract`, `event_id`, `transaction_id`, `at`,
`actor`, `kind`, `target`, `operation`, `field`, `before`, `after`, `reason`.

- `actor` = `{by, session, harness, route, attempt}`: `by` = `rule` | `model` | `human` |
  `agent`; the other four are plain tokens or `null` and none is required. `actor_from_env()`
  gives the default: an agent session environment (`AGENT_DISPATCH_ATTEMPT_ID`,
  `AGENT_DISPATCH_CURRENT_HARNESS`, `AGENT_ROUTE_ID`, …) → `by=agent` with those markers
  (`session` = the attempt id), otherwise `human` (`actor_from_env(default_by=…)` changes
  that fallback). A change the runtime merely observed passes `by=rule` itself with the
  session and route it saw (`make_actor("rule", session=…, route=…)`).
- `kind` = `meta` | `group` | `flow` | `artifact` | `lifecycle`. `target` = `{type, id, path}`
  with `type` = `campaign` | `cycle` | `project` | `group` | `flow` | `artifact` and a
  root-relative POSIX `path`.
- `lifecycle` (target `cycle` or `campaign`) has `field` = `state` | `campaign` (membership
  move) | `parent` | `disposition` (discard/supersede mark) | `path` (folder name or
  location) | `primary` (representative artifact re-pointed, short `{value}` refs). A cycle close is `operation=update`, `field=state`, `after.value` =
  `{state: completed|abandoned, manifest_digest, revision_id, files, excluded}`; a campaign
  close/reopen is `update` of `state` with plain state names; a delete is `operation=delete`,
  `field=state`, `before.value` = `{manifest_digest: sha256:…|null, path}`, `after.value` null.
  A file added, changed, or deleted after a close stays `kind=artifact`, `target.type=artifact`,
  `field` = the file's relative path, `before`/`after` = digest and size. A raw folder that left by its
  marker (`<name>.retired.json`) is one line for the whole folder: `delete`, or `move` with the new place
  below the raw data root in `after.value.moved_to`.
- `operation` = `add` | `update` | `move` | `delete`. `field` is a field path
  (`campaign.title`, `cycles.<cycle_id>.summary`, `branches.CMD`, `groups.<group_id>`) or,
  for a file, its root-relative path.
- `before` / `after` = `{"value": <JSON>}` when the canonical JSON (sorted keys, compact)
  is at most 512 bytes, otherwise `{"digest": "sha256:…", "bytes": n}`; file bytes are
  always digest and size; absent is `{"value": null}`.
- `transaction_id` (`htxn_…`) ties the lines of one change together; `event_id` is
  `hevt_…`. `reason` is the caller's sentence, otherwise the command or trigger name.

```json
{"schema_version":1,"contract":"artifact-history/v1","event_id":"hevt_44444444444444444444444444444444","transaction_id":"htxn_55555555555555555555555555555555","at":"2026-10-01T09:00:00Z","actor":{"by":"agent","session":"att-3521eef711234e77a156c5d972e7f628","harness":null,"route":null,"attempt":null},"kind":"meta","target":{"type":"campaign","id":"camp_22222222222222222222222222222222","path":"campaigns/2026-10-01_example/meta.json"},"operation":"update","field":"campaign.title","before":{"value":"명령어 모델 실험"},"after":{"value":"명령어 모델 집 적응 비교"},"reason":"사용자 요청에 따른 제목 수정"}
```

A cycle close:

```json
{"schema_version":1,"contract":"artifact-history/v1","event_id":"hevt_66666666666666666666666666666666","transaction_id":"htxn_77777777777777777777777777777777","at":"2026-10-01T10:30:00Z","actor":{"by":"agent","session":"att-3521eef711234e77a156c5d972e7f628","harness":"claude","route":"rt-379f8a5e9ad09c54","attempt":"att-3521eef711234e77a156c5d972e7f628"},"kind":"lifecycle","target":{"type":"cycle","id":"cyc_33333333333333333333333333333333","path":"campaigns/2026-10-01_example/2026-10-01_first-cycle"},"operation":"update","field":"state","before":{"value":"open"},"after":{"value":{"state":"completed","manifest_digest":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","revision_id":"rev_20261001T103000Z","files":12,"excluded":0}},"reason":"route rt-379f8a5e9ad09c54 closed the cycle"}
```

DESIGN §6.1 fixed only "an append-only line under `history/` with when, who, what,
before/after, and why". The one-file-per-event layout, the key list, and the id prefixes
above are this document's concretization of that unspecified part, not a change to any
agreed field. A change line is published after the changed files are in place, so a
reader that sees a line finds the new state.

## One command for people and agents

`python3 utilities/artifact_meta.py <subcommand> --artifact-root ROOT` (JSON on stdout;
a refusal is `{"status":"blocked","code":…}` and exit 65). Stable IDs are the default
selector; a short ID or alias works when it names one owner.

| Subcommand | Meaning |
|---|---|
| `show --campaign ID [--cycle ID]` / `show --project` | Values, sources, aliases. |
| `set --campaign ID [--cycle ID] [--title] [--summary] [--branches A,B] [--kinds 학습,…] [--short-id ID] [--presentation-kind archive_bundle\|none] [--by human\|agent] [--reason] [--session] [--dry-run]` | Change the given fields; each changed field is one history line. `--presentation-kind` is campaign-only (refused with `--cycle`) and official marks only; `none` takes the mark off. |
| `set --project --display-name TEXT` | Project display name. |
| `release --campaign ID [--cycle ID] --field F … [--dry-run]` | Hand a field back to the model; the value stays. |
| `branches list` / `add --code --label [--note]` / `import --input FILE` / `rename --code OLD [--new-code NEW] [--label] [--note]` / `merge --from OLD --into DEST` / `remove --code CODE` | Vocabulary. `import` takes `{"branches":[…]}` once, adds only, and is a no-op on rerun. A rename or merge rewrites every tag and, for a changed representative, the IDs. `remove` takes only unused codes; `ETC` cannot be renamed, merged away, or removed. |

`--by`, `--reason`, and `--session` are optional. The command has no way to move a cycle,
edit a manifest, or change a route.

Experiment condition names and their comparison basis have their own command,
`python3 utilities/experiment_catalog.py` (see the `experiment-catalog/v1` section above).

## The one background review

Fleet titles/NOW and this review share one text-only provider call. Each uses
a short dedicated system instruction, no tools, hooks, MCP or user/project
bootstrap, and the resolved profile's effort/variant as well as its model.
Authentication still uses the subscription CLI; provider allocation stays the
same. Fleet's ordinary working-session refresh interval is five minutes;
registered summaries retain their existing initial/periodic/final lifecycle.
The first title/NOW and the existing final refresh retain priority through the
provider's rolling-start admission. Ordinary refreshes and metadata reviews
leave up to four starts in that same title-class window for priority calls.
The default rolling budget is 24 starts per ten minutes; the four-worker
concurrency cap and user overrides still apply.
A missing NOW keeps that priority on the existing scheduler's retry. Once a
NOW exists, periodic retries and title-language repairs remain ordinary calls,
including when a failed repair clears the title. Admission failures remain
visible in `summary_error`. No new retry loop is added.
In auto language mode, native command metadata is not user intent. A main
session's observed user language travels in the existing summary-source
provenance; a worker with no user-language signal uses the latest such main
observation for its title and NOW. No setting or sidecar field is added.

`artifact_workflow_group_review.py` (the existing job; see
[WORKFLOW_GROUPS.md](WORKFLOW_GROUPS.md)) decides, with **one model call per campaign per
sweep**, the title, summary, branches, and kinds of the campaign and of every target
cycle. Code, not the model, owns IDs, sources, times, counters, the vocabulary check, and
history. The model chooses tags from the vocabulary or proposes at most one new branch (up
to twelve when the vocabulary is empty). The review does not read or write
`workflow-groups.json`; existing declarations stay as they are. Past cycles are never
filled in automatically.

Before the call the review reads what its write would read: the number state,
`project-meta.json`, and that campaign's `meta.json`. When one of them cannot be read it
asks no model and records nothing, so no failure is counted and a later seal picks the
same cycles up.

A failed call, an invalid answer, a failed write, a conflict, or a busy lock writes
no metadata, vocabulary, number state, or history line and is retried at a
later seal under the existing retry rules; the seal itself is never affected. (The review's
own judgement record and counters keep working as before; the `reason` of a write that
could not read a file names why, such as `file-size-limit`.) `--dry-run` writes nothing at all.
`HEARTING_WORKFLOW_GROUP_REVIEW=off` disables the whole automatic job;
`HEARTING_CAMPAIGN_TITLE_AUTO=off` keeps only the automatic **campaign title** out of it
(everything else is still judged); explicit sweeps and a person's `set` ignore it.

## Write path and failure semantics

Every write — judgement, `set`, `release`, vocabulary — runs under the producer admission
lock: re-read current files, apply the rules (protected fields, vocabulary, numbers),
write **one intent file** holding the exact new bytes and the history lines (the commit
point), replace each file whose digest still matches the intent, publish the lines
(existing identical lines are skipped), remove the intent. A write that stops or loses
the disk after the commit point is **finished by the next write** (roll-forward; nothing
is rolled back, no model is called again, no line is duplicated). A write that fails before
the commit point leaves no trace. If another writer changed one of the files, nothing is
replaced and the stale intent is dropped with a typed `intent-conflict`; the other writer's
file is kept.

`show`, `branches list`, `--dry-run`, and every reader never recover, never take the lock,
and never create a file; they only report `pending_recovery`. Limits: several files cannot be
replaced as one atomic step, so between the first and last replacement of an interrupted
write a reader may see the new `meta.json` before the new number state; a disk that keeps
failing or a foreign writer is reported with a typed code and retried at the next write.

## Journal records

The common journal row has `kind=journal-entry`, opaque `artifact_id` and
`revision_id`, a root-relative `path`, exact `anchor`, `record_target`,
`result_targets`, original `session`/`turn`/`at`, `status`, and `coverage`.
Partial scans and unreadable/corrupt evidence remain partial/unknown; they do
not disappear into an empty-success result. Result versions are commit/hash or
unknown, never inferred from a path or mtime. A versioned journal finish binds
one immutable entry revision digest. Appending another entry cannot change that
proof. Confirmed corrections append provenance and keep historical revisions;
hand-edited drift is reported without inventing a correction event.

Journal results, cycle facts and decisions use the same result-row format:

| Field | Meaning |
|---|---|
| `path` | absolute result path; declared paths retain their checked original components |
| `version` | object: `kind` (`commit`, `blob`, `sha256`, `unknown`), `value`, optional `commit`, `sha256`, `source` |
| `role` | `deliverable`, `candidate`, or `changed`; absent in old rows |
| `unit` | `file`, `folder`, or `repository` |
| `repository` | sealed Git common-dir realpath for repository results |
| `kind` | `code`, `document`, `design`, `research`, `experiment`, or `other` |
| `artifact_id` | opaque `art_` ID assigned when a deliverable or candidate is recorded |
| `observed` | `finish`, `git-snapshot`, `native-write`, `cycle`, `command`, or `chosen` |
| `prior` | optional earlier evidence: `sha256` or `commit` |
| `finished_at` | transaction time for ordering work, without changing the entry's original observation time |
| `declared_path` | original worktree path when `path` is the canonical location |
| `primary`, `title` | optional representative file and display title |
| `note` | optional string or list: dirty, deleted, in-linked-worktree, path-unsafe, refreshed-after-seal, completion-copy-missing, unbound-completion, published-unverified, unbound-revision, not-applied-tracked, tracked-written, purpose-ambiguous, chosen-changed, chosen-unverified, applied-bytes-differ, object-unavailable, location-unverified, target-mismatch, version-unbound, staged-differs |
| `observed_commit`, `observed_commits`, `source` | existing finish and automatic-observation fields |
| `coverage` | optional `dropped`, `sampled`, `failed`, `unverified_existing`; the last remains only on that work's finish summary row |

`version.sha256` and `prior.sha256` are lowercase 64-character hex, without the
manifest `sha256:` prefix. Version `source` is `record-time-read`, `manifest`,
`commit-tree`, `writer-record`, `completion-read`, `finish`, `command`, or
`chosen`. The finish binds the exact journal revision. Old rows without `role`
remain readable and are not added to the results list.
