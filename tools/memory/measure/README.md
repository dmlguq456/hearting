# Memory reach measures

Read-only scripts that measure the same way before and after a change to how
memory reaches sessions and workers. The first values were taken on 2026-12-23.

- The store is opened `mode=ro` + `query_only`; no `mem` command runs and no
  record's `last_accessed` moves.
- Output is JSON with counts only. Record text, record ids and topic names are
  never printed.
- A value that needs a judge takes two steps: `sample --out <file>` writes a new
  private (0600) file holding the sample and its rubric (`rubrics/`), a judge
  fills it in, and `score <file>` prints the numbers. No script calls a model.
  Sample files hold record text: keep them outside any repository.
- Samples are drawn with seed 1223.
- Main-session measures read Claude transcripts. Worker measures cover first
  instructions from Claude, Codex and OpenCode.

| Question | Script | Commands |
|---|---|---|
| Does memory reach the session that needs it? | `reach_measure.py` | `count`, `sample`, `score` |
| Are project and common records in the right place? | `scope_measure.py` | `count`, `sample`, `score` |
| How much carries a topic or a project part, and is the part right? | `groups_measure.py` | `count`, `sample`, `score` |
| How much is out of date? | `stale_measure.py` | `count`, `sample`, `score` |
| Which records point only at places that are gone, or only say a matter ended? | `stale_list.py` | `count`, `list` |

```sh
M=tools/memory/measure
# candidates, session-start summaries, worker prompts over the last 3 days
python3 $M/reach_measure.py count --project <project folder> [--project <folder> ...]
python3 $M/reach_measure.py sample --project <folder> ... --out <new private file>
# only what the person typed (rare beside texts from other sessions)
python3 $M/reach_measure.py sample --project <folder> ... --sender person --out <new private file>
python3 $M/reach_measure.py score <judged file>

python3 $M/scope_measure.py count --label-root <folder that holds your projects>
python3 $M/scope_measure.py score <judged file>

python3 $M/groups_measure.py count
python3 $M/groups_measure.py sample --out <new private file>
# only the records of every project (`common` in the count)
python3 $M/groups_measure.py sample --global --out <new private file>
python3 $M/groups_measure.py score <judged file>
python3 $M/stale_measure.py count
python3 $M/stale_measure.py score <judged file>
# the same judged records as a store shows them now (replaced or put aside ones leave the out-of-date count)
python3 $M/stale_measure.py score <judged file> --db <memory.db>

python3 $M/stale_list.py count --label-root <folder that holds your projects> [--label-root <folder> ...]
python3 $M/stale_list.py list --label-root <folder> ... --out <new private file>
```

`../replay-candidates.py` is the companion for a change to the candidate search
itself: it runs one prompt sequence through the current probe on a private copy
of the store, without waiting for new sessions.

Notes for comparing:

- `stale_list.py list` writes record ids, paths and what to do with each (`replace` with a new place, or
  `search_only`) to its private file and changes nothing. A path is `gone` only where this device can tell:
  in a record it wrote itself, or when the same report stands here at exactly one new place. A missing path in
  another device's record, a home path, a folder or mount that does not open and a look past `--seconds` are
  `not_checkable`.
- `reach_measure.py count` takes `--until <ISO time>` and `--days` so an earlier
  window can be counted again while its transcripts still exist. Worker numbers
  use `--worker-since` and `--until`. `--last` takes the newest readable first
  instructions across all harnesses. `workers.by_harness` breaks down that same
  sample and reports unreadable inputs separately, before `--last`.
- The Claude worker count uses the first non-meta user message per transcript
  file. In the dispatch `homes/workers` layout, Codex and OpenCode use the kept
  prompt beside each fresh, started attempt's log, dated by the registry.
  Resumes reuse the earlier session. Missing or damaged kept prompts count as
  unreadable. Dispatch log retention can retire those copies after 14 days
  from settlement, or earlier under its size limit.
- `reach_measure.py sample` writes each input's `sender` and `score` prints the values `by_sender`: `person`
  (typed), `person-answer` (an answer on the question board, which the runtime carries), `session` (another
  session's text), `runtime`. It reads the text's framing, not its seal, so it says what a text looks like; an
  answer delivered in the long trailer form reads as `runtime`. A file without `sender` is read the same way.
- An input that arrived while a turn was running is judged as itself. Samples drawn before 2026-12-25 show that
  turn's own prompt instead (13 of the 90 inputs of the 2026-12-25 sample). `count` is unchanged.
- `reach_measure.py score` also runs the 2026-12-23 word-overlap simulation on
  the judged lines. Its tokenizer is kept as it was, so it stays one ruler when
  the production search changes.
- `groups_measure.py count` counts a part only while it is on the project's list and its record is
  unchanged since. `largest_part_percent` is the largest part's share of the records with a part.
- `scope_measure.py count` finds the folders behind `id:` project names only
  under the `--label-root` folders given; without one those records are reported
  as `label_not_checked`.
